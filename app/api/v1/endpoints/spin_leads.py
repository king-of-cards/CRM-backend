"""GET /spin-leads: read-only listing of the PostgreSQL table spin_lead, plus the CRM's own spin leads.

Spin (see `spin_filter`): the listed rows (REQUIRED_JSON_KEYS) created on or after the
SPIN_LIVE_FROM setting (an India date; created_at is naive UTC). Older workflow rows are hidden
from spin everywhere (lists, stats, exports, dashboards, reminders, also_in, vendor visibility,
the upload duplicate check), so the history can be uploaded as CRM spin leads (crm_spin_leads),
which are always listed. Gift leads (otherWeddingServices names "Wedding Gifts & Return Gifts",
see `is_gift`) are ordinary spin leads; only their automatic vendor differs (lead_crm.lead_rules).

A second view, koc_to_dhruva (the Dhruva section "KOC -> Dhruva"), is a rule over the workflow rows
(listed or not) created on or after the same cut-off, plus its own uploaded rows
(crm_koc_dhruva_leads, every one listed); never CRM spin leads: see `koc_filter` / `koc_reason`.

Settings you may want to adjust (module level, below):
  HIDDEN_COLUMNS       table columns that are never selected, returned, searched or sorted
  HIDDEN_JSON_KEYS     keys inside expanded JSON columns, excluded the same way
  JSON_EXPAND_COLUMNS  jsonb columns returned as separate "<column>.<key>" fields (raw column never returned)
  RANGE_SORT_KEYS      JSON keys holding ranges like "10-20", sorted by their first number
  REQUIRED_JSON_KEYS   keys in additional_details that must have a non-blank value;
                       leads without one are never listed, counted, searched or discovered
"""
import json
import logging
import re
import threading
import time as _time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import (
    Boolean, LargeBinary, MetaData, Numeric, String, Table, Text, literal, literal_column,
    ColumnElement, and_, bindparam, case, cast, false, func, null, or_, select, true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import NoSuchTableError, SQLAlchemyError

from app.api.deps import DbSession, LeadViewer, PageSize, common_filter_params
from app.core import response_cache
from app.core.config import settings
from app.db.session import read_connection, read_engine
from app.services import access, lead_filters

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/spin-leads", tags=["spin leads"])

TABLE_NAME = "spin_lead"

# ── Settings ────────────────────────────────────────────────────────────
HIDDEN_COLUMNS: set[str] = {"session_id", "consent_version", "created_by_user_id"}
HIDDEN_JSON_KEYS: set[str] = set()
JSON_EXPAND_COLUMNS: list[str] = ["additional_details"]
RANGE_SORT_KEYS: set[str] = {"estimatedBudgetPerCard", "serviceBudget"}
REQUIRED_JSON_KEYS: set[str] = {"otherWeddingServices"}
REQUIRED_JSON_COLUMN = "additional_details"   # the JSON column REQUIRED_JSON_KEYS refer to

# Views of the spin_lead table (see the module docstring)
SPIN = "spin"
GIFT_KEY = "otherWeddingServices"           # also the list's "Other wedding services"
MAIN_SERVICE_KEY = "service"                # the main service ("Wedding Cards", "Return Gifts"): rules match it too
GIFT_PHRASE = "Wedding Gifts & Return Gifts"
IST_OFFSET = timedelta(hours=5, minutes=30)

# KOC -> Dhruva: estimatedBudgetPerCard's starting number >= 70, or else quantityRequired's >= 1000 (rule_number)
KOC_TO_DHRUVA = "koc_to_dhruva"
KOC_BUDGET_KEY, KOC_QUANTITY_KEY = "estimatedBudgetPerCard", "quantityRequired"
KOC_BUDGET_MIN, KOC_QUANTITY_MIN = 70, 1000
KOC_REASON_LABELS = {"budget": "Budget ≥ ₹70", "quantity": "Quantity ≥ 1000"}
NUMBER_PATTERN = r"([0-9]+(?:\.[0-9]+)?)"          # the first number anywhere ("UNDER_50" -> 50)
# "UNDER_70", "below 70", "less than 70", "<70": never qualify for the KOC -> Dhruva rule (any case)
BELOW_PATTERN = r"^\s*(?:under|below|less\s*than|<)"
BLANK_PATTERN = r"^\s*$"                      # empty or whitespace-only text

JSON_KEYS_CACHE_SECONDS = 600    # re-discover JSON keys every 10 minutes
JSON_KEYS_MAX = 100              # at most this many keys per JSON column (most common first)
JSON_TYPE_THRESHOLD = 0.95       # a type must cover 95% of non-null values, else "mixed"
RANGE_PATTERN = r"^\s*([0-9]+(?:\.[0-9]+)?)"   # first number in "10-20", "10_20", ...
LIKE_ESCAPE = "/"

_JSONB_TYPES = {
    "number": "number", "boolean": "boolean", "string": "string",
    "object": "json", "array": "json",
}


@dataclass(frozen=True)
class JsonField:
    source: str   # JSON column, e.g. "additional_details"
    key: str      # top-level key
    type: str     # number | boolean | string | json | mixed | range

    @property
    def name(self) -> str:
        return f"{self.source}.{self.key}"


# ── Reflection and key discovery (cached) ──────────────────────────────
_table: Table | None = None
_table_lock = threading.Lock()
_json_cache: dict[str, tuple[float, list[JsonField]]] = {}   # source -> (expires_at, fields)
_json_lock = threading.Lock()


def _get_table() -> Table:
    """Reflect spin_lead once and cache it, so columns come from the database."""
    global _table
    if _table is None:
        with _table_lock:
            if _table is None:
                _table = Table(
                    TABLE_NAME, MetaData(),
                    schema=settings.READ_DB_SCHEMA, autoload_with=read_engine,
                )
    return _table


def _jsonb(table: Table, source: str):
    col = table.c[source]
    return col if isinstance(col.type, JSONB) else cast(col, JSONB)


class RequiredFilterError(Exception):
    """REQUIRED_JSON_KEYS can't be applied (column missing or hidden). Fails closed."""


def _required_filter(table: Table) -> list[ColumnElement]:
    """Base filter applied to every query: each required key must have a non-blank value.

    additional_details ->> :key IS NOT NULL AND additional_details ->> :key !~ :blank
    JSON null and a missing key both give SQL NULL from ->>, so both are excluded.
    """
    if not REQUIRED_JSON_KEYS:
        return []
    if REQUIRED_JSON_COLUMN not in table.c or REQUIRED_JSON_COLUMN in HIDDEN_COLUMNS:
        # Never fall back to listing all leads
        raise RequiredFilterError(REQUIRED_JSON_COLUMN)
    conditions = []
    for key in sorted(REQUIRED_JSON_KEYS):
        value = _jsonb(table, REQUIRED_JSON_COLUMN).op("->>", return_type=Text)(
            bindparam(None, key, type_=Text)
        )
        conditions.append(value.is_not(None))
        conditions.append(
            value.op("!~", is_comparison=True)(bindparam(None, BLANK_PATTERN, type_=Text))
        )
    return conditions


def is_gift(value: Any) -> bool:
    """True when an otherWeddingServices value names "Wedding Gifts & Return Gifts"
    (case-insensitive, anywhere in it). The Python twin of `gift_expr`."""
    return GIFT_PHRASE.casefold() in str(value or "").casefold()


def is_gift_details(details: Any) -> bool:
    """A gift lead, from its additional_details (CRM leads and fake rows)."""
    return isinstance(details, dict) and is_gift(details.get(GIFT_KEY))


def gift_expr(table: Table):
    """lower(additional_details ->> 'otherWeddingServices') LIKE '%wedding gifts & return gifts%'
    (NULL when the key is missing)."""
    value = _jsonb(table, REQUIRED_JSON_COLUMN).op("->>", return_type=Text)(bindparam(None, GIFT_KEY, type_=Text))
    pattern = bindparam(None, _like_pattern(GIFT_PHRASE.lower()), type_=Text)
    return func.lower(value).like(pattern, escape=LIKE_ESCAPE)


def split_services(value: Any) -> list[str]:
    """The individual services of an otherWeddingServices value ("A, B" -> ["A", "B"])."""
    return [p.strip() for p in str(value or "").split(",") if p.strip()]


# ── Spin cut-off (SPIN_LIVE_FROM) ──────────────────────────────────────
def spin_live_from_utc() -> datetime:
    """The SPIN_LIVE_FROM India date as the naive UTC instant it starts at (00:00 IST)."""
    return datetime.combine(settings.SPIN_LIVE_FROM, time.min) - IST_OFFSET


def to_naive_utc(value: Any) -> datetime | None:
    """A created_at value (naive UTC, aware, or ISO text) as naive UTC, or None."""
    if isinstance(value, str) and value:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time.min)
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def is_live(created: Any) -> bool:
    """A workflow row created on or after the cut-off (the Python twin of `live_filter`).
    No created date: not live."""
    value = to_naive_utc(created)
    return value is not None and value >= spin_live_from_utc()


