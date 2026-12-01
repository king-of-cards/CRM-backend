"""Sends queued WhatsApp alerts in the background every WHATSAPP_WORKER_SECONDS.

Started from main.py's lifespan, like the Google Sheet sync (app/services/sync_scheduler.py).
WHATSAPP_WORKER_SECONDS=0 turns it off. Unlike the sheet sync, it is safe to run in several server
processes at once: each message is claimed by exactly one of them (whatsapp_alerts._claim).
"""
import asyncio
import logging
import time

from sqlmodel import Session

from app.core.config import settings
from app.db.session import engine
from app.services import whatsapp_alerts, whatsapp_delivery

logger = logging.getLogger(__name__)

CLEANUP_EVERY_SECONDS = 6 * 60 * 60
_last_cleanup = 0.0


def _run_once() -> None:
    global _last_cleanup
    with Session(engine) as session:
        counts = whatsapp_alerts.process_due(session)
        if any(counts.values()):
            logger.info("WhatsApp alerts: %s", counts)
        if time.monotonic() - _last_cleanup > CLEANUP_EVERY_SECONDS:
            _last_cleanup = time.monotonic()
            removed = whatsapp_alerts.cleanup_old(session) + whatsapp_delivery.cleanup_old(session)
            if removed:
                logger.info("WhatsApp alerts: deleted %d old messages", removed)


async def worker_loop() -> None:
    seconds = settings.WHATSAPP_WORKER_SECONDS
    if seconds <= 0:
        return
    await asyncio.sleep(5)  # let the server finish starting
    while True:
        try:
            await asyncio.to_thread(_run_once)   # database and HTTP calls stay off the event loop
        except Exception:  # noqa: BLE001  (e.g. the database is briefly unreachable: try again next round)
            logger.exception("WhatsApp alert worker pass crashed")
        await asyncio.sleep(seconds)
