"""Copy the Kwik Engage campaign sheet (KWIK_SHEET_ID, tab KWIK_SHEET_TAB) into crm_kwik_contacts.

The sheet has one row per message sent: Name, Ph no, Status (accepted / delivered / seen / failed),
Sent At, Delivered At, Seen At (ISO times in UTC, "---" when empty), Campaign, Source. Other columns
(Campaign type, Campaign date) are ignored. The table has one row per phone (last 10 digits):
  name, status, campaign, source   of the phone's latest send (by Sent At, then sheet order)
  statuses                         {status: {"at": earliest Sent At, "campaign": its campaign}}
  first_seen_at / last_seen_at     earliest Sent At / latest Sent, Delivered or Seen At
  sheet_rows                       how many rows the phone has
Every row is synced, whatever its status; which statuses make a phone "already with KOC" is decided
when checking (KWIK_BLOCKING_STATUSES). Phones that leave the sheet are kept. Rows without a phone
of at least 10 digits are skipped.

When it runs: only in the background, every KWIK_SYNC_MINUTES (sync_scheduler.kwik_loop; 0 = off).
Uploads never wait for it: the "already with KOC" check reads crm_kwik_contacts as it is.

Writes: only new and changed phones (row_hash differs), as a bulk upsert (MySQL INSERT ... ON DUPLICATE
KEY UPDATE on the unique phone; SQLite ON CONFLICT). Unchanged phones are not written.

One sync at a time across every server process: a database lock (MySQL GET_LOCK, held on its own
connection for the whole sync and released at the end, or by MySQL if the process dies), plus a
process lock. A scheduled run is skipped when another process synced less than 90% of
KWIK_SYNC_MINUTES ago, so several processes still give one sync per interval. Other databases (the
tests' SQLite) have the process lock only.
Each run is logged in crm_sheet_sync_runs (source "kwik").
"""
import hashlib
import logging
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, text
from sqlmodel import Session, col, select

from app.core.config import settings
from app.models.kwik_contact import CAMPAIGN_MAX, NAME_MAX, SOURCE_MAX, STATUS_MAX, KwikContact
from app.models.sheet_sync_run import SheetSyncRun

logger = logging.getLogger(__name__)

SOURCE = "kwik"                     # crm_sheet_sync_runs.source
DB_LOCK_NAME = "crm_kwik_sync"      # MySQL GET_LOCK name (server-wide)
WRITE_CHUNK = 1000
UPSERT_COLUMNS = ("name", "status", "campaign", "source", "statuses", "first_seen_at", "last_seen_at",
                  "sheet_rows", "row_hash", "synced_at")
_lock = threading.Lock()

# Sheet headings (case, spaces and punctuation ignored) -> field
HEADINGS = {
    "phno": "phone", "phone": "phone", "phonenumber": "phone", "name": "name", "status": "status",
    "sentat": "sent_at", "deliveredat": "delivered_at", "seenat": "seen_at", "campaign": "campaign",
    "source": "source",
}


class KwikSyncError(Exception):
    """The sheet can't be used (no phone column)."""


