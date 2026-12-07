"""WhatsApp alerts (KwikEngage): the templates, the contacts, vendor pauses, the change log, the message
log, retry and test sends.

Admins manage everything; view-only logins read (and get the central 403 on writes); vendor and
Dhruva logins get 403. Who gets which alert: app/services/whatsapp_contacts.py. How alerts are queued and
sent: app/services/whatsapp_alerts.py (the outbox), app/services/shared_lead_alerts.py (upload summaries
and store visits) and app/services/vendor_alerts.py (KOC -> Vendors leads assigned to a vendor).
Every change to a contact, a template or a vendor pause, and every test send, is logged (GET /log) with
before / after.

Paths (prefix /api/v1/whatsapp-alerts): status, templates (GET), templates/{alert_type} (PATCH),
templates/{alert_type}/test (POST), contacts (GET, POST), contacts/{id} (PATCH, DELETE),
contacts/{id}/test (POST), vendors (GET), vendors/{vendor_id}/paused (PUT), dhruva (GET),
dhruva/paused (PUT), messages (GET),
messages/{id}/retry (POST), log (GET), vendor-lead-alerts (GET), store-visit-alerts (GET).
(Before 2026-12-08: recipients, test, vendors/{id}/numbers, vendors/{id}/alerts, vendor-numbers/{id}:
removed, replaced by contacts and vendors/{id}/paused.)

A table still in an older shape (its migration not run yet) gives a 503 naming the migration instead of
a 500 (app/core/schema_check.py); GET /status still answers, with schema_problems.
"""
from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query, Response, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.api.deps import AdminUser, DbSession, PageSize, ReadAdmin
from app.core import schema_check
from app.core.config import settings
from app.models.branch import Branch
from app.models.vendor import Vendor
from app.models.whatsapp_alert import (
    ContactCreate, ContactOwner, ContactTestBody, ContactUpdate, MessageStatus, OwnerPause, StoreVisitAlert,
    TemplateTestBody, TemplateUpdate, VendorAlertSetting, VendorLeadAlert, VendorPause, WhatsAppChangeLog,
    WhatsAppContact, WhatsAppMessage, WhatsAppOwnerSetting, WhatsAppTemplate,
)
from app.services import phones, shared_lead_alerts, vendor_alerts, whatsapp_alerts, whatsapp_contacts

router = APIRouter(prefix="/whatsapp-alerts", tags=["whatsapp alerts"])

CONTACT, TEMPLATE, VENDOR_PAUSED, DHRUVA_PAUSED = "contact", "template", "vendor_paused", "dhruva_paused"  # log kinds
MSG, LEDGER = "crm_whatsapp_messages", "crm_vendor_lead_alerts"                # schema_check.require
CONTACTS, TEMPLATES, OWNERS = "crm_whatsapp_contacts", "crm_whatsapp_templates", "crm_whatsapp_owner_settings"
DUPLICATE = {ContactOwner.KOC: "This number is already a KOC contact",
             ContactOwner.DHRUVA: "This number is already a Dhruva contact",
             ContactOwner.VENDOR: "This vendor already has this number"}
OWNER_ORDER = {ContactOwner.KOC: 0, ContactOwner.DHRUVA: 1, ContactOwner.VENDOR: 2}
AlertTypePath = Literal["upload_summary", "store_visit", "vendor_lead", "vendor_bulk"]


def _422(field: str, message: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, [{"field": field, "message": message}])


def _phone_or_422(raw: str) -> str:
    phone = phones.normalize(raw)
    if phone.e164 is None:
        raise _422("phone", phone.error or "Not a valid phone number")
    return phone.e164


def _api_key_or_400() -> None:
    if not settings.KWIKENGAGE_API_KEY:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "KWIKENGAGE_API_KEY is not set")


def _vendor_or_404(db, vendor_id: int) -> Vendor:
    vendor = db.get(Vendor, vendor_id)
    if vendor is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vendor not found")
    return vendor


