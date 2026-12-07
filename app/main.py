import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from sqlmodel import Session, SQLModel

import app.models  # noqa: F401  (registers table models on SQLModel.metadata)
from app.api.v1.endpoints.analytics import warm_overview
from app.api.v1.endpoints.spin_leads import warm_first_pages
from app.api.v1.router import api_router
from app.core import schema_check
from app.core.config import settings
from app.core.request_memo import RequestMemoMiddleware
from app.db.session import engine, read_engine
from app.services.crm_leads.service import backfill_phone_e164
from app.services import whatsapp_contacts
from app.services.lead_crm import seed_vendors
from app.services.sync_scheduler import kwik_loop, sync_loop, warm_loop
from app.services.vendor_alerts import scan_loop as vendor_alert_loop
from app.services.whatsapp_worker import worker_loop

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Creates missing tables on the PRIMARY (MySQL) database only.
    # The read-only PostgreSQL database is never modified.
    SQLModel.metadata.create_all(engine)
    # create_all never changes an existing table: log any still in an older shape (migration not run)
    schema_check.log_problems(engine)

    # First run: create the vendors OHP, Phodeo and RJ with their areas
    with Session(engine) as session:
        seed_vendors(session)

    # WhatsApp: one template row per alert type, from .env the first time (then the table counts); and a
    # loud warning while the old number lists were not moved into crm_whatsapp_contacts (nobody gets alerts)
    try:
        with Session(engine) as session:
            added = whatsapp_contacts.seed_templates(session)
            if added:
                logger.info("WhatsApp templates seeded from .env: %s", ", ".join(added))
            if whatsapp_contacts.legacy_not_moved(session):
                logger.error("WhatsApp contacts are empty but the old number lists are not: run "
                             "migrations/2026-12-08_whatsapp_contacts_templates.sql (until then no alert has a "
                             "recipient)")
    except Exception:  # noqa: BLE001
        logger.exception("WhatsApp templates could not be seeded")

    # Sheet rows synced before phone_e164 existed: fill it so duplicate checks see them
    try:
        with Session(engine) as session:
            filled = backfill_phone_e164(session)
        if filled:
            logger.info("Filled phone_e164 on %d sheet rows", filled)
    except Exception:  # noqa: BLE001  (e.g. the migration hasn't been run yet)
        logger.warning("phone_e164 backfill skipped", exc_info=True)

    # Prepare the slow answers in the background, so the first visitor gets them instantly
    warm_overview()
    warm_first_pages()

    # Google Sheet → database sync every GOOGLE_SHEETS_SYNC_MINUTES (0 = off)
    sync_task = asyncio.create_task(sync_loop())
    # Kwik Engage contacts → crm_kwik_contacts every KWIK_SYNC_MINUTES (0 = off)
    kwik_task = asyncio.create_task(kwik_loop())
    # Queued WhatsApp alerts → KwikEngage every WHATSAPP_WORKER_SECONDS (0 = off)
    whatsapp_task = asyncio.create_task(worker_loop())
    # Leads newly assigned to vendors → WhatsApp alerts, every VENDOR_ALERT_SCAN_SECONDS (0 = off)
    vendor_alert_task = asyncio.create_task(vendor_alert_loop())
    # Vendor assignment map + first spin page rebuilt after data changes, every CACHE_WARM_SECONDS (0 = off)
    warm_task = asyncio.create_task(warm_loop())
    yield
    for task in (sync_task, kwik_task, whatsapp_task, vendor_alert_task, warm_task):
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    engine.dispose()
    if read_engine is not None:
        read_engine.dispose()


app = FastAPI(title=settings.APP_NAME, lifespan=lifespan)
# Compress JSON responses (lead lists shrink to roughly a fifth)
app.add_middleware(GZipMiddleware, minimum_size=1000)
# Each GET request loads shared tables once (app/core/request_memo.py)
app.add_middleware(RequestMemoMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],   # lets the frontend read export file names
)
app.include_router(api_router, prefix="/api/v1")


@app.get("/")
def root():
    return {"message": "Hello World"}