class SyncAlreadyRunning(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def enabled() -> bool:
    return bool(settings.KWIK_SHEET_ID and settings.GOOGLE_SERVICE_ACCOUNT_FILE)


_NON_DIGIT = re.compile(r"\D")


def last10(value: Any) -> str | None:
    text = str(value or "")
    digits = text if text.isdigit() else _NON_DIGIT.sub("", text)
    return digits[-10:] if len(digits) >= 10 else None


def parse_time(text: Any) -> datetime | None:
    """'2026-05-15T07:06:15.255Z' -> aware UTC datetime; '---', empty or unreadable -> None."""
    value = str(text or "").strip()
    if not value or value[0] == "-":
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or not parsed.utcoffset():
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _cut(value: Any, size: int) -> str | None:
    text = " ".join(str(value or "").split())
    return text[:size] or None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def fetch_values() -> list[list[str]]:
    """Every cell of the tab, as displayed (row 1: the headings). Read-only service account."""
    from app.services import google_sheets

    sheet = google_sheets._get_client().open_by_key(settings.KWIK_SHEET_ID)
    return sheet.worksheet(settings.KWIK_SHEET_TAB).get_all_values()


def contacts_from_values(values: list[list[str]]) -> tuple[dict[str, dict], int]:
    """({phone: contact fields}, rows read) from the sheet's cells (about 120,000 rows: kept fast)."""
    if not values:
        return {}, 0
    index: dict[str, int] = {}
    for i, heading in enumerate(values[0]):
        name = HEADINGS.get(re.sub(r"[^a-z0-9]", "", heading.lower()))
        if name and name not in index:
            index[name] = i
    if "phone" not in index:
        raise KwikSyncError(f"No 'Ph no' column in {settings.KWIK_SHEET_TAB}. Columns: {', '.join(values[0])}")
    absent = len(values[0]) + 1                     # an index no row has: the column is missing
    i_phone, i_name, i_status, i_sent, i_delivered, i_seen, i_campaign, i_source = (
        index.get(k, absent) for k in ("phone", "name", "status", "sent_at", "delivered_at", "seen_at",
                                       "campaign", "source"))

    floor = datetime.min.replace(tzinfo=timezone.utc)
    out: dict[str, dict] = {}
    rows_read = 0
    for number, row in enumerate(values[1:], start=2):
        width = len(row)
        if not any(c.strip() for c in row):
            continue
        rows_read += 1
        phone = last10(row[i_phone]) if i_phone < width else None
        if phone is None:
            continue
        sent = parse_time(row[i_sent]) if i_sent < width else None
        status = (_cut(row[i_status], STATUS_MAX) or "").lower() or None if i_status < width else None
        campaign = _cut(row[i_campaign], CAMPAIGN_MAX) if i_campaign < width else None
        c = out.get(phone)
        if c is None:
            c = out[phone] = {"phone": phone, "statuses": {}, "first_seen_at": None, "last_seen_at": None,
                              "sheet_rows": 0, "_order": None}
        c["sheet_rows"] += 1
        if sent and (c["first_seen_at"] is None or sent < c["first_seen_at"]):
            c["first_seen_at"] = sent
        for t in (sent, parse_time(row[i_delivered]) if i_delivered < width else None,
                  parse_time(row[i_seen]) if i_seen < width else None):
            if t and (c["last_seen_at"] is None or t > c["last_seen_at"]):
                c["last_seen_at"] = t
        if status:
            known = c["statuses"].get(status)       # (earliest Sent At, its campaign)
            if known is None or (sent and (known[0] is None or sent < known[0])):
                c["statuses"][status] = (sent, campaign)
        order = (sent or floor, number)
        if c["_order"] is None or order >= c["_order"]:
            c["_order"] = order
            c.update(name=_cut(row[i_name], NAME_MAX) if i_name < width else None, status=status,
                     campaign=campaign, source=_cut(row[i_source], SOURCE_MAX) if i_source < width else None)
    for c in out.values():
        del c["_order"]
        c["statuses"] = {k: {"at": _iso(at), "campaign": camp} for k, (at, camp) in sorted(c["statuses"].items())}
        c["row_hash"] = hashlib.sha1(repr((c["name"], c["status"], c["campaign"], c["source"], c["statuses"],
                                           _iso(c["first_seen_at"]), _iso(c["last_seen_at"]), c["sheet_rows"]))
                                     .encode("utf-8")).hexdigest()
    return out, rows_read


def _upsert(db: Session, rows: list[dict]) -> None:
    """INSERT ... ON DUPLICATE KEY UPDATE (MySQL) / ON CONFLICT (phone) DO UPDATE (SQLite)."""
    table = KwikContact.__table__
    dialect = db.get_bind().dialect.name
    for i in range(0, len(rows), WRITE_CHUNK):
        chunk = rows[i:i + WRITE_CHUNK]
        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert as mysql_insert

            stmt = mysql_insert(table)
            stmt = stmt.on_duplicate_key_update({c: stmt.inserted[c] for c in UPSERT_COLUMNS})
        else:
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            stmt = sqlite_insert(table)
            stmt = stmt.on_conflict_do_update(index_elements=["phone"],
                                              set_={c: stmt.excluded[c] for c in UPSERT_COLUMNS})
        db.execute(stmt, chunk)


def _write(db: Session, contacts: dict[str, dict], run: SheetSyncRun) -> None:
    """Upsert only new and changed phones (by row_hash); phones no longer in the sheet stay."""
    now = _now()
    existing = dict(db.exec(select(KwikContact.phone, KwikContact.row_hash)).all())
    new = [p for p in contacts if p not in existing]
    changed = [p for p, c in contacts.items() if p in existing and existing[p] != c["row_hash"]]
    _upsert(db, [{**contacts[p], "synced_at": now} for p in new + changed])
    run.inserted, run.updated = len(new), len(changed)
    run.unchanged = len(contacts) - len(new) - len(changed)


@contextmanager
def _db_lock(db: Session) -> Iterator[bool]:
    """Yields True when this process may sync. MySQL: GET_LOCK(DB_LOCK_NAME, 0) on a connection of its
    own, kept for the whole sync (a lock belongs to its connection; MySQL frees it if that connection
    dies). Other databases: always True (the process lock still applies)."""
    bind = db.get_bind()
    if bind.dialect.name != "mysql":
        yield True
        return
    engine = getattr(bind, "engine", bind)
    with engine.connect() as conn:
        got = conn.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": DB_LOCK_NAME}).scalar()
        try:
            yield got == 1
        finally:
            if got == 1:
                conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": DB_LOCK_NAME})


def _run(db: Session, trigger: str, values: list[list[str]] | None = None) -> SheetSyncRun:
    """One sync; the caller holds the locks. Never raises: a failure is a failed run."""
    run = SheetSyncRun(source=SOURCE, trigger=trigger, started_at=_now())
    try:
        contacts, run.rows_read = contacts_from_values(fetch_values() if values is None else values)
        _write(db, contacts, run)
        run.status = "success"
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        run = SheetSyncRun(source=SOURCE, trigger=trigger, started_at=run.started_at, status="failed",
                           error=str(exc)[:1000])
        logger.warning("Kwik sync failed: %s", exc)
    run.finished_at = _now()
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def run_sync(db: Session, trigger: str = "manual", values: list[list[str]] | None = None,
             skip_if_synced_within: timedelta | None = None) -> SheetSyncRun | None:
    """Sync now. Raises SyncAlreadyRunning when a sync is running in this or another process.
    skip_if_synced_within: return None (nothing done) when the last successful sync is that recent
    (checked after taking the locks). values: the sheet's cells (tests); None = read the sheet."""
    if not _lock.acquire(blocking=False):
        raise SyncAlreadyRunning("A Kwik sync is already running in this process.")
    try:
        with _db_lock(db) as got:
            if not got:
                raise SyncAlreadyRunning("A Kwik sync is already running in another process.")
            if skip_if_synced_within is not None:
                at = last_success_at(db)
                if at is not None and _now() - at < skip_if_synced_within:
                    return None
            return _run(db, trigger, values)
    finally:
        _lock.release()


def last_success(db: Session) -> SheetSyncRun | None:
    return db.exec(select(SheetSyncRun).where(SheetSyncRun.source == SOURCE, SheetSyncRun.status == "success")
                   .order_by(col(SheetSyncRun.id).desc()).limit(1)).first()


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def last_success_at(db: Session) -> datetime | None:
    run = last_success(db)
    return _aware(run.finished_at) if run else None          # MySQL gives naive UTC


def status(db: Session) -> dict:
    """For the stats: {last_success_at, rows_read (sheet rows of that sync), contacts (phones in
    crm_kwik_contacts), stale (no successful sync, or older than KWIK_STALE_MINUTES),
    stale_after_minutes}."""
    run = last_success(db)
    at = _aware(run.finished_at) if run else None
    return {
        "last_success_at": at.isoformat() if at else None,
        "rows_read": run.rows_read if run else None,
        "contacts": db.exec(select(func.count()).select_from(KwikContact)).one(),
        "stale": at is None or _now() - at > timedelta(minutes=settings.KWIK_STALE_MINUTES),
        "stale_after_minutes": settings.KWIK_STALE_MINUTES,
    }
