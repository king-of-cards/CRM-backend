"""WhatsApp alerts (KwikEngage): the admin recipient list, the vendors' numbers and alert switches,
the change log, the message log, retry and test sends.

Admins manage everything; view-only logins read (and get the central 403 on writes); vendor and
Dhruva logins get 403. How alerts are queued and sent: app/services/whatsapp_alerts.py (the outbox),
app/services/shared_lead_alerts.py (upload summaries and store visits, to admins and the vendor) and
app/services/vendor_alerts.py (vendors, when KOC -> Vendors leads are assigned to them).
Every change to a number or a switch, and every test send, is logged (GET /log) with before / after.

Paths (prefix /api/v1/whatsapp-alerts): status, recipients (GET, POST), recipients/{id} (PATCH,
DELETE), messages (GET), messages/{id}/retry (POST), test (POST), vendors (GET),
vendors/{vendor_id}/numbers (GET, POST), vendors/{vendor_id}/alerts (PUT), vendor-numbers/{id}
(PATCH, DELETE), vendor-numbers/{id}/test (POST), log (GET), vendor-lead-alerts (GET),
store-visit-alerts (GET).

A table still in an older shape (its migration not run yet) gives a 503 naming the migration instead of
a 500 (app/core/schema_check.py); GET /status still answers, with schema_problems.
"""
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.api.deps import AdminUser, DbSession, PageSize, ReadAdmin
from app.core import schema_check
from app.core.config import settings
from app.models.vendor import Vendor
from app.models.whatsapp_alert import (
    MessageStatus, RecipientCreate, RecipientUpdate, SendTestBody, StoreVisitAlert, VendorAlertSetting,
    VendorAlertsSwitch,
    VendorLeadAlert, VendorNumberCreate, VendorNumberUpdate, VendorTestBody, VendorWhatsAppNumber,
    WhatsAppChangeLog, WhatsAppMessage, WhatsAppRecipient,
)
from app.services import phones, shared_lead_alerts, vendor_alerts, whatsapp_alerts

router = APIRouter(prefix="/whatsapp-alerts", tags=["whatsapp alerts"])

DUPLICATE_PHONE = "This number is already on the list"
DUPLICATE_VENDOR_PHONE = "This vendor already has this number"
ADMIN_NUMBER, VENDOR_NUMBER, VENDOR_ALERTS = "admin_number", "vendor_number", "vendor_alerts"
MSG, LEDGER = "crm_whatsapp_messages", "crm_vendor_lead_alerts"      # schema_check.require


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


def _save_number(db, number, kind: str, action: str | None, actor, before: dict | None) -> dict:
    """Save an admin recipient or a vendor number with its change log row, in one commit. action None:
    nothing changed (nothing logged). 409 when the number is already on that list."""
    db.add(number)
    try:
        db.flush()
        if action is not None:
            vendor_alerts.log_change(db, kind=kind, action=action, actor=actor, number_id=number.id,
                                     vendor_id=getattr(number, "vendor_id", None), before=before,
                                     after=vendor_alerts.number_out(number))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT,
                            DUPLICATE_PHONE if kind == ADMIN_NUMBER else DUPLICATE_VENDOR_PHONE) from None
    db.refresh(number)
    return vendor_alerts.number_out(number)


def _edit(number, body, user) -> tuple[str | None, dict]:
    """Apply a PATCH body (only the fields sent). Returns (log action or None, before values):
    paused / resumed when only the on/off switch changed, edited otherwise."""
    before = vendor_alerts.number_out(number)
    sent = body.model_fields_set
    if "name" in sent and body.name is not None:
        number.name = body.name
    if "phone" in sent and body.phone is not None:
        number.phone_e164 = _phone_or_422(body.phone)
    if "is_active" in sent and body.is_active is not None:
        number.is_active = body.is_active
    after = vendor_alerts.number_out(number)
    if after == before:
        return None, before
    number.updated_at = whatsapp_alerts.utcnow()
    if hasattr(number, "updated_by"):
        number.updated_by = user.id
    changed = {k for k in after if after[k] != before[k]}
    if changed == {"is_active"}:
        return ("resumed" if number.is_active else "paused"), before
    return "edited", before