# ── Status ─────────────────────────────────────────────────────────────
@router.get("/status")
def get_status(db: DbSession, _: ReadAdmin):
    """Is everything set up? (The API key itself is never returned.) schema_problems: {table: the
    columns it lacks, with the migration to run}; while crm_whatsapp_messages has some, the message
    counts are null. contacts_not_moved: the old number lists have rows but there are no contacts yet
    (migrations/2026-12-08_whatsapp_contacts_templates.sql not run)."""
    problems = {name: {"missing_columns": missing, "fix": schema_check.hint(name)}
                for name in (MSG, LEDGER, CONTACTS, TEMPLATES, OWNERS)
                if (missing := schema_check.missing_columns(db.get_bind(), name))}
    pending = failed = None
    if MSG not in problems:
        pending = db.exec(select(func.count()).select_from(WhatsAppMessage)
                          .where(WhatsAppMessage.status == MessageStatus.PENDING)).one()
        failed = db.exec(select(func.count()).select_from(WhatsAppMessage)
                         .where(WhatsAppMessage.status == MessageStatus.FAILED)).one()
    active = select(func.count()).select_from(WhatsAppContact).where(WhatsAppContact.is_active == True)  # noqa: E712
    assignment_on = vendor_alerts.assignment_alerts_on(db)
    return {
        "schema_problems": problems,
        "enabled": settings.WHATSAPP_ALERTS_ENABLED,
        "api_key_set": bool(settings.KWIKENGAGE_API_KEY),
        "phone_format": settings.KWIKENGAGE_PHONE_FORMAT,
        "worker_seconds": settings.WHATSAPP_WORKER_SECONDS,
        "templates": whatsapp_contacts.templates_out(db),
        "active_koc_contacts": db.exec(active.where(WhatsAppContact.owner_key == ContactOwner.KOC)).one(),
        "active_dhruva_contacts": db.exec(active.where(WhatsAppContact.owner_key == ContactOwner.DHRUVA)).one(),
        "active_vendor_contacts": db.exec(active.where(WhatsAppContact.vendor_id != None)).one(),  # noqa: E711
        "vendors_paused": len(whatsapp_contacts.paused_vendors(db)),
        "dhruva_paused": whatsapp_contacts.dhruva_paused(db),
        "contacts_not_moved": whatsapp_contacts.legacy_not_moved(db),
        "pending_messages": pending,
        "failed_messages": failed,
        # Alerts when leads are assigned to vendors (app/services/vendor_alerts.py): on = the vendor_lead
        # or vendor_bulk template is on; off = nothing queued or scanned
        "vendor_assignment_alerts_enabled": assignment_on,
        "vendor_templates_required": assignment_on,
        "vendor_scan_seconds": settings.VENDOR_ALERT_SCAN_SECONDS,
        "vendor_new_lead_days": vendor_alerts.NEW_LEAD_DAYS,
        "vendor_alerts_started": vendor_alerts.baselines(db),
        # Store visits of shared leads (app/services/shared_lead_alerts.py)
        "store_visit_alerts_started": whatsapp_alerts.iso(shared_lead_alerts.go_live(db)),
        "store_visit_days": shared_lead_alerts.VISIT_DAYS,
    }


# ── Templates ──────────────────────────────────────────────────────────
def _template_values(t) -> dict:
    return {"alert_type": t.alert_type, "template_id": t.template_id or None, "language": t.language,
            "enabled": t.enabled}


@router.get("/templates")
def list_templates(db: DbSession, _: ReadAdmin):
    """One per alert type: KwikEngage template id, language, on / off, ready (on and has an id), source
    (table, or env while its row is missing) and the parameters the code fills (read-only)."""
    return whatsapp_contacts.templates_out(db)