def _created_column(table: Table):
    return next((table.c[c] for c in ("created_at", "createdAt", "created") if c in table.c), None)


def live_filter(table: Table) -> list[ColumnElement]:
    """created_at >= the cut-off (naive UTC, as the workflow stores it). Fails closed."""
    created = _created_column(table)
    return [created >= bindparam(None, spin_live_from_utc())] if created is not None else [false()]


def spin_filter(table: Table) -> list[ColumnElement]:
    """The workflow rows in spin: listed (REQUIRED_JSON_KEYS) and created on or after the cut-off."""
    return _required_filter(table) + live_filter(table)


def first_number(value: Any) -> float | None:
    """The first number in a value ("70-100" -> 70, "500_PLUS" -> 500, "1,000" -> 1000), or None.
    The Python twin of `_number_expr`."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    m = re.search(NUMBER_PATTERN, str(value).replace(",", ""))
    return float(m.group(1)) if m else None


def rule_number(value: Any) -> float | None:
    """The KOC -> Dhruva rule's number: the starting (first) number of the value ("70-100" -> 70,
    "40-70" -> 40, "1000-2000" -> 1000, "500 to 1000" -> 500, "2000+" -> 2000, "1,000" -> 1000);
    None for "UNDER_…" / "below …" / "less than …" / "<…" values (never qualify) and values without a
    number. The Python twin of `_rule_number_expr`."""
    if isinstance(value, str) and re.match(BELOW_PATTERN, value, re.IGNORECASE):
        return None
    return first_number(value)


def koc_reason(details: Any) -> str | None:
    """"budget" (estimatedBudgetPerCard's rule_number >= 70, wins when both match), "quantity"
    (quantityRequired's rule_number >= 1000), or None (not a KOC -> Dhruva lead)."""
    if not isinstance(details, dict):
        return None
    budget = rule_number(details.get(KOC_BUDGET_KEY))
    if budget is not None and budget >= KOC_BUDGET_MIN:
        return "budget"
    quantity = rule_number(details.get(KOC_QUANTITY_KEY))
    if quantity is not None and quantity >= KOC_QUANTITY_MIN:
        return "quantity"
    return None


def _detail_text(table: Table, key: str):
    return _jsonb(table, REQUIRED_JSON_COLUMN).op("->>", return_type=Text)(bindparam(None, key, type_=Text))


def _number_expr(table: Table, key: str):
    """CAST(substring(replace(details ->> key, ',', '') FROM NUMBER_PATTERN) AS NUMERIC):
    the first number of a JSON value (NULL when it has none)."""
    text_value = func.replace(_detail_text(table, key), ",", "")
    return cast(func.substring(text_value, bindparam(None, NUMBER_PATTERN, type_=Text)), Numeric)


def _rule_number_expr(table: Table, key: str):
    """CASE WHEN details ->> key ~* BELOW_PATTERN THEN NULL ELSE the first number END (PostgreSQL):
    the rule's number. The SQL twin of `rule_number`."""
    below = _detail_text(table, key).op("~*", return_type=Boolean)(bindparam(None, BELOW_PATTERN, type_=Text))
    return case((below, null()), else_=_number_expr(table, key))


def koc_budget_hit(table: Table):
    return func.coalesce(_rule_number_expr(table, KOC_BUDGET_KEY) >= KOC_BUDGET_MIN, false())


def koc_quantity_hit(table: Table):
    return func.coalesce(_rule_number_expr(table, KOC_QUANTITY_KEY) >= KOC_QUANTITY_MIN, false())


def koc_filter(table: Table) -> list[ColumnElement]:
    """KOC -> Dhruva rows: every row of the table (no required keys) matching the budget or the
    quantity rule."""
    return [or_(koc_budget_hit(table), koc_quantity_hit(table))]


def base_filter(table: Table, flow: str = SPIN) -> list[ColumnElement]:
    """What every listed query of a view applies: spin = `spin_filter`; koc_to_dhruva: its own rule
    over every row (listed or not) created on or after the cut-off (SPIN_LIVE_FROM)."""
    if flow == KOC_TO_DHRUVA:
        return koc_filter(table) + live_filter(table)
    if flow != SPIN:
        raise ValueError(f"unknown flow {flow!r}")
    return spin_filter(table)


def _discovery_query(table: Table, source: str, base: list[ColumnElement]):
    """Rows of (key, jsonb_typeof(value), count) across the filtered leads."""
    doc = _jsonb(table, source)
    # Anything that is not an object (SQL NULL, JSON null) becomes {} so jsonb_each can't fail
    obj = case((func.jsonb_typeof(doc) == "object", doc), else_=func.jsonb_build_object())
    kv = func.jsonb_each(obj).table_valued("key", "value").lateral("kv")
    typ = func.jsonb_typeof(kv.c["value"])
    return (
        select(kv.c["key"], typ, func.count())
        .select_from(table.join(kv, true()))
        .where(*base)
        .group_by(kv.c["key"], typ)
    )


def _detect_type(counts: dict[str, int]) -> str:
    total = sum(counts.values())
    if total:
        best, n = max(counts.items(), key=lambda item: item[1])
        if n >= JSON_TYPE_THRESHOLD * total:
            return best
    return "mixed"


def _discover(conn, table: Table, source: str, base: list[ColumnElement]) -> list[JsonField]:
    seen: dict[str, int] = {}                 # key -> rows containing it
    types: dict[str, dict[str, int]] = {}     # key -> {mapped type: count}, nulls ignored
    for key, typ, n in conn.execute(_discovery_query(table, source, base)):
        if key in HIDDEN_JSON_KEYS:
            continue
        seen[key] = seen.get(key, 0) + n
        mapped = _JSONB_TYPES.get(typ)
        if mapped:
            per_key = types.setdefault(key, {})
            per_key[mapped] = per_key.get(mapped, 0) + n
    keys = sorted(seen, key=lambda k: (-seen[k], k))[:JSON_KEYS_MAX]
    return [
        JsonField(source, k, "range" if k in RANGE_SORT_KEYS else _detect_type(types.get(k, {})))
        for k in keys
    ]


def json_keys_snapshot() -> dict[str, list[JsonField]]:
    """The JSON keys discovered so far (no query): part of the workflow data version."""
    return {s: entry[1] for s, entry in list(_json_cache.items())}


def _get_json_fields(table: Table, base: list[ColumnElement]) -> dict[str, list[JsonField]]:
    """Expanded fields per JSON column. Missing or hidden columns are skipped silently."""
    sources = [s for s in JSON_EXPAND_COLUMNS if s in table.c and s not in HIDDEN_COLUMNS]

    def expired(s: str) -> bool:
        return s not in _json_cache or _json_cache[s][0] <= _time.monotonic()

    if any(expired(s) for s in sources):
        with _json_lock:
            stale = [s for s in sources if expired(s)]
            if stale:
                with read_connection() as conn:
                    for s in stale:
                        fields = _discover(conn, table, s, base)
                        _json_cache[s] = (_time.monotonic() + JSON_KEYS_CACHE_SECONDS, fields)
    return {s: _json_cache[s][1] for s in sources}


# ── Expressions ────────────────────────────────────────────────────────
def _json_value_expr(table: Table, f: JsonField):
    """source -> :key (jsonb), key as a bound parameter."""
    return _jsonb(table, f.source).op("->", return_type=JSONB)(bindparam(None, f.key, type_=Text))


def _json_text_expr(table: Table, f: JsonField):
    """source ->> :key (text), key as a bound parameter."""
    return _jsonb(table, f.source).op("->>", return_type=Text)(bindparam(None, f.key, type_=Text))


def _json_sort_expr(table: Table, f: JsonField):
    v = _json_value_expr(table, f)
    if f.type == "number":
        return case((func.jsonb_typeof(v) == "number", cast(v, Numeric)))
    if f.type == "boolean":
        return case((func.jsonb_typeof(v) == "boolean", cast(v, Boolean)))
    if f.type == "range":
        return cast(func.substring(_json_text_expr(table, f), RANGE_PATTERN), Numeric)
    if f.type in ("string", "mixed"):
        return _json_text_expr(table, f)
    return None                                               # json: not sortable


def _like_pattern(term: str) -> str:
    escaped = term.replace("/", "//").replace("%", "/%").replace("_", "/_")
    return f"%{escaped}%"


# ── Value conversion ───────────────────────────────────────────────────
def _to_json(value: Any) -> Any:
    if isinstance(value, datetime):   # check before date: datetime is a subclass of date
        return value.isoformat()      # as stored, no timezone conversion
    if isinstance(value, (date, time)):
        return value.isoformat()      # date -> YYYY-MM-DD, no time added
    if isinstance(value, (Decimal, uuid.UUID)):
        return str(value)
    if isinstance(value, list):       # PostgreSQL arrays
        return [_to_json(v) for v in value]
    return value                      # str/int/float/bool/None and JSON (dict/list) pass through


def _json_field_value(value: Any) -> Any:
    """pg8000 already decodes jsonb: str/int/float/bool/None stay as they are."""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)   # object/array


def _type_name(col) -> str:
    try:
        return str(col.type.compile(dialect=read_engine.dialect))
    except Exception:
        return type(col.type).__name__


# ── Errors: generic responses, server-side log without SQL or values ───
def _db_error(exc: Exception, stage: str) -> HTTPException:
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ())
    sqlstate = args[0].get("C") if args and isinstance(args[0], dict) else None
    logger.error("spin-leads %s failed: %s (SQLSTATE %s)", stage, type(exc).__name__, sqlstate)
    if sqlstate == "57014":   # query_canceled: statement_timeout
        return HTTPException(503, "Read database query timed out")
    return HTTPException(503, "Read database unavailable")