def _log_test(db, kind: str, number, user, template: str, message: WhatsAppMessage) -> None:
    vendor_alerts.log_change(db, kind=kind, action="test", actor=user, number_id=number.id,
                             vendor_id=getattr(number, "vendor_id", None), before=None,
                             after={**vendor_alerts.number_out(number), "template": template,
                                    "message_id": message.id, "status": whatsapp_alerts.display_status(message),
                                    "error": message.last_error})
    db.commit()


# ── Status ─────────────────────────────────────────────────────────────
@router.get("/status")
def get_status(db: DbSession, _: ReadAdmin):
    """Is everything set up? (The API key itself is never returned.) schema_problems: {table: the
    columns it lacks, with the migration to run}; while crm_whatsapp_messages has some, the message
    counts are null."""
    problems = {name: {"missing_columns": missing, "fix": schema_check.hint(name)}
                for name in (MSG, LEDGER)
                if (missing := schema_check.missing_columns(db.get_bind(), name))}
    pending = failed = None
    if MSG not in problems:
        pending = db.exec(select(func.count()).select_from(WhatsAppMessage)
                          .where(WhatsAppMessage.status == MessageStatus.PENDING)).one()
        failed = db.exec(select(func.count()).select_from(WhatsAppMessage)
                         .where(WhatsAppMessage.status == MessageStatus.FAILED)).one()
    return {
        "schema_problems": problems,
        "enabled": settings.WHATSAPP_ALERTS_ENABLED,
        "api_key_set": bool(settings.KWIKENGAGE_API_KEY),
        "upload_summary_template_id": settings.KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID or None,
        "visit_template_id": settings.KWIKENGAGE_VISIT_TEMPLATE_ID or None,
        "language": settings.KWIKENGAGE_TEMPLATE_LANGUAGE,
        "phone_format": settings.KWIKENGAGE_PHONE_FORMAT,
        "worker_seconds": settings.WHATSAPP_WORKER_SECONDS,
        "active_recipients": len(whatsapp_alerts.active_recipients(db)),
        "pending_messages": pending,
        "failed_messages": failed,
        # Alerts to vendors (app/services/vendor_alerts.py): off = nothing queued or scanned, and the two
        # templates below are not needed
        "vendor_assignment_alerts_enabled": vendor_alerts.assignment_alerts_on(),
        "vendor_templates_required": vendor_alerts.assignment_alerts_on(),
        "vendor_lead_template_id": settings.KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID or None,
        "vendor_bulk_template_id": settings.KWIKENGAGE_VENDOR_BULK_TEMPLATE_ID or None,
        "vendor_scan_seconds": settings.VENDOR_ALERT_SCAN_SECONDS,
        "vendor_new_lead_days": vendor_alerts.NEW_LEAD_DAYS,
        "active_vendor_numbers": db.exec(select(func.count()).select_from(VendorWhatsAppNumber)
                                         .where(VendorWhatsAppNumber.is_active == True)).one(),  # noqa: E712
        "vendors_alerts_off": db.exec(select(func.count()).select_from(VendorAlertSetting)
                                      .where(VendorAlertSetting.alerts_enabled == False)).one(),  # noqa: E712
        "vendor_alerts_started": vendor_alerts.baselines(db),
        # Store visits of shared leads (app/services/shared_lead_alerts.py)
        "store_visit_alerts_started": whatsapp_alerts.iso(shared_lead_alerts.go_live(db)),
        "store_visit_days": shared_lead_alerts.VISIT_DAYS,
    }


# ── Recipients ─────────────────────────────────────────────────────────
@router.get("/recipients")
def list_recipients(db: DbSession, _: ReadAdmin):
    rows = db.exec(select(WhatsAppRecipient).order_by(WhatsAppRecipient.name, WhatsAppRecipient.id)).all()
    return [_recipient_out(r) for r in rows]


@router.post("/recipients", status_code=status.HTTP_201_CREATED)
def add_recipient(body: RecipientCreate, db: DbSession, user: AdminUser):
    """409 if the number is already on the list (in any format). Logged (action added)."""
    now = whatsapp_alerts.utcnow()
    return _save_number(db, WhatsAppRecipient(name=body.name, phone_e164=_phone_or_422(body.phone),
                                              is_active=body.is_active, created_at=now, updated_at=now),
                        ADMIN_NUMBER, "added", user, None)


