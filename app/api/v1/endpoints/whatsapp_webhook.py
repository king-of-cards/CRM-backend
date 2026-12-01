"""KwikEngage delivery reports (app/services/whatsapp_delivery.py).

  POST /api/v1/whatsapp-alerts/webhook/delivery?token=...   called by KwikEngage, no login:
       the token (KWIKENGAGE_WEBHOOK_TOKEN) proves it's them. 403 on a wrong token.
  GET  /api/v1/whatsapp-alerts/webhook-events                admins and view-only: the latest
       calls exactly as received, to check what KwikEngage sends.
"""
import json
import secrets

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from sqlmodel import select

from app.api.deps import DbSession, ReadAdmin
from app.core.config import settings
from app.models.whatsapp_alert import WhatsAppWebhookEvent
from app.services import whatsapp_delivery

router = APIRouter(prefix="/whatsapp-alerts", tags=["whatsapp alerts"])


async def _payload(request: Request):
    """The body as JSON, or form fields, or plain text: whatever KwikEngage sends."""
    raw = await request.body()
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        pass
    if "form" in request.headers.get("content-type", ""):
        return dict(await request.form())
    return {"raw": raw.decode("utf-8", "replace")[:5000]}


@router.post("/webhook/delivery")
async def delivery_webhook(request: Request, db: DbSession, token: str = Query("")):
    expected = settings.KWIKENGAGE_WEBHOOK_TOKEN
    if not expected or not secrets.compare_digest(token, expected):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid webhook token")
    payload = await _payload(request)
    result = await run_in_threadpool(whatsapp_delivery.handle, db, payload)
    return {"ok": True, **result}


@router.get("/webhook-events")
def list_webhook_events(db: DbSession, _: ReadAdmin, limit: int = Query(20, ge=1, le=100)):
    rows = db.exec(select(WhatsAppWebhookEvent).order_by(WhatsAppWebhookEvent.id.desc()).limit(limit)).all()
    return [{"id": e.id, "received_at": e.received_at.isoformat() if e.received_at else None,
             "status": e.status, "provider_message_id": e.provider_message_id,
             "message_id": e.message_id, "payload": e.payload} for e in rows]