# ── Query (uncached) ───────────────────────────────────────────────────
# ── Branch (store) of a lead ───────────────────────────────────────────
BRANCH_FIELD_NAMES = ("branchid", "spinbranchid", "branch", "storeid", "store")


def _norm_name(name: str) -> str:
    return "".join(ch for ch in name.lower().split(".")[-1] if ch.isalnum())


def _branch_field(table: Table, json_fields: dict) -> tuple[str | None, Any]:
    """(output name, text expression) of the column holding the lead's branch id, if any.
    A real column (e.g. branch_id) wins over a key inside a JSON column (e.g. branchId)."""
    for wanted in BRANCH_FIELD_NAMES:
        for col in table.columns:
            if col.name not in HIDDEN_COLUMNS and _norm_name(col.name) == wanted:
                return col.name, cast(col, Text)
        for fields in json_fields.values():
            for f in fields:
                if _norm_name(f.key) == wanted:
                    return f.name, _json_text_expr(table, f)
    return None, None


PINCODE_FIELD_NAMES = ("pincode", "pin", "zipcode", "postalcode")
EVENT_FIELD_NAMES = ("occasiondate", "eventdate", "weddingdate")
BUDGET_FIELD_NAMES = ("estimatedbudgetpercard", "servicebudget", "budget")


def _named_field(table: Table, json_fields: dict, wanted_names: tuple[str, ...]) -> tuple[str | None, Any]:
    """(output name, text expression) of the first column / JSON key with one of these names."""
    for wanted in wanted_names:
        for col in table.columns:
            if col.name not in HIDDEN_COLUMNS and _norm_name(col.name) == wanted:
                return col.name, cast(col, Text)
        for fields in json_fields.values():
            for f in fields:
                if _norm_name(f.key) == wanted:
                    return f.name, _json_text_expr(table, f)
    return None, None


def spin_filter_options(ids: set[str] | None = None, flow: str = SPIN) -> dict:
    """Values for the filter dropdowns: the budget ranges and pincodes used on the flow's leads, with
    counts. ids: only count these workflow lead ids (a vendor's own leads); None = all."""
    if read_engine is None:
        return {"budgets": [], "pincodes": [], "has_branch": False, "has_pincode": False, "has_budget": False,
                "workflow_branches": {}, "workflow_total": 0, "workflow_other_services": {}}
    try:
        table = _get_table()
        json_fields = _get_json_fields(table, _required_filter(table))
        base = base_filter(table, flow)
        if ids is not None:
            pk_text = cast(list(table.primary_key.columns)[0], Text)
            base = base + [pk_text.in_(sorted(ids)) if ids else false()]
        _, branch_expr = _branch_field(table, json_fields)
        _, pin_expr = _named_field(table, json_fields, PINCODE_FIELD_NAMES)
        _, budget_expr = _named_field(table, json_fields, BUDGET_FIELD_NAMES)
        budgets = []
        if budget_expr is not None:
            # GROUP BY 1: the JSON key is a bound parameter, so repeating the expression
            # would make PostgreSQL see two different expressions
            query = select(budget_expr.label("v"), func.count()).select_from(table).where(*base).group_by(literal_column("1"))
            with read_connection() as conn:
                rows = [(v, n) for v, n in conn.execute(query).all() if v not in (None, "")]

            def first_number(v):
                digits = "".join(ch if ch.isdigit() else " " for ch in str(v)).split()
                return int(digits[0]) if digits else 10**9

            budgets = [{"value": v, "count": n} for v, n in sorted(rows, key=lambda r: (first_number(r[0]), str(r[0])))]
        pincodes = []
        if pin_expr is not None:
            # GROUP BY 1: same reason as above
            query = select(pin_expr.label("p"), func.count()).select_from(table).where(*base).group_by(literal_column("1"))
            with read_connection() as conn:
                rows = [(str(p).strip(), n) for p, n in conn.execute(query).all() if p not in (None, "") and str(p).strip()]
            merged: dict[str, int] = {}
            for p, n in rows:
                merged[p] = merged.get(p, 0) + n
            pincodes = [{"value": p, "count": n} for p, n in sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))][:1000]
        branch_counts: dict[str, int] = {}
        if branch_expr is not None:
            query = select(branch_expr.label("b"), func.count()).select_from(table).where(*base).group_by(literal_column("1"))
            with read_connection() as conn:
                branch_counts = {str(b): n for b, n in conn.execute(query).all() if b not in (None, "")}
        with read_connection() as conn:
            workflow_total = conn.execute(select(func.count()).select_from(table).where(*base)).scalar_one()
        services: dict[str, int] = {}
        if flow == SPIN:
            # GROUP BY 1: same reason as above; each value is split into its services
            query = (select(_detail_text(table, GIFT_KEY).label("s"), func.count()).select_from(table).where(*base)
                     .group_by(literal_column("1")))
            with read_connection() as conn:
                for value, n in conn.execute(query).all():
                    for service in split_services(value):
                        services[service] = services.get(service, 0) + n
        return {
            "budgets": budgets,
            "pincodes": pincodes,
            "has_branch": branch_expr is not None,
            "has_pincode": pin_expr is not None,
            "has_budget": budget_expr is not None,
            "workflow_branches": branch_counts,           # branch id -> workflow leads (merged with CRM leads below)
            "workflow_total": workflow_total,
            "workflow_other_services": services,          # service -> workflow leads (merged with CRM leads below)
        }
    except Exception:  # noqa: BLE001
        logger.warning("spin-leads: filter options unavailable", exc_info=True)
        return {"budgets": [], "pincodes": [], "has_branch": False, "has_pincode": False, "has_budget": False,
                "workflow_branches": {}, "workflow_total": 0, "workflow_other_services": {}}


