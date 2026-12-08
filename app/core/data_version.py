"""Data versions: a cheap fingerprint of the tables a cached answer was built from, so the answer can be
kept until the data really changes (response_cache.get_versioned) instead of for a fixed time.

CRM database (one query for every tracked table, a UNION ALL): per table its row count, latest
updated_at (where the table has one) and a checksum of every row's content, MySQL
BIT_XOR(CRC32(JSON_ARRAY(<every column>))). Any insert, delete or change of any column changes it,
whoever made it: this app, a script, another process or manual SQL (even without touching
updated_at). On other databases (the tests' SQLite) the rows are read and hashed in Python.

Workflow database (read-only PostgreSQL, spin_lead): count(*) and sum(hashtext(row)) - it has no
updated_at, and rows can be edited after they arrive. Plus the JSON keys spin_leads has discovered
(they decide which fields are read).

A version is read at most once per GET request (request_memo), and reused by the requests of the
next DATA_VERSION_REUSE_SECONDS (3 s): a change made outside the app shows within that time; the
app's own changes reset it at once (response_cache.clear -> reset()). When a version can't be read (a
table missing, the database down) it is a new object every time, so nothing is reused.
"""
import threading
import time
import hashlib
import logging
from collections.abc import Hashable, Iterable

from sqlalchemy import String, cast, func, literal, null, text, union_all
from sqlalchemy import select as sa_select
from sqlmodel import Session, SQLModel

from app.core import request_memo

logger = logging.getLogger(__name__)

# The CRM tables cached answers are built from
SPIN_LEADS = "crm_spin_leads"
KOC_LEADS = "crm_koc_dhruva_leads"
LEAD_META = "crm_lead_meta"
ASSIGNMENTS = "crm_lead_assignments"
HOT = "crm_hot_leads"
VENDORS = "crm_vendors"
BRANCHES = "crm_branches"
WHATSAPP = "crm_whatsapp_leads"
WEDDING = "crm_wedding_leads"
WEDDING_PLANS = "crm_wedding_plans"
VENDOR_TO_KOC = "crm_vendor_to_koc_leads"
PARTNER_RULES = "crm_partner_rules"                   # spin partner rules (app/services/assignment_rules.py)
SERVICE_CONDITIONS = "crm_vendor_service_conditions"  # spin vendor service conditions
BRANCH_VENDOR_RULES = "crm_branch_vendor_rules"       # spin branch -> vendor rules with dates
# Part of a table: crm_lead_meta's vendor-less rows (copy_vendor_id 0), only what the vendor rules
# read (lead_crm.vendor_set: auto_assign = "Unassigned", the legacy manual vendor_id). A vendor
# saving an Update on its own copy doesn't change it.
LEAD_META_BASE = "crm_lead_meta:base"
PARTS = {LEAD_META_BASE: (LEAD_META, ("source", "lead_key", "copy_vendor_id", "auto_assign", "vendor_id"),
                          "copy_vendor_id = 0")}
TRACKED = (SPIN_LEADS, KOC_LEADS, LEAD_META, LEAD_META_BASE, ASSIGNMENTS, HOT, VENDORS, BRANCHES, WHATSAPP,
           WEDDING, WEDDING_PLANS, VENDOR_TO_KOC, PARTNER_RULES, SERVICE_CONDITIONS, BRANCH_VENDOR_RULES)
WORKFLOW = "workflow"                   # the workflow spin_lead table, as a version part

# What each answer depends on (besides its own key)
ASSIGNMENT_TABLES = (LEAD_META_BASE, ASSIGNMENTS, VENDORS, BRANCHES)
SOURCE_TABLES = {
    "spin": (SPIN_LEADS, *ASSIGNMENT_TABLES, PARTNER_RULES, SERVICE_CONDITIONS, BRANCH_VENDOR_RULES, WORKFLOW),
    "whatsapp": (WHATSAPP, *ASSIGNMENT_TABLES),
    "wedding": (WEDDING, *ASSIGNMENT_TABLES),
    "wedding_planner": (WEDDING_PLANS, *ASSIGNMENT_TABLES),
    "koc_to_dhruva": (KOC_LEADS, *ASSIGNMENT_TABLES, WORKFLOW),
}
ALL_SOURCE_TABLES = tuple(dict.fromkeys(t for ts in SOURCE_TABLES.values() for t in ts))


class _Unknown:
    """A version that equals nothing (not even itself as another instance): nothing is reused."""

    __slots__ = ()


Unknown = _Unknown                      # for callers that check for it (sync_scheduler.warm_tick)


def _table(name: str):
    import app.models  # noqa: F401  (registers every table)

    return SQLModel.metadata.tables[name]


def _columns_and_filter(name: str):
    """(table, the columns fingerprinted, the rows' condition or None) of a tracked name."""
    if name in PARTS:
        table_name, column_names, condition = PARTS[name]
        table = _table(table_name)
        return table, [table.columns[c] for c in column_names], text(condition)
    table = _table(name)
    return table, list(table.columns), None