@router.patch("/templates/{alert_type}")
def update_template(body: TemplateUpdate, db: DbSession, user: AdminUser,
                    alert_type: AlertTypePath = Path(...)):
    """Only the fields sent change: template_id, language, enabled (off = nothing queued for this alert;
    queued messages are still sent). 422 when it would be on without an id. Logged with before / after
    (paused / resumed when only enabled changed, edited otherwise)."""
    schema_check.require(db, TEMPLATES)
    row = db.get(WhatsAppTemplate, alert_type)
    current = whatsapp_contacts.template(db, alert_type)
    before = _template_values(current)
    if row is None:                                      # not seeded yet: start from the .env values
        row = WhatsAppTemplate(alert_type=alert_type, template_id=current.template_id, language=current.language,
                               enabled=current.enabled, updated_at=whatsapp_alerts.utcnow())
    sent = body.model_fields_set
    if "template_id" in sent:
        row.template_id = (body.template_id or "").strip()
    if "language" in sent and body.language is not None:
        row.language = body.language.strip()
    if "enabled" in sent and body.enabled is not None:
        row.enabled = body.enabled
    if row.enabled and not row.template_id:
        raise _422("template_id", "Set the KwikEngage template id before turning this alert on")
    after = _template_values(whatsapp_contacts._from_row(row))
    if after != before or db.get(WhatsAppTemplate, alert_type) is None:
        row.updated_by, row.updated_at = user.id, whatsapp_alerts.utcnow()
        db.add(row)
        changed = {k for k in after if after[k] != before[k]}
        if changed:
            action = ("resumed" if row.enabled else "paused") if changed == {"enabled"} else "edited"
            vendor_alerts.log_change(db, kind=TEMPLATE, action=action, actor=user, before=before, after=after)
        db.commit()
        db.refresh(row)
    return whatsapp_contacts.template_out(whatsapp_contacts._from_row(row), row)


@router.post("/templates/{alert_type}/test")
def test_template(body: TemplateTestBody, db: DbSession, user: AdminUser, alert_type: AlertTypePath = Path(...)):
    """Sends a sample of this template to one contact now and returns the result, including KwikEngage's
    answer. Works while the template is off or WHATSAPP_ALERTS_ENABLED is false. 400 if the API key or
    the template id is not set."""
    return _test(db, _contact_or_404(db, body.contact_id), alert_type, user)


# ── Contacts ───────────────────────────────────────────────────────────
def _contact_or_404(db, contact_id: int) -> WhatsAppContact:
    contact = db.get(WhatsAppContact, contact_id)
    if contact is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Contact not found")
    return contact


def _check_vendor(db, vendor_id: int | None) -> None:
    if vendor_id is not None and db.get(Vendor, vendor_id) is None:
        raise _422("vendor_id", "No such vendor")


def _owner(owner: str | None, vendor_id: int | None) -> tuple[str, int | None]:
    """(owner, vendor_id) from a body: owner not given -> vendor when vendor_id is set, else koc. 422 when
    a vendor contact has no vendor_id, or a KOC / Dhruva contact has one."""
    owner = owner or (ContactOwner.VENDOR if vendor_id is not None else ContactOwner.KOC)
    if owner == ContactOwner.VENDOR and vendor_id is None:
        raise _422("vendor_id", "A vendor contact needs vendor_id")
    if owner != ContactOwner.VENDOR and vendor_id is not None:
        raise _422("vendor_id", f"A {owner} contact has no vendor")
    return owner, vendor_id


def _no_vendor_alerts_for_dhruva(contact: WhatsAppContact) -> None:
    """Dhruva contacts never get the vendor alerts: 422 when one of those toggles would be on."""
    if whatsapp_contacts.owner_of(contact) == ContactOwner.DHRUVA and any(
            whatsapp_contacts.toggle(contact, a) for a in whatsapp_contacts.VENDOR_ALERTS):
        raise _422("alerts", "Dhruva contacts can't get the vendor_lead / vendor_bulk alerts")


