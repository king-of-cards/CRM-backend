"""WhatsApp alerts (KwikEngage): the recipient list, the message log, retry and a test send.

Admins manage everything; view-only logins read (and get the central 403 on writes); vendor and
Dhruva logins get 403. How alerts are queued and sent: app/services/whatsapp_alerts.py.

Paths (prefix /api/v1/whatsapp-alerts): status, recipients (GET, POST), recipients/{id} (PATCH,
DELETE), messages (GET), messages/{id}/retry (POST), test (POST).
"""
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.api.deps import AdminUser, DbSession, PageSize, ReadAdmin
from app.core.config import settings
from app.models.whatsapp_alert import (
    MessageStatus, RecipientCreate, RecipientUpdate, SendTestBody, WhatsAppMessage, WhatsAppRecipient,
)
from app.services import phones, whatsapp_alerts

router = APIRouter(prefix="/whatsapp-alerts", tags=["whatsapp alerts"])

DUPLICATE_PHONE = "This number is already on the list"


def _phone_or_422(raw: str) -> str:
    phone = phones.normalize(raw)
    if phone.e164 is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            [{"field": "phone", "message": phone.error or "Not a valid phone number"}])
    return phone.e164


def _recipient_out(r: WhatsAppRecipient) -> dict:
    return {"id": r.id, "name": r.name, "phone": r.phone_e164, "is_active": r.is_active}


def _recipient_or_404(db, recipient_id: int) -> WhatsAppRecipient:
    recipient = db.get(WhatsAppRecipient, recipient_id)
    if recipient is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recipient not found")
    return recipient


def _save_recipient(db, recipient: WhatsAppRecipient) -> dict:
    db.add(recipient)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, DUPLICATE_PHONE) from None
    db.refresh(recipient)
    return _recipient_out(recipient)


# ── Status ─────────────────────────────────────────────────────────────
@router.get("/status")
def get_status(db: DbSession, _: ReadAdmin):
    """Is everything set up? (The API key itself is never returned.)"""
    pending = db.exec(select(func.count()).select_from(WhatsAppMessage)
                      .where(WhatsAppMessage.status == MessageStatus.PENDING)).one()
    failed = db.exec(select(func.count()).select_from(WhatsAppMessage)
                     .where(WhatsAppMessage.status == MessageStatus.FAILED)).one()
    return {
        "enabled": settings.WHATSAPP_ALERTS_ENABLED,
        "api_key_set": bool(settings.KWIKENGAGE_API_KEY),
        "lead_template_id": settings.KWIKENGAGE_LEAD_TEMPLATE_ID or None,
        "bulk_template_id": settings.KWIKENGAGE_BULK_TEMPLATE_ID or None,
        "language": settings.KWIKENGAGE_TEMPLATE_LANGUAGE,
        "phone_format": settings.KWIKENGAGE_PHONE_FORMAT,
        "worker_seconds": settings.WHATSAPP_WORKER_SECONDS,
        "active_recipients": len(whatsapp_alerts.active_recipients(db)),
        "pending_messages": pending,
        "failed_messages": failed,
    }


# ── Recipients ─────────────────────────────────────────────────────────
@router.get("/recipients")
def list_recipients(db: DbSession, _: ReadAdmin):
    rows = db.exec(select(WhatsAppRecipient).order_by(WhatsAppRecipient.name, WhatsAppRecipient.id)).all()
    return [_recipient_out(r) for r in rows]


@router.post("/recipients", status_code=status.HTTP_201_CREATED)
def add_recipient(body: RecipientCreate, db: DbSession, _: AdminUser):
    """409 if the number is already on the list (in any format)."""
    now = whatsapp_alerts.utcnow()
    return _save_recipient(db, WhatsAppRecipient(name=body.name, phone_e164=_phone_or_422(body.phone),
                                                 is_active=body.is_active, created_at=now, updated_at=now))


@router.patch("/recipients/{recipient_id}")
def update_recipient(recipient_id: int, body: RecipientUpdate, db: DbSession, _: AdminUser):
    """Only the fields sent change. is_active=false keeps the number but stops its alerts."""
    recipient = _recipient_or_404(db, recipient_id)
    sent = body.model_fields_set
    if "name" in sent and body.name is not None:
        recipient.name = body.name
    if "phone" in sent and body.phone is not None:
        recipient.phone_e164 = _phone_or_422(body.phone)
    if "is_active" in sent and body.is_active is not None:
        recipient.is_active = body.is_active
    recipient.updated_at = whatsapp_alerts.utcnow()
    return _save_recipient(db, recipient)


@router.delete("/recipients/{recipient_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_recipient(recipient_id: int, db: DbSession, _: AdminUser):
    """Messages already queued for this number are still sent; the log keeps its name and number."""
    db.delete(_recipient_or_404(db, recipient_id))
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── Message log ────────────────────────────────────────────────────────
@router.get("/messages")
def list_messages(
    db: DbSession,
    _: ReadAdmin,
    status_: Literal["pending", "sending", "sent", "failed"] | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: PageSize = 10,
):
    """Newest first."""
    query = select(WhatsAppMessage)
    if status_:
        query = query.where(WhatsAppMessage.status == status_)
    total = db.exec(select(func.count()).select_from(query.subquery())).one()
    rows = db.exec(query.order_by(WhatsAppMessage.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [whatsapp_alerts.serialize(m) for m in rows], "total": total, "page": page,
            "page_size": page_size, "pages": (total + page_size - 1) // page_size}


@router.post("/messages/{message_id}/retry")
def retry_message(message_id: int, db: DbSession, _: AdminUser):
    """Failed messages only (409 otherwise): back to the queue; the worker sends it within seconds."""
    message = db.get(WhatsAppMessage, message_id)
    if message is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found")
    if not whatsapp_alerts.can_retry(message):
        raise HTTPException(status.HTTP_409_CONFLICT, "Only failed messages can be retried")
    return whatsapp_alerts.serialize(whatsapp_alerts.retry(db, message))


# ── Test ───────────────────────────────────────────────────────────────
@router.post("/test")
def send_test(body: SendTestBody, db: DbSession, user: AdminUser):
    """Sends a sample message to one recipient right now and returns the result, including
    KwikEngage's answer. Works while WHATSAPP_ALERTS_ENABLED is still false, to check the API key,
    template ids and phone format first. 400 if the API key or template id is not set."""
    recipient = _recipient_or_404(db, body.recipient_id)
    if not settings.KWIKENGAGE_API_KEY:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "KWIKENGAGE_API_KEY is not set")
    try:
        message = whatsapp_alerts.send_test(db, recipient, body.template, user.id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return whatsapp_alerts.serialize(message)