@router.patch("/recipients/{recipient_id}")
def update_recipient(recipient_id: int, body: RecipientUpdate, db: DbSession, user: AdminUser):
    """Only the fields sent change: name, phone, is_active (false = paused: kept, no alerts).
    Logged with before / after (paused / resumed / edited); nothing changed = nothing logged."""
    recipient = _recipient_or_404(db, recipient_id)
    action, before = _edit(recipient, body, user)
    return _save_number(db, recipient, ADMIN_NUMBER, action, user, before)


@router.delete("/recipients/{recipient_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_recipient(recipient_id: int, db: DbSession, user: AdminUser):
    """Messages already queued for this number are still sent; the log keeps its name and number."""
    recipient = _recipient_or_404(db, recipient_id)
    vendor_alerts.log_change(db, kind=ADMIN_NUMBER, action="removed", actor=user, number_id=recipient.id,
                             before=vendor_alerts.number_out(recipient))
    db.delete(recipient)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── Message log ────────────────────────────────────────────────────────
@router.get("/messages")
def list_messages(
    db: DbSession,
    _: ReadAdmin,
    status_: Literal["pending", "sending", "sent", "failed"] | None = Query(None, alias="status"),
    recipient_type: Literal["admin", "vendor"] | None = Query(None, description="admin: the admin list; vendor: vendors' numbers"),
    vendor_id: int | None = Query(None, description="Messages about / to this vendor"),
    kind: Literal["upload_summary", "store_visit", "vendor_assigned", "vendor_assigned_bulk", "test",
                  "vendor_lead", "vendor_bulk"] | None = None,
    page: int = Query(1, ge=1),
    page_size: PageSize = 10,
):
    """Newest first. Every row, old kinds (vendor_lead, vendor_bulk: before Dec 2026, recipient_type
    admin) and new."""
    schema_check.require(db, MSG)
    query = select(WhatsAppMessage)
    if status_:
        query = query.where(WhatsAppMessage.status == status_)
    if recipient_type:
        query = query.where(WhatsAppMessage.recipient_type == recipient_type)
    if vendor_id is not None:
        query = query.where(WhatsAppMessage.vendor_id == vendor_id)
    if kind:
        query = query.where(WhatsAppMessage.kind == kind)
    total = db.exec(select(func.count()).select_from(query.subquery())).one()
    rows = db.exec(query.order_by(WhatsAppMessage.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [whatsapp_alerts.serialize(m) for m in rows], "total": total, "page": page,
            "page_size": page_size, "pages": (total + page_size - 1) // page_size}


@router.post("/messages/{message_id}/retry")
def retry_message(message_id: int, db: DbSession, _: AdminUser):
    """Failed messages only (409 otherwise): back to the queue; the worker sends it within seconds."""
    schema_check.require(db, MSG)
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
    template ids and phone format first. template: upload_summary (default) or visit.
    400 if the API key or template id is not set."""
    recipient = _recipient_or_404(db, body.recipient_id)
    schema_check.require(db, MSG)
    if not settings.KWIKENGAGE_API_KEY:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "KWIKENGAGE_API_KEY is not set")
    try:
        message = whatsapp_alerts.send_test(db, recipient, body.template, user.id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    _log_test(db, ADMIN_NUMBER, recipient, user, body.template, message)
    return whatsapp_alerts.serialize(message)


# ── Vendors: numbers and alert switches ────────────────────────────────
def _vendor_or_404(db, vendor_id: int) -> Vendor:
    vendor = db.get(Vendor, vendor_id)
    if vendor is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vendor not found")
    return vendor


def _vendor_number_or_404(db, number_id: int) -> VendorWhatsAppNumber:
    number = db.get(VendorWhatsAppNumber, number_id)
    if number is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Number not found")
    return number


@router.get("/vendors")
def list_vendors(db: DbSession, _: ReadAdmin):
    """Every vendor with its alerts switch and numbers (active vendors first, then by name)."""
    vendors = db.exec(select(Vendor).order_by(Vendor.is_active.desc(), Vendor.name)).all()
    by_vendor: dict[int, list] = {}
    for n in db.exec(select(VendorWhatsAppNumber).order_by(VendorWhatsAppNumber.name, VendorWhatsAppNumber.id)):
        by_vendor.setdefault(n.vendor_id, []).append(vendor_alerts.number_out(n))
    switches = {s.vendor_id: s.alerts_enabled for s in db.exec(select(VendorAlertSetting))}
    return [{"vendor_id": v.id, "vendor_name": v.name, "vendor_active": v.is_active,
             "alerts_enabled": switches.get(v.id, True), "numbers": by_vendor.get(v.id, []),
             "active_numbers": sum(n["is_active"] for n in by_vendor.get(v.id, []))} for v in vendors]


@router.get("/vendors/{vendor_id}/numbers")
def list_vendor_numbers(vendor_id: int, db: DbSession, _: ReadAdmin):
    _vendor_or_404(db, vendor_id)
    return [vendor_alerts.number_out(n) for n in vendor_alerts.numbers(db, vendor_id)]


@router.post("/vendors/{vendor_id}/numbers", status_code=status.HTTP_201_CREATED)
def add_vendor_number(vendor_id: int, body: VendorNumberCreate, db: DbSession, user: AdminUser):
    """409 if this vendor already has the number (in any format); another vendor may have it too.
    Applies at once: the next alert to this vendor goes to it. Logged (action added)."""
    _vendor_or_404(db, vendor_id)
    now = whatsapp_alerts.utcnow()
    number = VendorWhatsAppNumber(vendor_id=vendor_id, name=body.name, phone_e164=_phone_or_422(body.phone),
                                  is_active=body.is_active, created_by=user.id, created_at=now,
                                  updated_by=user.id, updated_at=now)
    return _save_number(db, number, VENDOR_NUMBER, "added", user, None)


@router.patch("/vendor-numbers/{number_id}")
def update_vendor_number(number_id: int, body: VendorNumberUpdate, db: DbSession, user: AdminUser):
    """Only the fields sent change: name, phone, is_active (false = paused). Logged with before / after."""
    number = _vendor_number_or_404(db, number_id)
    action, before = _edit(number, body, user)
    return _save_number(db, number, VENDOR_NUMBER, action, user, before)


@router.delete("/vendor-numbers/{number_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_vendor_number(number_id: int, db: DbSession, user: AdminUser):
    """Messages already queued for it are still sent. Logged (action removed, with the old values)."""
    number = _vendor_number_or_404(db, number_id)
    vendor_alerts.log_change(db, kind=VENDOR_NUMBER, action="removed", actor=user, number_id=number.id,
                             vendor_id=number.vendor_id, before=vendor_alerts.number_out(number))
    db.delete(number)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/vendor-numbers/{number_id}/test")
def test_vendor_number(number_id: int, body: VendorTestBody, db: DbSession, user: AdminUser):
    """Sends a sample alert (template lead, bulk, upload_summary or visit) to this number now and returns the result.
    Works while alerts are disabled or the number is paused. 400 if the API key or template id is not set."""
    number = _vendor_number_or_404(db, number_id)
    vendor = _vendor_or_404(db, number.vendor_id)
    schema_check.require(db, MSG)
    if not settings.KWIKENGAGE_API_KEY:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "KWIKENGAGE_API_KEY is not set")
    try:
        message = vendor_alerts.send_test(db, number, vendor, body.template, user.id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    _log_test(db, VENDOR_NUMBER, number, user, body.template, message)
    return whatsapp_alerts.serialize(message)


@router.put("/vendors/{vendor_id}/alerts")
def set_vendor_alerts(vendor_id: int, body: VendorAlertsSwitch, db: DbSession, user: AdminUser):
    """The vendor's alerts switch, for all its numbers: off = nothing is queued for the vendor (leads
    assigned meanwhile are recorded as vendor_off and not sent later). Logged when it changes."""
    _vendor_or_404(db, vendor_id)
    setting = db.get(VendorAlertSetting, vendor_id)
    was = True if setting is None else setting.alerts_enabled
    if was != body.enabled:
        if setting is None:
            setting = VendorAlertSetting(vendor_id=vendor_id, alerts_enabled=body.enabled,
                                         updated_by=user.id, updated_at=whatsapp_alerts.utcnow())
        setting.alerts_enabled = body.enabled
        setting.updated_by, setting.updated_at = user.id, whatsapp_alerts.utcnow()
        db.add(setting)
        vendor_alerts.log_change(db, kind=VENDOR_ALERTS, action="alerts_on" if body.enabled else "alerts_off",
                                 actor=user, vendor_id=vendor_id, before={"alerts_enabled": was},
                                 after={"alerts_enabled": body.enabled})
        db.commit()
    return {"vendor_id": vendor_id, "alerts_enabled": body.enabled}


# ── Change log and the vendor alert ledger ─────────────────────────────
@router.get("/log")
def change_log(
    db: DbSession,
    _: ReadAdmin,
    kind: Literal["admin_number", "vendor_number", "vendor_alerts"] | None = None,
    vendor_id: int | None = None,
    number_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: PageSize = 20,
):
    """Every add / edit / pause / resume / remove / test of a number and every vendor switch change,
    newest first, with before / after values. number_id needs kind (admin and vendor ids overlap)."""
    query = select(WhatsAppChangeLog)
    if kind:
        query = query.where(WhatsAppChangeLog.kind == kind)
    if vendor_id is not None:
        query = query.where(WhatsAppChangeLog.vendor_id == vendor_id)
    if number_id is not None:
        query = query.where(WhatsAppChangeLog.number_id == number_id)
    total = db.exec(select(func.count()).select_from(query.subquery())).one()
    rows = db.exec(query.order_by(WhatsAppChangeLog.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [vendor_alerts.log_out(r) for r in rows], "total": total, "page": page,
            "page_size": page_size, "pages": (total + page_size - 1) // page_size}


@router.get("/vendor-lead-alerts")
def vendor_lead_alerts(
    db: DbSession,
    _: ReadAdmin,
    vendor_id: int | None = None,
    source: Literal["spin", "whatsapp", "wedding", "wedding_planner"] | None = None,
    lead_key: str | None = Query(None, max_length=100),
    state: Literal["alerted", "baseline", "old_lead", "alerts_off", "vendor_off", "no_numbers",
                   "no_template"] | None = None,
    page: int = Query(1, ge=1),
    page_size: PageSize = 20,
):
    """Why a vendor was or wasn't alerted about a lead: one row per (lead, vendor), newest first."""
    schema_check.require(db, LEDGER)
    query = select(VendorLeadAlert)
    for column, value in ((VendorLeadAlert.vendor_id, vendor_id), (VendorLeadAlert.source, source),
                          (VendorLeadAlert.lead_key, lead_key), (VendorLeadAlert.state, state)):
        if value is not None:
            query = query.where(column == value)
    total = db.exec(select(func.count()).select_from(query.subquery())).one()
    rows = db.exec(query.order_by(VendorLeadAlert.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [vendor_alerts.ledger_out(r) for r in rows], "total": total, "page": page,
            "page_size": page_size, "pages": (total + page_size - 1) // page_size}


@router.get("/store-visit-alerts")
def list_store_visit_alerts(
    db: DbSession,
    _: ReadAdmin,
    flow: Literal["vendor_to_koc", "dhruva"] | None = None,
    vendor_id: int | None = None,
    state: Literal["alerted", "alerts_off", "no_template", "vendor_off", "no_numbers"] | None = None,
    page: int = Query(1, ge=1),
    page_size: PageSize = 10,
):
    """The store visit ledger: one row per (spin visit, vendor or Dhruva, phone) ever handled, alerted or
    why not. Newest first."""
    query = select(StoreVisitAlert)
    if flow:
        query = query.where(StoreVisitAlert.flow == flow)
    if vendor_id is not None:
        query = query.where(StoreVisitAlert.vendor_id == vendor_id)
    if state:
        query = query.where(StoreVisitAlert.state == state)
    total = db.exec(select(func.count()).select_from(query.subquery())).one()
    rows = db.exec(query.order_by(StoreVisitAlert.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [shared_lead_alerts.visit_out(r) for r in rows], "total": total, "page": page,
            "page_size": page_size, "pages": (total + page_size - 1) // page_size}