def _branch_ids(db, all_branches: bool, branch_ids: list[str]) -> list[str]:
    """The branch list to store: [] for all branches; otherwise known Branches page ids (422 if empty or
    unknown), as strings, without repeats."""
    if all_branches:
        return []
    out: list[str] = []
    for raw in branch_ids:
        value = str(raw).strip()
        if not value.isdigit() or db.get(Branch, int(value)) is None:
            raise _422("branch_ids", f"No such branch: {raw}")
        if str(int(value)) not in out:
            out.append(str(int(value)))
    if not out:
        raise _422("branch_ids", "Pick at least one branch, or all branches")
    return out


def _save_contact(db, contact: WhatsAppContact, action: str | None, user, before: dict | None) -> dict:
    """Save a contact with its change log row, in one commit (action None: nothing changed, nothing
    logged). 409 when its owner (KOC or the vendor) already has the number."""
    db.add(contact)
    try:
        db.flush()
        if action is not None:
            vendor_alerts.log_change(db, kind=CONTACT, action=action, actor=user, number_id=contact.id,
                                     vendor_id=contact.vendor_id, before=before,
                                     after=whatsapp_contacts.log_values(contact))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, DUPLICATE[whatsapp_contacts.owner_of(contact)]) from None
    db.refresh(contact)
    return whatsapp_contacts.contact_out(contact, whatsapp_contacts.vendor_names(db))


@router.get("/contacts")
def list_contacts(
    db: DbSession,
    _: ReadAdmin,
    owner: Literal["koc", "dhruva", "vendor"] | None = Query(None, description="Only this owner's contacts"),
    vendor_id: int | None = Query(None, description="This vendor's contacts"),
    koc: bool | None = Query(None, description="true: KOC contacts only; false: vendor contacts only"),
    active: bool | None = None,
):
    """KOC contacts first, then Dhruva's, then vendor contacts by vendor; each by name."""
    schema_check.require(db, CONTACTS)
    query = select(WhatsAppContact)
    if owner in (ContactOwner.KOC, ContactOwner.DHRUVA):
        query = query.where(WhatsAppContact.owner_key == owner)
    elif owner == ContactOwner.VENDOR:
        query = query.where(WhatsAppContact.vendor_id != None)  # noqa: E711
    if vendor_id is not None:
        query = query.where(WhatsAppContact.vendor_id == vendor_id)
    if koc is True:
        query = query.where(WhatsAppContact.owner_key == ContactOwner.KOC)
    elif koc is False:
        query = query.where(WhatsAppContact.vendor_id != None)  # noqa: E711
    if active is not None:
        query = query.where(WhatsAppContact.is_active == active)
    names = whatsapp_contacts.vendor_names(db)
    rows = sorted(db.exec(query).all(), key=lambda c: (OWNER_ORDER[whatsapp_contacts.owner_of(c)],
                                                       (names.get(c.vendor_id) or "").lower(), c.vendor_id or 0,
                                                       c.name.lower(), c.id))
    return [whatsapp_contacts.contact_out(c, names) for c in rows]


@router.post("/contacts", status_code=status.HTTP_201_CREATED)
def add_contact(body: ContactCreate, db: DbSession, user: AdminUser):
    """owner: koc, dhruva or vendor (with vendor_id); not sent: vendor when vendor_id is set, else koc.
    409 if its owner already has the number (in any format); different owners may share one. Toggles not
    sent: KOC and Dhruva upload_summary + store_visit; vendor contacts all four. Dhruva contacts never get
    the vendor alerts (422 if sent on). Applies at once. Logged (action added)."""
    schema_check.require(db, CONTACTS)
    owner, vendor_id = _owner(body.owner, body.vendor_id)
    _check_vendor(db, vendor_id)
    now = whatsapp_alerts.utcnow()
    contact = WhatsAppContact(name=body.name, phone_e164=_phone_or_422(body.phone), vendor_id=vendor_id,
                              owner_key=whatsapp_contacts.owner_key(vendor_id, owner), all_branches=body.all_branches,
                              branch_ids=_branch_ids(db, body.all_branches, body.branch_ids),
                              is_active=body.is_active, created_by=user.id, created_at=now, updated_by=user.id,
                              updated_at=now)
    toggles = dict(whatsapp_contacts.DEFAULT_TOGGLES[owner])
    if body.alerts is not None:
        toggles.update({a: v for a, v in body.alerts.model_dump(exclude_none=True).items()})
    for alert, value in toggles.items():
        whatsapp_contacts.set_toggle(contact, alert, value)
    _no_vendor_alerts_for_dhruva(contact)
    return _save_contact(db, contact, "added", user, None)


