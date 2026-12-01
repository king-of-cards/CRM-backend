"""KwikEngage delivery reports: what happened to a WhatsApp alert after KwikEngage accepted it.

KwikEngage calls POST /api/v1/whatsapp-alerts/webhook/delivery?token=... (set in KwikEngage:
Webhook Integration -> Delivery Response Webhook) each time a message's status changes. Every call
is stored as it arrived (crm_whatsapp_webhook_events), then matched to our message by the id
KwikEngage gave when it accepted it (crm_whatsapp_messages.provider_message_id, their
"message_id_attr").

The exact JSON KwikEngage sends isn't documented here, so this reads it loosely: it looks anywhere
in the JSON for a status word (sent / delivered / read / failed and their usual synonyms) and a
message id under the usual key names. GET /whatsapp-alerts/webhook-events shows the raw calls, to
check what really arrives.
"""
import logging
from datetime import timedelta

from sqlalchemy import delete
from sqlmodel import Session, col, select

from app.models.whatsapp_alert import WhatsAppMessage, WhatsAppWebhookEvent
from app.services.whatsapp_alerts import utcnow

logger = logging.getLogger(__name__)

EVENT_RETENTION_DAYS = 30

# The status words a delivery report may use -> ours
STATUS_WORDS = {
    "sent": "sent", "submitted": "sent", "accepted": "sent", "enroute": "sent",
    "delivered": "delivered", "delivery": "delivered",
    "read": "read", "seen": "read", "viewed": "read", "opened": "read",
    "failed": "failed", "failure": "failed", "undelivered": "failed", "rejected": "failed",
    "error": "failed", "expired": "failed", "deleted": "failed",
}
STATUS_KEYS = ("status", "message_status", "messageStatus", "delivery_status", "deliveryStatus",
               "event", "event_type", "eventType", "type")
# Most specific first: "id" alone is only a last resort
ID_KEYS = ("message_id_attr", "messageIdAttr", "message_id", "messageId", "msg_id", "msgId",
           "wamid", "waId", "id")
ERROR_KEYS = ("error", "errors", "error_message", "errorMessage", "reason", "failure_reason",
              "description", "title", "message")
# Later statuses win; an earlier one arriving late doesn't move a message back
RANK = {"sent": 1, "delivered": 2, "read": 3}


def _walk(node):
    """Every dict inside the JSON, outermost first."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _status_of(d: dict) -> str | None:
    for key in STATUS_KEYS:
        value = d.get(key)
        if isinstance(value, str):
            word = value.strip().lower().replace("message_", "").replace("message.", "")
            if word in STATUS_WORDS:
                return STATUS_WORDS[word]
    return None


def _ids_in(node) -> list[str]:
    """Candidate message ids in this part of the JSON, most specific key first."""
    found: list[str] = []
    for key in ID_KEYS:
        for d in _walk(node):
            value = d.get(key)
            if isinstance(value, (str, int)) and str(value).strip() and str(value) not in found:
                found.append(str(value).strip()[:200])
    return found


def _error_in(node) -> str | None:
    for d in _walk(node):
        for key in ERROR_KEYS:
            value = d.get(key)
            if value in (None, "", [], {}):
                continue
            if key == "message" and isinstance(value, str) and value.lower() in STATUS_WORDS:
                continue
            text = value if isinstance(value, str) else str(value)
            return text[:1000]
    return None


def parse(payload) -> list[dict]:
    """The status reports in one webhook call: [{status, ids, error}]. One call can carry several."""
    reports = []
    for d in _walk(payload):
        status = _status_of(d)
        if status is None:
            continue
        ids = _ids_in(d) or _ids_in(payload)
        reports.append({"status": status, "ids": ids,
                        "error": _error_in(d) if status == "failed" else None})
    return reports


def _find_message(db: Session, ids: list[str]) -> WhatsAppMessage | None:
    for candidate in ids:
        message = db.exec(select(WhatsAppMessage).where(WhatsAppMessage.provider_message_id == candidate)).first()
        if message is not None:
            return message
    return None


def _apply(message: WhatsAppMessage, status: str, error: str | None, now) -> bool:
    """Update the message for one report. False when the report is older news (ignored)."""
    current = message.delivery_status
    if status == "failed":
        if current in ("delivered", "read"):
            return False
        message.delivery_error = error or "Not delivered (no reason given)"
    elif current == "failed" or RANK.get(current, 0) >= RANK[status]:
        return False
    message.delivery_status = status
    if status == "delivered":
        message.delivered_at = message.delivered_at or now
    if status == "read":
        message.read_at = now
        message.delivered_at = message.delivered_at or now   # read implies delivered
    message.delivery_updated_at = now
    return True


def handle(db: Session, payload) -> dict:
    """Store one webhook call and apply its reports. Returns counts (for the response and tests)."""
    now = utcnow()
    reports = parse(payload)
    matched = 0
    first_id = reports[0]["ids"][0] if reports and reports[0]["ids"] else None
    event = WhatsAppWebhookEvent(received_at=now, payload=payload,
                                 provider_message_id=first_id,
                                 status=reports[0]["status"] if reports else None)
    for report in reports:
        message = _find_message(db, report["ids"])
        if message is None:
            continue
        matched += 1
        event.message_id = event.message_id or message.id
        event.provider_message_id = message.provider_message_id
        if _apply(message, report["status"], report["error"], now):
            db.add(message)
    db.add(event)
    db.commit()
    if reports and not matched:
        logger.info("WhatsApp delivery report for an unknown message: %s", [r["ids"] for r in reports])
    return {"reports": len(reports), "matched": matched}


def cleanup_old(db: Session) -> int:
    cutoff = utcnow() - timedelta(days=EVENT_RETENTION_DAYS)
    result = db.exec(delete(WhatsAppWebhookEvent).where(col(WhatsAppWebhookEvent.received_at) < cutoff))
    db.commit()
    return result.rowcount