def _mysql_part(name: str):
    table, columns, condition = _columns_and_filter(name)
    updated = table.columns.get("updated_at") if name not in PARTS else None
    query = sa_select(
        literal(name, String).label("t"),
        func.count().label("n"),
        (cast(func.max(updated), String) if updated is not None else cast(null(), String)).label("u"),
        cast(func.bit_xor(func.crc32(func.json_array(*columns))), String).label("h"),
    ).select_from(table)
    return query.where(condition) if condition is not None else query


def _python_signature(db: Session, name: str) -> tuple:
    table, columns, condition = _columns_and_filter(name)
    query = sa_select(*columns).select_from(table)
    if condition is not None:
        query = query.where(condition)
    rows = sorted(repr(tuple(r)) for r in db.execute(query).all())
    return (len(rows), hashlib.sha1("\n".join(rows).encode()).hexdigest())


def _crm_signatures(db: Session) -> dict[str, tuple] | None:
    try:
        if db.get_bind().dialect.name == "mysql":
            rows = db.execute(union_all(*(_mysql_part(t) for t in TRACKED))).all()
            return {t: (n, u, h) for t, n, u, h in rows}
        return {t: _python_signature(db, t) for t in TRACKED}
    except Exception:  # noqa: BLE001  (e.g. a table not created yet): nothing is reused
        logger.warning("data_version: CRM versions unavailable", exc_info=True)
        return None


# ── Reused across requests for a few seconds ──────────────────────────
_recent: dict[str, tuple[float, object]] = {}
_recent_lock = threading.Lock()


def reset() -> None:
    """Forget the recently read versions (after the app changes data)."""
    with _recent_lock:
        _recent.clear()


def _fresh(name: str):
    from app.core.config import settings

    with _recent_lock:
        hit = _recent.get(name)
    if hit is not None and time.monotonic() - hit[0] < settings.DATA_VERSION_REUSE_SECONDS:
        return hit[1]
    return None


def _reused(name: str, read):
    """A version read in the last DATA_VERSION_REUSE_SECONDS, else read now (unknown ones never kept)."""
    hit = _fresh(name)
    if hit is not None:
        return hit
    started = time.monotonic()
    value = read()
    if value is not None and not isinstance(value, _Unknown):
        with _recent_lock:
            _recent[name] = (started, value)
    return value


def crm(db: Session) -> dict[str, tuple] | None:
    """{table: (count, latest updated_at, checksum)} for every tracked table, once per GET request."""
    return request_memo.get(("data_version", "crm"), lambda: _reused("crm", lambda: _crm_signatures(db)))


def _workflow_signature(connection=None) -> Hashable:
    from app.db.session import read_connection, read_engine

    if read_engine is None:
        return "no workflow database"
    try:
        from app.api.v1.endpoints import spin_leads as sl
        from app.core.config import settings

        schema = settings.READ_DB_SCHEMA or "public"
        if read_engine.dialect.name == "postgresql":
            query = text(f'SELECT count(*), sum(hashtext(t::text)::bigint) FROM "{schema}".spin_lead t')
        else:                                   # (not used in production)
            query = text(f"SELECT count(*), max(id) FROM {schema}.spin_lead")
        if connection is not None:
            count, checksum = connection.execute(query).one()
        else:
            with read_connection() as conn:
                count, checksum = conn.execute(query).one()
        keys = tuple(sorted((s, tuple(sorted(f.key for f in fields))) for s, fields in sl.json_keys_snapshot().items()))
        return (count, str(checksum), keys)
    except Exception:  # noqa: BLE001  (workflow database down): nothing is reused
        logger.warning("data_version: workflow version unavailable", exc_info=True)
        return _Unknown()


def workflow() -> Hashable:
    """The workflow spin_lead table's version, once per GET request."""
    return request_memo.get(("data_version", "workflow"), lambda: _reused("workflow", _workflow_signature))


_pool = None


def _both(db: Session) -> None:
    """Read the CRM and workflow versions at the same time (the workflow one on a worker thread, on
    the request's workflow connection, which nothing else uses until it is done)."""
    global _pool
    from concurrent.futures import ThreadPoolExecutor

    from app.db.session import read_connection, read_engine

    if read_engine is None:
        crm(db)
        return
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="data-version")
    with read_connection() as conn:
        future = _pool.submit(lambda: _reused("workflow", lambda: _workflow_signature(conn)))
        try:
            crm(db)
        finally:
            value = future.result()
    request_memo.get(("data_version", "workflow"), lambda: value)


def version(db: Session, tables: Iterable[str]) -> Hashable:
    """The version of these tables (names from TRACKED, and WORKFLOW)."""
    tables = tuple(tables)
    need_crm = any(t != WORKFLOW for t in tables)
    if need_crm and WORKFLOW in tables and request_memo.active() \
            and not request_memo.has(("data_version", "workflow")) and not request_memo.has(("data_version", "crm")) \
            and _fresh("workflow") is None and _fresh("crm") is None:
        _both(db)                                # both to read: ask both databases at once
    signatures = crm(db) if need_crm else {}
    if signatures is None:
        return _Unknown()
    parts = []
    for t in tables:
        part = workflow() if t == WORKFLOW else signatures.get(t)
        if part is None or isinstance(part, _Unknown):
            return _Unknown()
        parts.append((t, part))
    return tuple(parts)