def spin_branch_counts(flow: str = SPIN) -> dict[str, int]:
    """{branch id (text): number of listed leads of the flow}: workflow leads plus the CRM's own
    (archived ones left out). Workflow part empty if the branch isn't stored there."""
    counts = _workflow_branch_counts(flow)
    try:
        from sqlmodel import Session

        from app.db.session import engine
        from app.services import crm_spin_leads

        with Session(engine) as db:
            for lead in crm_spin_leads.active(db, flow):
                if lead.branch_id is not None:
                    counts[str(lead.branch_id)] = counts.get(str(lead.branch_id), 0) + 1
    except Exception:  # noqa: BLE001
        logger.warning("spin-leads: CRM branch counts unavailable", exc_info=True)
    return counts


def _workflow_branch_counts(flow: str = SPIN) -> dict[str, int]:
    if read_engine is None:
        return {}
    try:
        table = _get_table()
        base = base_filter(table, flow)
        name, expr = _branch_field(table, _get_json_fields(table, _required_filter(table)))
        if expr is None:
            return {}
        query = select(expr.label("b"), func.count()).select_from(table).where(*base).group_by(literal_column("1"))
        with read_connection() as conn:
            return {str(b): n for b, n in conn.execute(query).all() if b is not None}
    except Exception:  # noqa: BLE001
        logger.warning("spin-leads: branch counts unavailable", exc_info=True)
        return {}


def _search_condition(table, text_exprs: list, term: str, branch_expr, branch_ids, service_keys=None) -> Any:
    """WHERE part of a search: any visible text field contains the text (ILIKE, one bound parameter,
    % _ / escaped); phone-like text: the phone's digits contain its digits; branch ids from the city;
    service_keys: lead ids whose services the vendor sees contain it (vendor_services)."""
    pattern = bindparam("search_pattern", _like_pattern(term), type_=Text)
    parts = [e.ilike(pattern, escape=LIKE_ESCAPE) for e in text_exprs]
    digits = lead_filters.phone_term(term)
    if digits and "phone" in table.c:
        phone_digits = func.regexp_replace(cast(table.c["phone"], Text), "[^0-9]", "", "g")
        parts.append(phone_digits.like(bindparam("search_phone", f"%{digits}%", type_=Text)))
    if branch_ids and branch_expr is not None:
        parts.append(branch_expr.in_([str(i) for i in branch_ids]))
    workflow_keys = [str(k) for k in service_keys or () if not str(k).startswith("crm-")]
    if workflow_keys:
        parts.append(cast(list(table.primary_key.columns)[0], Text).in_(workflow_keys))
    return or_(*parts) if parts else false()


_EPOCH = datetime(1970, 1, 1)


def _ranked_window(added: list, start: int, length: int, term: str, branch, filters: dict, flow: str):
    """A search's page over the CRM leads (`added`, already matched) and the workflow leads: all ranked
    together (lead_filters.name_rank, then newest), then [start, start + length). Returns (the page's
    CRM leads, the page's workflow rows as list_spin_leads gives them with "total" = every workflow
    match, the page's keys in order)."""
    ranked = _workflow_ranked(term, branch, filters, flow)
    entries = [(lead_filters.name_rank(getattr(lead, "name", None), term), to_naive_utc(lead.created_at),
                lead.lead_key, lead) for lead in added]
    entries += [(rank, created, key, None) for key, rank, created in ranked]
    entries.sort(key=_search_sort_key)
    return _window_page([(e[2], e[3]) for e in entries[start:start + length]], len(ranked), flow)


def _window_page(window: list[tuple], workflow_total: int, flow: str):
    """window: the page's (key, CRM lead or None for a workflow row), in order. Loads only the page's
    workflow rows. Returns (the page's CRM leads, the workflow rows as list_spin_leads gives them with
    "total" = workflow_total, the page's keys in order)."""
    workflow_keys = [key for key, lead in window if lead is None]
    data = list_spin_leads(None, 1, max(1, len(workflow_keys)), None, None, "asc", None,
                           {"ids_in": workflow_keys}, 0, len(workflow_keys), flow=flow, count=False)
    data["total"] = workflow_total
    return [lead for _, lead in window if lead is not None], data, [key for key, _ in window]


def _key_number(key: str) -> int:
    """The number in a lead key ("crm-12" -> 12, "4306" -> 4306): the tie-break, as the primary key."""
    return int(re.sub(r"\D", "", str(key)) or 0)


def _sorted_window(added: list, start: int, length: int, sort: str, order: str, branch, filters: dict,
                   flow: str, use_cache: bool):
    """A page of the list without a search: the CRM leads (`added`, already matched) and the workflow
    leads sorted together by `sort` (crm_spin_leads.comparable; empty values last in both directions,
    then the higher / lower id), then [start, start + length). Returns as _window_page.

    Every matching workflow lead's sort value is read (one light query) and cached: _workflow_values."""
    from app.services import crm_spin_leads

    values = _workflow_values(sort, branch, filters, flow, use_cache)
    entries = [(crm_spin_leads._sort_value(lead, sort), lead.lead_key, lead) for lead in added]
    entries += [(crm_spin_leads.comparable(value), key, None) for key, value in values]
    desc = order == "desc"
    with_value = sorted((e for e in entries if e[0] is not None),
                        key=lambda e: (e[0], _key_number(e[1]), e[1]), reverse=desc)
    without = sorted((e for e in entries if e[0] is None), key=lambda e: (_key_number(e[1]), e[1]), reverse=desc)
    window = (with_value + without)[start:start + length]
    return _window_page([(key, lead) for _, key, lead in window], len(values), flow)


def _filters_key(filters: dict | None) -> str:
    """A short, stable fingerprint of the filters (they can hold hundreds of lead ids)."""
    import hashlib
    import json

    return hashlib.sha1(json.dumps(filters or {}, sort_keys=True, default=str).encode()).hexdigest()