@router.patch("/contacts/{contact_id}")
def update_contact(contact_id: int, body: ContactUpdate, db: DbSession, user: AdminUser):
    """Only the fields sent change: name, phone, owner / vendor_id (moves the contact: owner vendor needs
    vendor_id; vendor_id alone: set = that vendor's, null = KOC; to Dhruva turns the vendor toggles off),
    all_branches, branch_ids, is_active (false = paused: kept, gets nothing), alerts (only the toggles
    sent; a Dhruva contact can't have the vendor ones: 422). Logged with before / after: paused / resumed
    when only is_active changed, edited otherwise; nothing changed, nothing logged."""
    schema_check.require(db, CONTACTS)
    contact = _contact_or_404(db, contact_id)
    before = whatsapp_contacts.log_values(contact)
    sent = body.model_fields_set
    if "name" in sent and body.name is not None:
        contact.name = body.name
    if "phone" in sent and body.phone is not None:
        contact.phone_e164 = _phone_or_422(body.phone)
    if ("owner" in sent and body.owner is not None) or "vendor_id" in sent:
        current = whatsapp_contacts.owner_of(contact)
        vendor_id = body.vendor_id if "vendor_id" in sent else (contact.vendor_id if body.owner == ContactOwner.VENDOR
                                                                 else None)
        owner = body.owner if "owner" in sent and body.owner is not None else (
            ContactOwner.VENDOR if vendor_id is not None
            else (ContactOwner.KOC if current == ContactOwner.VENDOR else current))
        owner, vendor_id = _owner(owner, vendor_id)
        _check_vendor(db, vendor_id)
        contact.vendor_id = vendor_id
        contact.owner_key = whatsapp_contacts.owner_key(vendor_id, owner)
        if owner == ContactOwner.DHRUVA and current != ContactOwner.DHRUVA:
            for alert in whatsapp_contacts.VENDOR_ALERTS:              # Dhruva contacts never get them
                whatsapp_contacts.set_toggle(contact, alert, False)
    if "is_active" in sent and body.is_active is not None:
        contact.is_active = body.is_active
    if sent & {"all_branches", "branch_ids"}:
        all_branches = contact.all_branches if body.all_branches is None else body.all_branches
        ids = body.branch_ids if body.branch_ids is not None else list(contact.branch_ids or [])
        contact.branch_ids = _branch_ids(db, all_branches, ids)
        contact.all_branches = all_branches
    if body.alerts is not None:
        for alert, value in body.alerts.model_dump(exclude_none=True).items():
            whatsapp_contacts.set_toggle(contact, alert, value)
    _no_vendor_alerts_for_dhruva(contact)
    after = whatsapp_contacts.log_values(contact)
    if after == before:
        return whatsapp_contacts.contact_out(contact, whatsapp_contacts.vendor_names(db))
    contact.updated_by, contact.updated_at = user.id, whatsapp_alerts.utcnow()
    changed = {k for k in after if after[k] != before[k]}
    action = ("resumed" if contact.is_active else "paused") if changed == {"is_active"} else "edited"
    return _save_contact(db, contact, action, user, before)


