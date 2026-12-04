"""Runs the Google Sheet syncs in the background every GOOGLE_SHEETS_SYNC_MINUTES, and the Kwik
Engage contacts sync (app/services/kwik_sync.py) every KWIK_SYNC_MINUTES.

Started from main.py's lifespan. Set GOOGLE_SHEETS_SYNC_MINUTES=0 / KWIK_SYNC_MINUTES=0 to turn them
off (the "Sync now" button still works). Sheet syncs: with several server processes in production, run
them in only one. The Kwik sync is safe in every process: a database lock (MySQL GET_LOCK) lets one sync
at a time, and a run is skipped when another process synced less than 90% of the interval ago.

Cache warm-up (warm_loop, every CACHE_WARM_SECONDS, at least 30 s): reads the data versions of the lead
tables and the workflow table (app/core/data_version.py) and, only when they changed since its last
warm-up, rebuilds the vendor assignment map of every source and the spin list's first page, so the
first visitor after a change doesn't wait for them. One process at a time does it: the one holding
the MySQL lock WARM_LOCK_NAME (GET_LOCK on a connection kept for the process's life; MySQL frees it
if the process dies, and another process takes over within one interval). Caches are per process:
the other processes still build theirs on their first request after a change.
"""
import asyncio
import logging
import threading
from datetime import timedelta

from sqlalchemy import text
from sqlmodel import Session

from app.core.config import settings
from app.db.session import engine
from app.services import kwik_sync, sheet_sync

logger = logging.getLogger(__name__)


def _sync_all() -> None:
    changed = False
    for source in sheet_sync.syncable_sources():
        try:
            with Session(engine) as session:
                run = sheet_sync.run_sync(session, source, trigger="schedule")
            logger.info(
                "Sheet sync '%s': %s (+%d new, %d updated, %d removed)",
                source, run.status, run.inserted, run.updated, run.removed,
            )
            changed = changed or bool(run.inserted or run.updated or run.removed)
        except sheet_sync.SyncAlreadyRunning:
            logger.info("Sheet sync '%s' skipped: another sync is running", source)
        except Exception:  # noqa: BLE001
            logger.exception("Sheet sync '%s' crashed", source)

    # Keep the dashboard numbers instant: rebuild them now instead of on the next visit
    from app.api.v1.endpoints.analytics import warm_overview

    if changed:
        warm_overview()
        # New sheet leads assigned to vendors: their WhatsApp alerts now, not at the next scan
        from app.services import vendor_alerts

        if settings.VENDOR_ALERT_SCAN_SECONDS > 0:
            vendor_alerts.run_scan()


async def sync_loop() -> None:
    minutes = settings.GOOGLE_SHEETS_SYNC_MINUTES
    if minutes <= 0 or not sheet_sync.syncable_sources():
        return
    await asyncio.sleep(5)  # let the server finish starting
    while True:
        await asyncio.to_thread(_sync_all)  # blocking work stays off the event loop
        await asyncio.sleep(minutes * 60)


def _sync_kwik() -> None:
    try:
        with Session(engine) as session:
            run = kwik_sync.run_sync(session, trigger="schedule", skip_if_synced_within=timedelta(
                seconds=settings.KWIK_SYNC_MINUTES * 60 * 0.9))
        if run is None:
            logger.info("Kwik sync skipped: another process synced recently")
            return
        logger.info("Kwik sync: %s (%d rows, +%d new, %d updated)", run.status, run.rows_read, run.inserted,
                    run.updated)
    except kwik_sync.SyncAlreadyRunning:
        logger.info("Kwik sync skipped: another Kwik sync is running (this or another process)")
    except Exception:  # noqa: BLE001
        logger.exception("Kwik sync crashed")


async def kwik_loop() -> None:
    minutes = settings.KWIK_SYNC_MINUTES
    if minutes <= 0 or not kwik_sync.enabled():
        return
    await asyncio.sleep(10)  # let the server finish starting
    while True:
        await asyncio.to_thread(_sync_kwik)
        await asyncio.sleep(minutes * 60)


# ── Cache warm-up ─────────────────────────────────────────────────────
WARM_LOCK_NAME = "crm_cache_warm"   # MySQL GET_LOCK name (server-wide)
MIN_WARM_SECONDS = 30


class _Warm:
    conn = None                     # the connection holding WARM_LOCK_NAME (MySQL)
    version = None                  # the data version of the last warm-up
    lock = threading.Lock()


def _warm_lock() -> bool:
    """True when this process is the one that warms: it holds WARM_LOCK_NAME (taken now if free) on
    a connection of its own. Other databases (the tests' SQLite): always True."""
    if engine.dialect.name != "mysql":
        return True
    if _Warm.conn is not None:
        try:
            mine = _Warm.conn.execute(text("SELECT IS_USED_LOCK(:n) = CONNECTION_ID()"),
                                      {"n": WARM_LOCK_NAME}).scalar()
            _Warm.conn.commit()
            if mine == 1:
                return True
        except Exception:  # noqa: BLE001  (connection lost: the lock went with it)
            logger.warning("Cache warm-up: lock connection lost", exc_info=True)
        _release_warm_lock()
    conn = engine.connect()
    try:
        got = conn.execute(text("SELECT GET_LOCK(:n, 0)"), {"n": WARM_LOCK_NAME}).scalar()
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.close()
        raise
    if got == 1:
        _Warm.conn = conn
        _Warm.version = None        # just took over: warm once
        logger.info("Cache warm-up: this process warms the caches")
        return True
    conn.close()
    return False


def _release_warm_lock() -> None:
    conn, _Warm.conn = _Warm.conn, None
    if conn is None:
        return
    try:
        conn.execute(text("SELECT RELEASE_LOCK(:n)"), {"n": WARM_LOCK_NAME})
        conn.commit()
    except Exception:  # noqa: BLE001
        pass
    finally:
        conn.close()


def _warm_caches(db: Session) -> None:
    """What the first request after a change would build: the vendor assignment map of every source
    (with the spin rows and the CRM details it reads) and the spin list's default first page."""
    from app.api.v1.endpoints import spin_leads
    from app.services import access, lead_crm

    for source in access.KOC_VENDOR_SOURCES:
        access.vendor_entries(db, source)
        lead_crm.records(db, source)
    spin_leads.merged_page(db, 0, 25, None, None, "desc", None, {})


def warm_tick() -> str:
    """One check: "locked" (another process warms), "unchanged" (same data as the last warm-up, or a
    database can't be read) or "warmed"."""
    from app.core import data_version, request_memo

    with _Warm.lock:
        if not _warm_lock():
            return "locked"
        with Session(engine) as db, request_memo.scope():
            data_version.reset()                  # read the versions now
            current = data_version.version(db, data_version.ALL_SOURCE_TABLES)
            if isinstance(current, data_version.Unknown) or current == _Warm.version:
                return "unchanged"
            _warm_caches(db)
            _Warm.version = current
            return "warmed"


def _warm() -> None:
    try:
        if warm_tick() == "warmed":
            logger.info("Cache warm-up: rebuilt after a data change")
    except Exception:  # noqa: BLE001
        logger.warning("Cache warm-up failed", exc_info=True)


async def warm_loop() -> None:
    seconds = settings.CACHE_WARM_SECONDS
    if seconds <= 0:
        return
    seconds = max(seconds, MIN_WARM_SECONDS)       # debounced: at most once per 30 s
    await asyncio.sleep(15)                         # let the startup warm-up run first
    try:
        while True:
            await asyncio.to_thread(_warm)
            await asyncio.sleep(seconds)
    finally:
        await asyncio.to_thread(_release_warm_lock)
