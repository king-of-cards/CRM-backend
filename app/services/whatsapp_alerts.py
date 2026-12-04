"""WhatsApp alerts when vendors add leads (Vendor -> KOC), and the outbox every WhatsApp alert goes
through (also the alerts to vendors: app/services/vendor_alerts.py).

How it works:
  1. A vendor adds leads (app/api/v1/endpoints/vendor_to_koc.py). After the leads are saved, the
     endpoint calls queue_vendor_leads(): it only ADDS ROWS to crm_whatsapp_messages (one per active
     recipient) and returns at once. KwikEngage is never called inside the vendor's request, so a slow
     or broken KwikEngage can't slow down or fail adding leads.
       - one lead (manual add, or an upload that saved one)  -> the per-lead template
             New lead received from {{1}}.            {{1}} vendor
             Date: {{2}}                              {{2}} date added (IST, e.g. 26 Nov 2026)
             Lead Name: {{3}}                         {{3}} lead name
             Phone: {{4}}                             {{4}} lead phone
       - several leads in one upload                         -> the bulk template, one message
             New bulk leads added to the CRM.
             Date: {{1}}                              {{1}} date added (IST)
             Vendor: {{2}}                            {{2}} vendor
             Leads Uploaded: {{3}}                    {{3}} number of leads saved
  2. The worker (app/services/whatsapp_worker.py) calls process_due() every few seconds. It claims
     each pending row (so two server processes never send the same message), sends it through
     app/services/kwikengage.py and records the result.
  3. Network trouble, timeouts, 429 and 5xx are retried after RETRY_DELAYS; after the last one, or
     on any other error (bad template id, bad number, bad API key), the row is "failed". Admins see
     failures in GET /whatsapp-alerts/messages and can retry them.

WHATSAPP_ALERTS_ENABLED=false (the default) queues nothing.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, update
from sqlmodel import Session, col, select

from app.core.config import settings
from app.models.vendor import Vendor
from app.models.whatsapp_alert import MessageKind, MessageStatus, WhatsAppMessage, WhatsAppRecipient
from app.services import kwikengage
from app.services.periods import IST

logger = logging.getLogger(__name__)

SOURCE_VENDOR_TO_KOC = "vendor_to_koc"
# Waits before the 2nd, 3rd, 4th and 5th attempt; after the 5th the message is "failed"
RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2), timedelta(minutes=10), timedelta(minutes=30))
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
# A row left "sending" this long (the server stopped mid-send) goes back to "pending"
STUCK_AFTER = timedelta(minutes=5)
BATCH_SIZE = 50
RETENTION_DAYS = 90


def utcnow() -> datetime:
    """Timezone-aware UTC, like the rest of the app (SQLModel stores datetimes as UTC)."""
    return datetime.now(timezone.utc)


def active_recipients(db: Session) -> list[WhatsAppRecipient]:
    return list(db.exec(select(WhatsAppRecipient).where(WhatsAppRecipient.is_active == True)  # noqa: E712
                        .order_by(WhatsAppRecipient.id)).all())


def new_message(recipient, now: datetime, **values) -> WhatsAppMessage:
    """A pending outbox row for one number: an admin recipient or a vendor number (both have id, name
    and phone_e164; recipient_type in values says which, default admin)."""
    return WhatsAppMessage(recipient_id=recipient.id, recipient_name=recipient.name,
                           to_phone=recipient.phone_e164, language=settings.KWIKENGAGE_TEMPLATE_LANGUAGE,
                           status=MessageStatus.PENDING, attempts=0, next_attempt_at=now,
                           created_at=now, updated_at=now, **values)


_new_message = new_message


def today_label(now: datetime | None = None) -> str:
    """The India date the leads were added, as WhatsApp shows it: "26 Nov 2026"."""
    day = (now or utcnow()).astimezone(IST)
    return f"{day.day} {day:%b %Y}"


# The order of each list is the order of {{1}}, {{2}}, ... in the approved template
def lead_parameters(vendor_name: str, lead, now: datetime | None = None) -> list[str]:
    return [kwikengage.clean_parameter(v) for v in (vendor_name, today_label(now), lead.name, lead.phone)]


def bulk_parameters(vendor_name: str, count: int, now: datetime | None = None) -> list[str]:
    return [kwikengage.clean_parameter(v) for v in (today_label(now), vendor_name, count)]


# ── 1. Queue ───────────────────────────────────────────────────────────
def queue_vendor_leads(db: Session, *, vendor: Vendor, leads: list, actor_user_id: int, actor_name: str) -> int:
    """Queue the alert for leads a vendor just added (saved VendorToKocLead rows). Returns the number
    of messages queued (0 when alerts are off, nobody is on the list, or the template isn't set)."""
    if not settings.WHATSAPP_ALERTS_ENABLED or not leads:
        return 0
    recipients = active_recipients(db)
    if not recipients:
        return 0

    common = {"source": SOURCE_VENDOR_TO_KOC, "vendor_id": vendor.id, "actor_user_id": actor_user_id}
    if len(leads) == 1:
        lead = leads[0]
        template_id = settings.KWIKENGAGE_LEAD_TEMPLATE_ID
        values = {"kind": MessageKind.VENDOR_LEAD, "lead_id": lead.id, "lead_count": 1,
                  "parameters": lead_parameters(vendor.name, lead)}
    else:
        template_id = settings.KWIKENGAGE_BULK_TEMPLATE_ID
        values = {"kind": MessageKind.VENDOR_BULK, "lead_id": None, "lead_count": len(leads),
                  "parameters": bulk_parameters(vendor.name, len(leads))}
    if not template_id:
        logger.warning("WhatsApp alert not queued: the %s template id is not set",
                       "per-lead" if len(leads) == 1 else "bulk")
        return 0

    now = utcnow()
    db.add_all(_new_message(r, now, template_id=template_id, **common, **values) for r in recipients)
    db.commit()
    return len(recipients)


# ── 2. Send ────────────────────────────────────────────────────────────
def _claim(db: Session, message_id: int, now: datetime) -> bool:
    """Atomically move one row from pending to sending. Only one process can win this UPDATE, so a
    message is never sent twice even with several server processes running the worker."""
    result = db.exec(update(WhatsAppMessage)
                     .where(WhatsAppMessage.id == message_id, WhatsAppMessage.status == MessageStatus.PENDING)
                     .values(status=MessageStatus.SENDING, attempts=WhatsAppMessage.attempts + 1, updated_at=now))
    db.commit()
    return result.rowcount == 1


def _release_stuck(db: Session, now: datetime) -> None:
    db.exec(update(WhatsAppMessage)
            .where(WhatsAppMessage.status == MessageStatus.SENDING, WhatsAppMessage.updated_at < now - STUCK_AFTER)
            .values(status=MessageStatus.PENDING, next_attempt_at=now, updated_at=now))
    db.commit()


def send_message(db: Session, message: WhatsAppMessage, client=None, allow_retry: bool = True) -> WhatsAppMessage:
    """Send a row the caller has claimed (status "sending"), record the result and commit.
    allow_retry=False: a retryable error fails the row at once (test sends)."""
    try:
        result = kwikengage.send_template(message.to_phone, message.template_id, message.language,
                                          message.parameters, client=client)
    except kwikengage.KwikEngageError as exc:
        now = utcnow()
        message.last_error = str(exc)
        message.provider_status_code = exc.status_code
        message.provider_response = exc.response_text
        if allow_retry and exc.retryable and message.attempts < MAX_ATTEMPTS:
            message.status = MessageStatus.PENDING
            message.next_attempt_at = now + RETRY_DELAYS[message.attempts - 1]
        else:
            message.status = MessageStatus.FAILED
            logger.warning("WhatsApp message %s failed after %d attempt(s): %s",
                           message.id, message.attempts, exc)
    except Exception as exc:  # noqa: BLE001  (a bug must not leave the row stuck in "sending")
        logger.exception("WhatsApp message %s crashed", message.id)
        now = utcnow()
        message.status = MessageStatus.FAILED
        message.last_error = f"Unexpected error: {exc.__class__.__name__}: {exc}"
    else:
        now = utcnow()
        message.status = MessageStatus.SENT
        message.sent_at = now
        message.last_error = None
        message.provider_status_code = result.status_code
        message.provider_response = result.response_text
        message.provider_message_id = result.message_id
    message.updated_at = now
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


def process_due(db: Session, client=None, limit: int = BATCH_SIZE) -> dict:
    """One worker pass: send every pending message whose time has come. Returns counts."""
    now = utcnow()
    _release_stuck(db, now)
    ids = db.exec(select(WhatsAppMessage.id)
                  .where(WhatsAppMessage.status == MessageStatus.PENDING, WhatsAppMessage.next_attempt_at <= now)
                  .order_by(WhatsAppMessage.id).limit(limit)).all()
    counts = {MessageStatus.SENT: 0, MessageStatus.PENDING: 0, MessageStatus.FAILED: 0}
    for message_id in ids:
        if not _claim(db, message_id, now):
            continue                       # another process took it
        message = db.get(WhatsAppMessage, message_id)
        db.refresh(message)
        message = send_message(db, message, client=client)
        counts[message.status] = counts.get(message.status, 0) + 1
    return counts


def cleanup_old(db: Session) -> int:
    """Delete sent and failed messages older than RETENTION_DAYS."""
    cutoff = utcnow() - timedelta(days=RETENTION_DAYS)
    result = db.exec(delete(WhatsAppMessage).where(
        WhatsAppMessage.created_at < cutoff,
        col(WhatsAppMessage.status).in_([MessageStatus.SENT, MessageStatus.FAILED])))
    db.commit()
    return result.rowcount


# ── 3. Admin actions ───────────────────────────────────────────────────
def retry(db: Session, message: WhatsAppMessage) -> WhatsAppMessage:
    """A failed message goes back to the queue with a fresh set of attempts."""
    now = utcnow()
    message.status = MessageStatus.PENDING
    message.attempts = 0
    message.provider_message_id = None
    message.delivery_status = message.delivery_error = None
    message.delivered_at = message.read_at = message.delivery_updated_at = None
    message.next_attempt_at = now
    message.updated_at = now
    db.add(message)
    db.commit()
    db.refresh(message)
    return message


def sample_parameters(template: str) -> list[str]:
    if template == "lead":
        return ["Test vendor", today_label(), "Test lead", "9999999999"]
    return [today_label(), "Test vendor", "5"]


def send_test(db: Session, recipient: WhatsAppRecipient, template: str, actor_user_id: int, client=None) -> WhatsAppMessage:
    """Send a sample message now (not through the worker), so the setup can be checked on the spot.
    Works even with WHATSAPP_ALERTS_ENABLED=false. Raises ValueError if the template id is missing."""
    template_id = settings.KWIKENGAGE_LEAD_TEMPLATE_ID if template == "lead" else settings.KWIKENGAGE_BULK_TEMPLATE_ID
    if not template_id:
        raise ValueError(f"KWIKENGAGE_{'LEAD' if template == 'lead' else 'BULK'}_TEMPLATE_ID is not set")
    return send_now(db, recipient, template_id, sample_parameters(template), actor_user_id, client=client)


def send_now(db: Session, recipient, template_id: str, params: list[str], actor_user_id: int, client=None,
             **values) -> WhatsAppMessage:
    """A test message (kind test), sent right here and logged in the outbox; not retried."""
    now = utcnow()
    message = new_message(recipient, now, kind=MessageKind.TEST, template_id=template_id,
                          parameters=list(params), actor_user_id=actor_user_id, **values)
    message.status = MessageStatus.SENDING          # sent right here, so the worker must not pick it up
    message.attempts = 1
    message.next_attempt_at = now + timedelta(days=3650)
    db.add(message)
    db.commit()
    db.refresh(message)
    return send_message(db, message, client=client, allow_retry=False)   # a test is not retried


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()


def serialize(message: WhatsAppMessage) -> dict:
    return {
        "id": message.id, "kind": message.kind, "status": message.status,
        "recipient_type": message.recipient_type or "admin", "lead_key": message.lead_key,
        "recipient_id": message.recipient_id, "recipient_name": message.recipient_name, "to_phone": message.to_phone,
        "template_id": message.template_id, "language": message.language, "parameters": message.parameters,
        "source": message.source, "lead_id": message.lead_id, "lead_count": message.lead_count,
        "vendor_id": message.vendor_id, "actor_user_id": message.actor_user_id,
        "attempts": message.attempts, "next_attempt_at": iso(message.next_attempt_at)
        if message.status == MessageStatus.PENDING else None,
        "last_error": message.last_error, "provider_status_code": message.provider_status_code,
        "provider_response": message.provider_response, "provider_message_id": message.provider_message_id,
        "created_at": iso(message.created_at), "sent_at": iso(message.sent_at),
        "delivery_status": message.delivery_status, "delivery_error": message.delivery_error,
        "delivered_at": iso(message.delivered_at), "read_at": iso(message.read_at),
        "display_status": display_status(message),
    }


def display_status(message: WhatsAppMessage) -> str:
    """One status for the log: pending, accepted, sent, delivered, read or failed."""
    if message.status == MessageStatus.FAILED or message.delivery_status == "failed":
        return "failed"
    if message.status in (MessageStatus.PENDING, MessageStatus.SENDING):
        return "pending"
    return message.delivery_status or "accepted"


def can_retry(message: WhatsAppMessage) -> bool:
    return display_status(message) == "failed"