def _workflow_cached(kind: tuple, filters: dict | None, load):
    """GET requests: the answer of a workflow query kept until the workflow table changes
    (data_version.WORKFLOW, re-read at most every DATA_VERSION_REUSE_SECONDS). The query's other inputs
    (filters, including the lead ids the CRM filters and the viewer's visibility turned into, branch,
    search, sort) are the key, so a change in the CRM's own data asks for another key. Other callers
    (exports, scripts) query every time."""
    from app.core import data_version, request_memo

    if not request_memo.active():
        return load()
    return response_cache.get_versioned(("spin", "workflow-query", *kind, _filters_key(filters)),
                                        lambda: data_version.version(None, (data_version.WORKFLOW,)), load)


def _workflow_values(sort: str, branch, filters: dict | None, flow: str, use_cache: bool = True) -> list:
    """[(lead id, sort value)] of every matching workflow lead. Without filters: the time-based cache the
    first pages always had (FRESH_SECONDS, refreshed in the background); with filters: _workflow_cached.
    The list and the stats share it."""
    def load():
        return list_spin_leads(None, 1, 1, None, sort, "asc", branch, filters or None, sort_values=True,
                               flow=flow)["values"]

    if not use_cache:
        return load()
    if not filters:
        return response_cache.get(("spin", "sort-values", sort, branch or None, flow), load,
                                  fresh=FRESH_SECONDS, stale=STALE_SECONDS)
    return _workflow_cached(("sort-values", sort, branch or None, flow), filters, load)


def _workflow_ranked(term: str, branch, filters: dict | None, flow: str) -> list:
    """[(lead id, name rank, created)] of every workflow lead matching a search (_workflow_cached)."""
    return _workflow_cached(
        ("ranked", term, branch or None, flow), filters,
        lambda: list_spin_leads(None, 1, 1, term, None, "asc", branch, filters or None, ranked=True,
                                flow=flow)["ranked"])


def default_sort() -> str:
    """The list's sort when none is asked for: the workflow table's created column (newest first)."""
    table = _get_table()
    return next((c for c in ("created_at", "createdAt", "created") if c in table.c), "created_at")


def _search_sort_key(entry: tuple) -> tuple:
    """(rank, created naive UTC, key, …): rank, then newest (no date last), then the higher id."""
    rank, created, key = entry[0], entry[1], entry[2]
    return (rank, created is None, -(created - _EPOCH).total_seconds() if created else 0, -_key_number(key), key)


