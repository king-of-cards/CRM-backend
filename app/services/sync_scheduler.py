"""Runs the Google Sheet syncs in the background every GOOGLE_SHEETS_SYNC_MINUTES, and the Kwik
Engage contacts sync (app/services/kwik_sync.py) every KWIK_SYNC_MINUTES.

Started from main.py's lifespan. Set GOOGLE_SHEETS_SYNC_MINUTES=0 / KWIK_SYNC_MINUTES=0 to turn them
off (the "Sync now" button still works). Sheet syncs: with several server processes in production, run
them in only one. The Kwik sync is safe in every process: a database lock (MySQL GET_LOCK) lets one sync
at a time, and a run is skipped when another process synced less than 90% of the interval ago.
"""
import asyncio
import logging
from datetime import timedelta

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