@router.delete("/contacts/{contact_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_contact(contact_id: int, db: DbSession, user: AdminUser):
    """Messages already queued for it are still sent; the log keeps its values."""
    schema_check.require(db, CONTACTS)
    contact = _contact_or_404(db, contact_id)
    vendor_alerts.log_change(db, kind=CONTACT, action="removed", actor=user, number_id=contact.id,
                             vendor_id=contact.vendor_id, before=whatsapp_contacts.log_values(contact))
    db.delete(contact)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/contacts/{contact_id}/test")
def test_contact(contact_id: int, body: ContactTestBody, db: DbSession, user: AdminUser):
    """Sends a sample of one alert's template (upload_summary default, store_visit, vendor_lead,
    vendor_bulk) to this contact now. Works while it is paused, the template off or
    WHATSAPP_ALERTS_ENABLED false. 400 if the API key or the template id is not set; 422 a vendor
    template to a Dhruva contact."""
    return _test(db, _contact_or_404(db, contact_id), body.template, user)


def _test(db, contact: WhatsAppContact, alert_type: str, user) -> dict:
    if not whatsapp_contacts.allowed(contact, alert_type):
        raise _422("template", "Dhruva contacts never get the vendor_lead / vendor_bulk alerts")
    schema_check.require(db, MSG)
    _api_key_or_400()
    try:
        message = whatsapp_contacts.send_test(db, contact, alert_type, user.id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    vendor_alerts.log_change(db, kind=CONTACT, action="test", actor=user, number_id=contact.id,
                             vendor_id=contact.vendor_id, before=None,
                             after={**whatsapp_contacts.log_values(contact), "template": alert_type,
                                    "message_id": message.id, "status": whatsapp_alerts.display_status(message),
                                    "error": message.last_error})
    db.commit()
    return whatsapp_alerts.serialize(message)


# ── Vendors: paused ────────────────────────────────────────────────────
@router.get("/vendors")
def list_vendors(db: DbSession, _: ReadAdmin):
    """Every vendor (active first, then by name) with paused and its contacts (all / active)."""
    vendors = db.exec(select(Vendor).order_by(Vendor.is_active.desc(), Vendor.name)).all()
    paused = whatsapp_contacts.paused_vendors(db)
    counts: dict[int, list[int]] = {}
    for vid, active in db.exec(select(WhatsAppContact.vendor_id, WhatsAppContact.is_active)
                               .where(WhatsAppContact.vendor_id != None)):  # noqa: E711
        c = counts.setdefault(vid, [0, 0])
        c[0] += 1
        c[1] += bool(active)
    return [{"vendor_id": v.id, "vendor_name": v.name, "vendor_active": v.is_active, "paused": v.id in paused,
             "contacts": counts.get(v.id, [0, 0])[0], "active_contacts": counts.get(v.id, [0, 0])[1]}
            for v in vendors]


@router.put("/vendors/{vendor_id}/paused")
def set_vendor_paused(vendor_id: int, body: VendorPause, db: DbSession, user: AdminUser):
    """Paused: none of the vendor's contacts gets any alert (KOC contacts still do); their toggles are
    kept, and apply again when unpaused. Leads assigned meanwhile are recorded as vendor_off when nobody
    else gets them, and not sent later. Logged when it changes (paused / unpaused)."""
    _vendor_or_404(db, vendor_id)
    setting = db.get(VendorAlertSetting, vendor_id)
    was = setting is not None and not setting.alerts_enabled
    if was != body.paused:
        now = whatsapp_alerts.utcnow()
        if setting is None:
            setting = VendorAlertSetting(vendor_id=vendor_id, alerts_enabled=True, updated_by=user.id, updated_at=now)
        setting.alerts_enabled = not body.paused
        setting.updated_by, setting.updated_at = user.id, now
        db.add(setting)
        vendor_alerts.log_change(db, kind=VENDOR_PAUSED, action="paused" if body.paused else "unpaused",
                                 actor=user, vendor_id=vendor_id, before={"paused": was},
                                 after={"paused": body.paused})
        db.commit()
    return {"vendor_id": vendor_id, "paused": body.paused}


# ── Dhruva: paused ─────────────────────────────────────────────────────
@router.get("/dhruva")
def get_dhruva(db: DbSession, _: ReadAdmin):
    """Dhruva as an owner of contacts: paused and its contacts (all / active)."""
    rows = db.exec(select(WhatsAppContact.is_active).where(WhatsAppContact.owner_key == ContactOwner.DHRUVA)).all()
    return {"paused": whatsapp_contacts.dhruva_paused(db), "contacts": len(rows), "active_contacts": sum(map(bool, rows))}


@router.put("/dhruva/paused")
def set_dhruva_paused(body: OwnerPause, db: DbSession, user: AdminUser):
    """Paused: no Dhruva contact gets any alert (KOC contacts still get Dhruva's alerts); their toggles are
    kept, and apply again when unpaused. Store visits nobody gets meanwhile are recorded as vendor_off and
    not sent later. Logged when it changes (kind dhruva_paused: paused / unpaused)."""
    schema_check.require(db, OWNERS)
    was = whatsapp_contacts.dhruva_paused(db)
    if was != body.paused:
        now = whatsapp_alerts.utcnow()
        setting = db.get(WhatsAppOwnerSetting, ContactOwner.DHRUVA) or WhatsAppOwnerSetting(
            owner_key=ContactOwner.DHRUVA, updated_at=now)
        setting.paused, setting.updated_by, setting.updated_at = body.paused, user.id, now
        db.add(setting)
        vendor_alerts.log_change(db, kind=DHRUVA_PAUSED, action="paused" if body.paused else "unpaused", actor=user,
                                 before={"paused": was}, after={"paused": body.paused})
        db.commit()
    return {"paused": body.paused}


# ── Message log ────────────────────────────────────────────────────────
@router.get("/messages")
def list_messages(
    db: DbSession,
    _: ReadAdmin,
    status_: Literal["pending", "sending", "sent", "failed"] | None = Query(None, alias="status"),
    recipient_type: Literal["admin", "vendor", "dhruva"] | None = Query(
        None, description="admin: KOC contacts; vendor: vendors' contacts; dhruva: Dhruva contacts"),
    vendor_id: int | None = Query(None, description="Messages about / to this vendor"),
    kind: Literal["upload_summary", "store_visit", "vendor_assigned", "vendor_assigned_bulk", "test",
                  "vendor_lead", "vendor_bulk"] | None = None,
    page: int = Query(1, ge=1),
    page_size: PageSize = 10,
):
    """Newest first. Every row, old kinds (vendor_lead, vendor_bulk: before Dec 2026, recipient_type
    admin) and new. recipient_id: the contact (rows before 2026-12-08: the old lists' ids)."""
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


# ── Change log and the vendor alert ledger ─────────────────────────────
@router.get("/log")
def change_log(
    db: DbSession,
    _: ReadAdmin,
    kind: Literal["contact", "template", "vendor_paused", "dhruva_paused",
                  "admin_number", "vendor_number", "vendor_alerts"] | None = Query(
        None, description="contact, template, vendor_paused, dhruva_paused; before 2026-12-08: admin_number, "
                          "vendor_number, vendor_alerts"),
    vendor_id: int | None = None,
    number_id: int | None = Query(None, description="A contact id (with kind=contact; old kinds: the old lists' ids)"),
    page: int = Query(1, ge=1),
    page_size: PageSize = 20,
):
    """Every add / edit / pause / resume / remove / test of a contact, every template change and every
    vendor or Dhruva pause, newest first, with before / after values."""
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
    """Why a lead assigned to a vendor was or wasn't alerted: one row per (lead, vendor), newest first."""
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