def list_spin_leads(
    _admin: Any = None,
    page: int = 1,
    page_size: int = 50,
    search: str | None = None,
    sort: str | None = None,
    order: Literal["asc", "desc"] = "asc",
    branch: str | None = None,
    filters: dict | None = None,
    offset: int | None = None,
    limit: int | None = None,
    keys_only: bool = False,
    flow: str = SPIN,
    ranked: bool = False,
    sort_values: bool = False,
    count: bool = True,
):
    """offset/limit override page/page_size (used to page after the CRM's own spin leads).
    flow: spin or koc_to_dhruva (which rows of spin_lead; see the module docstring).
    keys_only=True: {"keys": [every matching lead id as text], "total"}, no rows (stats).
    ranked=True: {"ranked": [(lead id as text, name rank, created_at naive UTC)] for every match, "total"}
    (merged_page ranks a search over workflow and CRM leads; see lead_filters.search_order).
    sort_values=True (needs sort): {"values": [(lead id as text, its sort value)] for every match, "total"}
    (merged_page sorts workflow and CRM leads together; see _sorted_window).
    count=False: no count(*) ("total" None), for callers that know the total (_window_page).

    search: any case, partial, over the visible text fields; phone-like text also over the phone's
    digits (lead_filters.phone_term); and filters["search_branch_ids"]: leads of branches whose city
    matches (filters_for).

    filters (all optional):
      pincode        leads whose pincode starts with this
      budget         exact budget value (e.g. "10-20")
      other_services otherWeddingServices contains this (any case)
      ids_in         only these lead ids (from the CRM filters); [] = none
      ids_not_in     never these lead ids
      vendor         {manual_for, manual_other, branch_ids, pins, prefixes, fallback,
                      other_pins, other_prefixes}: leads whose effective vendor is one vendor
    """
    if read_engine is None:
        raise HTTPException(503, "Read database is not configured")

    try:
        table = _get_table()
        json_fields = _get_json_fields(table, _required_filter(table))   # one key list for every view
        base = base_filter(table, flow)         # applied to count and rows
    except RequiredFilterError:
        logger.error("spin-leads: REQUIRED_JSON_COLUMN is missing or hidden; refusing to list leads")
        raise HTTPException(503, "Read database unavailable")
    except NoSuchTableError:
        logger.error("spin-leads: table not found in the read database")
        raise HTTPException(404, "Table not found")
    except SQLAlchemyError as exc:
        raise _db_error(exc, "metadata")

    # Output layout, in table order. Hidden and binary columns are never selected;
    # JSON columns are replaced by their expanded fields.
    columns_meta: list[dict] = []
    select_exprs = []
    converters = []
    sortable: dict[str, Any] = {}       # name -> sort expression (None = not sortable)
    text_exprs = []                     # searchable expressions

    for col in table.columns:
        if col.name in HIDDEN_COLUMNS or isinstance(col.type, LargeBinary):
            continue
        if col.name in JSON_EXPAND_COLUMNS:
            for f in json_fields.get(col.name, []):
                expr = _json_value_expr(table, f)
                columns_meta.append({
                    "name": f.name, "type": f.type, "json_field": True,
                    "source": f.source, "key": f.key,
                })
                select_exprs.append(expr)
                converters.append(_json_field_value)
                sortable[f.name] = _json_sort_expr(table, f)
                if not ((filters or {}).get("search_skip_services") and f.key == GIFT_KEY):
                    text_exprs.append(_json_text_expr(table, f))   # vendors: not their hidden services
            continue
        columns_meta.append({"name": col.name, "type": _type_name(col)})
        select_exprs.append(col)
        converters.append(_to_json)
        sortable[col.name] = col
        if isinstance(col.type, String):
            text_exprs.append(cast(col, Text))

    # Sort: only names listed in "columns" (json-typed fields excluded); empty values last
    order_by = []
    if sort is not None:
        sort_expr = sortable.get(sort)
        if sort_expr is None:
            raise HTTPException(400, "Invalid sort column")
        order_by.append((sort_expr.desc() if order == "desc" else sort_expr.asc()).nulls_last())
    for pk in table.primary_key.columns:                      # stable paging
        if pk.name != sort:
            order_by.append(pk.desc() if order == "desc" else pk.asc())

    # Search: one bound parameter, % _ / escaped, ILIKE on visible fields only.
    # The required-key base filter always comes first.
    conditions = list(base)
    term = (search or "").strip()
    flt = filters or {}
    branch_name, branch_expr = _branch_field(table, json_fields)
    if term:
        conditions.append(_search_condition(table, text_exprs, term, branch_expr, flt.get("search_branch_ids"),
                                            flt.get("search_service_keys")))

    # Branch filter: only leads from this store
    if branch not in (None, ""):
        conditions.append(branch_expr == str(branch) if branch_expr is not None else false())

    # Other filters (pincode, budget, and the CRM-based ones turned into lead ids)
    pk_text = cast(list(table.primary_key.columns)[0], Text)
    _, pin_expr = _named_field(table, json_fields, PINCODE_FIELD_NAMES)
    _, budget_expr = _named_field(table, json_fields, BUDGET_FIELD_NAMES)

    if flt.get("pincode"):
        pin_pattern = bindparam("pin_pattern", _like_pattern(flt["pincode"]).strip("%") + "%", type_=Text)
        conditions.append(pin_expr.ilike(pin_pattern, escape=LIKE_ESCAPE) if pin_expr is not None else false())
    if flt.get("budget"):
        conditions.append(budget_expr == str(flt["budget"]) if budget_expr is not None else false())
    if flt.get("ids_in") is not None:
        ids = [str(i) for i in flt["ids_in"]]
        conditions.append(pk_text.in_(ids) if ids else false())
    if flt.get("ids_not_in"):
        conditions.append(pk_text.not_in([str(i) for i in flt["ids_not_in"]]))
    if flt.get("created_from") is not None:
        # Arrival date in a period: created_at is stored in UTC without a time zone
        created_col = next((table.c[c] for c in ("created_at", "createdAt", "created") if c in table.c), None)
        if created_col is None:
            conditions.append(false())
        else:
            conditions += [created_col >= flt["created_from"], created_col < flt["created_to"]]
    if flt.get("event_from") is not None or flt.get("event_to") is not None:
        # Event date: the occasion date (YYYY-MM-DD text in the JSON); other texts never match
        _, event_expr = _named_field(table, json_fields, EVENT_FIELD_NAMES)
        if event_expr is None:
            conditions.append(false())
        else:
            day = func.substr(event_expr, 1, 10)
            conditions.append(event_expr.op("~", is_comparison=True)(bindparam(None, r"^\d{4}-\d{2}-\d{2}", type_=Text)))
            if flt.get("event_from") is not None:
                conditions.append(day >= bindparam(None, flt["event_from"], type_=Text))
            if flt.get("event_to") is not None:
                conditions.append(day <= bindparam(None, flt["event_to"], type_=Text))
    if flt.get("no_workflow"):
        conditions.append(false())                     # origin asked for has no workflow leads
    if flt.get("other_services"):                       # Other wedding services contains (any case)
        pattern = bindparam("services_pattern", _like_pattern(flt["other_services"]), type_=Text)
        conditions.append(_detail_text(table, GIFT_KEY).ilike(pattern, escape=LIKE_ESCAPE))
    if flt.get("occasion"):                             # occasion type contains (any case)
        pattern = bindparam("occasion_pattern", _like_pattern(flt["occasion"]), type_=Text)
        conditions.append(_detail_text(table, "occasionType").ilike(pattern, escape=LIKE_ESCAPE))
    if flt.get("quantity_min") is not None:
        conditions.append(_number_expr(table, KOC_QUANTITY_KEY) >= flt["quantity_min"])
    if flt.get("quantity_max") is not None:
        conditions.append(_number_expr(table, KOC_QUANTITY_KEY) <= flt["quantity_max"])
    if flt.get("reason") == "budget":
        conditions.append(koc_budget_hit(table))
    elif flt.get("reason") == "quantity":
        conditions += [koc_budget_hit(table) == false(), koc_quantity_hit(table)]

    if keys_only:
        try:
            with read_connection() as conn:
                keys = [str(k) for k in conn.execute(select(pk_text).where(*conditions)).scalars()]
        except SQLAlchemyError as exc:
            raise _db_error(exc, "query")
        return {"keys": keys, "total": len(keys)}

    if sort_values:
        try:
            with read_connection() as conn:
                rows = conn.execute(select(pk_text, sortable[sort]).where(*conditions)).all()
        except SQLAlchemyError as exc:
            raise _db_error(exc, "query")
        return {"values": [(str(k), v) for k, v in rows], "total": len(rows)}

    if ranked:
        created_col = next((table.c[c] for c in ("created_at", "createdAt", "created") if c in table.c), None)
        name_col = table.c["name"] if "name" in table.c else None
        rank = (lead_filters.name_rank_expr(cast(name_col, Text), term) if name_col is not None and term
                else literal(lead_filters.RANK_OTHER))
        try:
            with read_connection() as conn:
                rows = conn.execute(select(pk_text, rank, created_col if created_col is not None else null())
                                    .where(*conditions)).all()
        except SQLAlchemyError as exc:
            raise _db_error(exc, "query")
        out = [(str(k), int(r), to_naive_utc(c)) for k, r, c in rows]
        return {"ranked": out, "total": len(out)}

    query = (
        select(*(e.label(f"f{i}") for i, e in enumerate(select_exprs)))
        .where(*conditions)
        .order_by(*order_by)
        .limit(page_size if limit is None else limit)
        .offset((page - 1) * page_size if offset is None else offset)
    )
    count_query = select(func.count()).select_from(table).where(*conditions)

    try:
        with read_connection() as conn:
            total = conn.execute(count_query).scalar_one() if count else None
            rows = conn.execute(query).all()
    except SQLAlchemyError as exc:
        raise _db_error(exc, "query")

    names = [m["name"] for m in columns_meta]
    return {
        "columns": columns_meta,
        "items": [
            {name: conv(value) for name, conv, value in zip(names, converters, row)}
            for row in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "branch_column": branch_name,
    }


# ── Endpoint (cached) ──────────────────────────────────────────────────
# The workflow database is remote, so the sort values of an unfiltered list are kept in memory:
# repeat requests are answered quickly and refreshed in the background (app/core/response_cache.py).
FRESH_SECONDS = 60
STALE_SECONDS = 1800


def _spin_location_keys(columns: list[dict]) -> tuple[str | None, str | None]:
    """Names of the pincode and city/location fields in this table's output, if any."""
    names = [c["name"] for c in columns]
    lower = {n: n.lower().split(".")[-1] for n in names}
    pin = next((n for n in names if "pincode" in lower[n] or lower[n] == "pin"), None)
    city = next((n for n in names if "city" in lower[n] or "location" in lower[n]), None)
    return pin, city


@dataclass
class SpinFilters:
    common: lead_filters.CommonFilters
    branch: str | None = None
    pincode: str | None = None
    budget: str | None = None
    other_services: str | None = None


def spin_filters(
    common: Annotated[lead_filters.CommonFilters,
                      Depends(common_filter_params(lead_filters.SPIN_ORIGINS, "Spin leads"))],
    branch: str | None = Query(None, description="Only leads from this branch id"),
    pincode: str | None = Query(None, max_length=10, description="Pincode starts with"),
    budget: str | None = Query(None, max_length=50, description="Exact budget value, e.g. 10-20"),
    other_services: str | None = Query(None, max_length=200,
                                       description="Other wedding services contains this (any case), e.g. "
                                                   "Wedding Gifts & Return Gifts"),
) -> SpinFilters:
    pin = "".join(ch for ch in (pincode or "") if ch.isdigit()) or (pincode or "").strip() or None
    return SpinFilters(common, branch or None, pin, budget or None, (other_services or "").strip() or None)


Filters = Annotated[SpinFilters, Depends(spin_filters)]


def filters_for(db, viewer, f: SpinFilters, flow: str = SPIN) -> dict:
    """What list_spin_leads (PostgreSQL) and crm_spin_leads.matching (CRM leads) apply. CRM filters
    and visibility become lead ids, from the same assignment map as vendor visibility. Shared by
    the list and the export."""
    c = f.common
    flt: dict = {}
    if f.pincode:
        flt["pincode"] = f.pincode
    if f.budget:
        flt["budget"] = f.budget
    if getattr(f, "other_services", None):
        flt["other_services"] = f.other_services
    keys = lead_filters.allowed_keys(db, flow, viewer, c)
    if keys is not None:
        flt["ids_in"] = sorted(keys)
    if c.period is not None:
        # Arrived in the period (IST days): created_at is stored in UTC without a time zone
        start, end = c.period.utc_bounds()
        flt["created_from"], flt["created_to"] = start.replace(tzinfo=None), end.replace(tzinfo=None)
    if c.event_from is not None:
        flt["event_from"] = c.event_from.isoformat()
    if c.event_to is not None:
        flt["event_to"] = c.event_to.isoformat()
    if c.origins:
        flt["origins"] = list(c.origins)
        flt["no_workflow"] = "workflow" not in c.origins
    if c.search:                              # search also finds leads by their branch's city
        ids = search_branch_ids(db, c.search)
        if ids:
            flt["search_branch_ids"] = ids
    if flow == SPIN:
        _vendor_service_filters(db, viewer, flt, c.search)
    return flt


def _vendor_service_filters(db, viewer, flt: dict, search: str | None) -> None:
    """A vendor login (app/services/vendor_services.py): the Other services filter matches only what the
    vendor sees of the value (lead ids instead of the text), and the search reads the Other wedding
    services text only as the vendor sees it (search_skip_services + search_service_keys)."""
    from app.services import vendor_services

    view = vendor_services.view_for(db, vendor_services.restricted_vendor(viewer))
    if view is None:
        return
    keys = set(flt["ids_in"]) if flt.get("ids_in") is not None else None
    if flt.get("other_services"):
        found = vendor_services.keys_matching(db, keys, view, flt.pop("other_services"))
        keys = found if keys is None else keys & found
        flt["ids_in"] = sorted(keys)
    term = (search or "").strip()
    if term:
        flt["search_skip_services"] = True
        flt["search_service_keys"] = sorted(vendor_services.keys_matching(db, keys, view, term))


def search_branch_ids(db, text: str) -> list[str]:
    """Branch ids (text) whose city contains the text (any case): the Branches page and the built-in
    stores, as the list shows them."""
    from app.services.branches import branches_by_id
    from app.services.stores import STORES

    t = (text or "").strip().casefold()
    if not t:
        return []
    found = {str(b["id"]) for b in branches_by_id(db).values() if t in str(b.get("city") or "").casefold()}
    known = {str(k) for k in branches_by_id(db)}
    found |= {str(s["id"]) for s in STORES.values()
              if str(s["id"]) not in known and t in str(s.get("city") or "").casefold()}
    return sorted(found)


def filter_options(viewer, db, flow: str = SPIN) -> dict:
    """Values for the filter dropdowns, with counts over the flow's leads the viewer may see (vendor
    users: their own): budgets and pincodes (workflow leads), branches, origins, update counts, and
    vendors (admins only). Also which filters this data supports (has_*)."""
    from app.services import crm_spin_leads
    from app.services.branches import branches_by_id
    from app.services.stores import store_for

    from app.core import data_version

    visible = access.visible_keys(db, viewer, flow)
    if visible is None:                       # every lead of the flow (admins; Dhruva logins on koc_to_dhruva)
        # workflow counts only: kept until the workflow data changes (10 min at most)
        base = response_cache.get_versioned(("spin", "filter-options") + (() if flow == SPIN else (flow,)),
                                            lambda: data_version.version(db, (data_version.WORKFLOW,)),
                                            lambda: spin_filter_options(None, flow))
    else:                                     # a vendor's leads: kept until they or the workflow data change
        base = response_cache.get_versioned(
            ("spin", "filter-options", "vendor", viewer.vendor_id, flow),
            lambda: data_version.version(db, data_version.SOURCE_TABLES[flow]),
            lambda: spin_filter_options({k for k in visible if not k.startswith("crm-")}, flow))
    crm = [lead for lead in crm_spin_leads.active(db, flow) if visible is None or lead.lead_key in visible]

    branch_counts = dict(base.get("workflow_branches", {}))
    for lead in crm:
        if lead.branch_id is not None:
            branch_counts[str(lead.branch_id)] = branch_counts.get(str(lead.branch_id), 0) + 1
    known = list(branches_by_id(db).values())
    branches = []
    for branch_id, n in branch_counts.items():
        store = store_for(branch_id, known)
        branches.append({"id": branch_id, "name": store["name"] if store else None, "count": n})
    branches.sort(key=lambda b: (-b["count"], str(b["name"] or b["id"]).lower()))

    origins = [{"value": "workflow", "count": base.get("workflow_total", 0)}] + [
        {"value": o, "count": sum(1 for lead in crm if lead.origin == o)} for o in ("added", "imported")
    ]
    keys = visible if visible is not None else set(access.assignments(db, flow))
    out = {k: v for k, v in base.items() if not k.startswith("workflow_")}
    if flow == SPIN:                          # Other wedding services: each service with its lead count
        from app.services import vendor_services

        view = vendor_services.view_for(db, vendor_services.restricted_vendor(viewer))
        if view is not None and visible is not None:      # vendors: what their own leads show
            services = vendor_services.service_counts(db, set(visible), view)
        else:
            services = dict(base.get("workflow_other_services", {}))
            for lead in crm:
                for service in split_services((lead.additional_details or {}).get(GIFT_KEY)):
                    services[service] = services.get(service, 0) + 1
        out["other_services"] = [{"value": s, "count": n}
                                 for s, n in sorted(services.items(), key=lambda kv: (-kv[1], kv[0].casefold()))]
    return {
        **out,
        "branches": branches,
        "origins": origins,
        "updates": lead_filters.update_options(db, flow, keys, viewer),
        "vendors": lead_filters.vendor_options(db, viewer),
    }


def stats(viewer, db, f: SpinFilters, flow: str = SPIN) -> dict:
    """{total, kpis} over exactly the leads the list shows for the same filters (workflow and
    CRM leads; vendor users: their own). total equals the list's total."""
    from app.services import crm_spin_leads, kpis

    filters = filters_for(db, viewer, f, flow)
    added = crm_spin_leads.matching(db, f.common.search, None, "asc", f.branch, filters, flow)
    # The workflow leads the list pages over: the same cached query as the list's (_workflow_values /
    # _workflow_ranked), so stats and the first page cost one workflow query between them
    term = (f.common.search or "").strip()
    if term:
        workflow_keys = [key for key, _, _ in _workflow_ranked(term, f.branch, filters, flow)]
    else:
        workflow_keys = [key for key, _ in _workflow_values(default_sort(), f.branch, filters, flow)]
    keys = [lead.lead_key for lead in added] + workflow_keys
    from app.services import lead_crm

    return {"total": len(keys), "kpis": kpis.for_keys(db, flow, keys, lead_crm.viewer_copy(viewer))}


def list_page(viewer, db, f: SpinFilters, page: int, page_size: int, sort, order, flow: str = SPIN) -> dict:
    """Filters: app/services/lead_filters.py (common) + branch, pincode, budget. Vendor users only
    ever get their own leads (vendor_id / unassigned are ignored for them)."""
    from app.services import also_in, phones

    data = merged_page(db, (page - 1) * page_size, page_size, f.common.search, sort, order, f.branch,
                       filters_for(db, viewer, f, flow), flow=flow)
    pk = next((c.name for c in _get_table().primary_key.columns), "id")
    keys = [str(i.get(pk)) for i in data["items"]]
    e164_of = also_in.page_phones(db, flow, [k for k in keys if k.startswith("crm-")])   # CRM leads
    for item, key in zip(data["items"], keys):                                          # workflow leads
        if key not in e164_of and item.get("phone"):
            e164 = phones.normalize(str(item["phone"]), lenient=True).e164
            if e164:
                e164_of[key] = e164
    also_in.attach(db, viewer, flow, data["items"], key_of=lambda i: i.get(pk), e164_of=e164_of)
    from app.services import lead_crm

    data["items"] = [lead_crm.for_viewer(i, viewer) for i in data["items"]]     # vendor logins: their own copy
    vendor_services_view(db, viewer, data, flow)
    return {**data, "page": page, "page_size": page_size}


def main_service_column(columns: list[dict]) -> str | None:
    """The list's column holding the main service (additional_details.service), if any."""
    return next((c["name"] for c in columns if _norm_name(c["name"]) == _norm_name(MAIN_SERVICE_KEY)), None)


def vendor_services_view(db, viewer, data: dict, flow: str = SPIN) -> None:
    """Vendor logins (spin): each item's Other wedding services, only the ones the vendor's rules match,
    with the main service first when it matches (app/services/vendor_services.py). The list, the lead panel and the export. In place."""
    from app.services import vendor_services

    if flow != SPIN:
        return
    view = vendor_services.view_for(db, vendor_services.restricted_vendor(viewer))
    if view is None:
        return
    names = [c["name"] for c in data.get("columns", []) if _norm_name(c["name"]) == _norm_name(GIFT_KEY)]
    main_key = main_service_column(data.get("columns", []))
    for item in data.get("items", []):
        main = item.get(main_key) if main_key else None
        for name in names:
            if name in item:
                item[name] = vendor_services.visible(view, item[name], main)


@router.get("/filter-options")
def spin_leads_filter_options(viewer: LeadViewer, db: DbSession):
    """Spin leads: see `filter_options`."""
    return filter_options(viewer, db, SPIN)


@router.get("/stats")
def spin_lead_stats(viewer: LeadViewer, db: DbSession, f: Filters):
    """Spin leads: see `stats`."""
    return stats(viewer, db, f, SPIN)


@router.get("")
def spin_leads_endpoint(
    viewer: LeadViewer,
    db: DbSession,
    f: Filters,
    page: int = Query(1, ge=1),
    page_size: PageSize = 10,
    sort: str | None = Query(None, description="Column name or additional_details.<key>; none: newest first"),
    order: Literal["asc", "desc"] = Query("asc"),
):
    """Spin leads (live workflow rows and every CRM spin lead): see `list_page`."""
    return list_page(viewer, db, f, page, page_size, sort, order, SPIN)


def merged_page(db, start: int, length: int, search, sort, order, branch, filters: dict, use_cache: bool = True,
                flow: str = SPIN) -> dict:
    """Rows [start, start + length) of the combined list of a flow, with CRM details and branch.

    Spin leads added/imported in the CRM (MySQL, archived ones left out) and the workflow leads
    (PostgreSQL) are sorted together by `sort` (_sorted_window); no sort = newest first (the created
    column, descending, whatever `order` says). Paging runs over both. The CRM ones are read fresh
    every time. With a search, both are ranked together instead (name rank, then newest; the sort is
    ignored): see _ranked_window. An unknown sort name is rejected with 400 by list_spin_leads. Also
    used by the export."""
    from app.services import crm_spin_leads, lead_crm
    from app.services.branches import branches_by_id

    if not sort:                              # no sort asked for: newest first
        sort, order = default_sort(), "desc"
    added = crm_spin_leads.matching(db, search, None, "asc", branch, filters, flow)

    # The page's lead keys in order: CRM and workflow leads together, ranked (search) or sorted.
    # Filters that use the CRM's own data change whenever someone edits a lead: those are not cached.
    if (search or "").strip():
        added_page, data, page_keys = _ranked_window(added, start, length, search.strip(), branch, filters, flow)
    else:
        added_page, data, page_keys = _sorted_window(added, start, length, sort, order, branch, filters, flow,
                                                     use_cache)
    items = [crm_spin_leads.to_item(lead, data["columns"]) for lead in added_page] + [
        {**item, "origin": "workflow"} for item in data["items"]
    ]

    # Sidecar: the workflow database is read-only, so the CRM details (vendor, update,
    # quote, conversion amount) come from our own crm_lead_meta table, matched by the lead's id.
    pk = next((c.name for c in _get_table().primary_key.columns), "id")
    position = {k: i for i, k in enumerate(page_keys)}      # CRM and workflow rows in page order
    items.sort(key=lambda i: position.get(str(i.get(pk)), len(position)))
    pin_key, city_key = _spin_location_keys(data["columns"])
    branch_key = data.get("branch_column")
    branches = branches_by_id(db)

    def branch_of(item):
        return branches.get(str(item.get(branch_key))) if branch_key and item.get(branch_key) is not None else None

    # is_gift is shown on the lead; the partner rules (app/services/assignment_rules.py) match the
    # services below (CRM leads: their details; workflow rows: otherWeddingServices); received = created_at
    gift_keys = {lead.lead_key for lead in added_page if is_gift_details(lead.additional_details)}
    services_key = next((c["name"] for c in data["columns"] if _norm_name(c["name"]) == _norm_name(GIFT_KEY)), None)

    def gift_of(item) -> bool:
        if str(item.get(pk)) in gift_keys:
            return True
        return item.get("origin") == "workflow" and bool(services_key) and is_gift(item.get(services_key))

    # Partner rules and service conditions (assignment_rules): the lead's otherWeddingServices value and
    # its main service
    added_services = {lead.lead_key: crm_spin_leads.services_of(lead) for lead in added_page}
    added_main = {lead.lead_key: crm_spin_leads.main_service_of(lead) for lead in added_page}
    main_key = main_service_column(data["columns"])

    def main_of(item) -> str | None:
        key = str(item.get(pk))
        if key in added_main:
            return added_main[key]
        value = item.get(main_key) if main_key else None
        return None if value is None else str(value)

    def services_of(item) -> str | None:
        key = str(item.get(pk))
        if key in added_services:
            return added_services[key]
        value = item.get(services_key) if services_key else None
        return None if value is None else str(value)

    items = lead_crm.attach(
        db,
        flow,
        items,
        key=lambda i: i.get(pk),
        location=lambda i: (i.get(city_key) if city_key else None) or ((branch_of(i) or {}).get("city")),
        pincode=lambda i: str(i.get(pin_key) or "") if pin_key else None,
        branch_vendor=lambda i: (branch_of(i) or {}).get("vendor_id"),
        gift=gift_of if flow == SPIN else None,
        received=lambda i: i.get("created_at"),
        services=services_of if flow == SPIN else None,
        branch_id=(lambda i: i.get(branch_key)) if branch_key else None,     # branch vendor rules (by date)
        main_service=main_of if flow == SPIN else None,
    )
    # The lead's branch (store), from the Branches page
    for item in items:
        b = branch_of(item)
        item["branch"] = (
            {"id": b["id"], "name": b["name"], "code": b["code"], "city": b["city"]}
            if b
            else ({"id": item.get(branch_key), "name": f"Branch {item.get(branch_key)}", "code": None, "city": None} if branch_key and item.get(branch_key) is not None else None)
        )
    return {**data, "items": items, "total": data["total"] + len(added)}


def warm_first_pages() -> None:
    """Load the sort values the Spin leads tab opens with (newest first), before anyone asks."""
    if read_engine is None:
        return
    try:
        sort = default_sort()
    except Exception:  # noqa: BLE001
        logger.warning("spin-leads: could not warm the first page", exc_info=True)
        return
    response_cache.warm(("spin", "sort-values", sort, None, SPIN),
                        lambda: list_spin_leads(None, 1, 1, None, sort, "desc", None, None,
                                                sort_values=True)["values"])