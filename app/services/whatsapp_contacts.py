"""Who gets which WhatsApp alert: the templates (one per alert type) and the contacts.

Templates (crm_whatsapp_templates, one row per AlertType): the KwikEngage template id, its language and
on / off. seed_templates() (at startup) adds a missing row from .env: on when its .env id is set (the two
vendor alerts also need VENDOR_ASSIGNMENT_ALERTS_ENABLED=true). After that the row is what counts; .env is
only the fallback while a row is missing. WHATSAPP_ALERTS_ENABLED (.env) stays the master switch.

Contacts (crm_whatsapp_contacts), by owner (owner_key): KOC ("koc"), Dhruva ("dhruva"; both without a
vendor) and vendors ("vendor:<id>"). An alert goes to a contact only when
  - its template is on and has an id (usable()),
  - the contact is active and its toggle for that alert is on,
  - the lead's branch is one of the contact's branches, when the alert has a branch (store visits; spin
    leads assigned to a vendor) - "all branches" always matches, and an alert without a branch (upload
    summaries, sheet leads) goes to every branch list,
  - a vendor contact: the alert is about its vendor, and the vendor is not paused (crm_vendor_alert_settings;
    pausing keeps the contacts' toggles, unpausing applies them again),
  - a Dhruva contact: the alert is about Dhruva (Dhruva -> KOC upload summaries and store visits; never
    the vendor alerts), and Dhruva is not paused (crm_whatsapp_owner_settings),
  - KOC contacts: every alert, about any vendor and about Dhruva.
"""
from dataclasses import dataclass

from sqlmodel import Session, select

from app.core.config import settings
from app.models.vendor import Vendor
from app.models.whatsapp_alert import (
    AlertType, ContactOwner, RecipientType, VendorAlertSetting, VendorWhatsAppNumber, WhatsAppContact,
    WhatsAppOwnerSetting, WhatsAppRecipient, WhatsAppTemplate,
)

KOC_OWNER = ContactOwner.KOC
DHRUVA_OWNER = ContactOwner.DHRUVA
DHRUVA_NAME = "Dhruva"
VENDOR_ALERTS = (AlertType.VENDOR_LEAD, AlertType.VENDOR_BULK)

# The .env names each template falls back to
ENV_IDS = {
    AlertType.UPLOAD_SUMMARY: "KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID",
    AlertType.STORE_VISIT: "KWIKENGAGE_VISIT_TEMPLATE_ID",
    AlertType.VENDOR_LEAD: "KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID",
    AlertType.VENDOR_BULK: "KWIKENGAGE_VENDOR_BULK_TEMPLATE_ID",
}
LABELS = {
    AlertType.UPLOAD_SUMMARY: "Upload summary (Vendor -> KOC / Dhruva -> KOC)",
    AlertType.STORE_VISIT: "Store visit of a shared lead",
    AlertType.VENDOR_LEAD: "New lead assigned to a vendor",
    AlertType.VENDOR_BULK: "Several leads assigned to a vendor (summary)",
}
# The approved templates' parameters, in order (read-only: the code fills them)
PARAMETERS = {
    AlertType.UPLOAD_SUMMARY: ["{{1}} vendor name, or Dhruva", "{{2}} leads shared", "{{3}} already with KOC",
                               "{{4}} uploaded to the CRM"],
    AlertType.STORE_VISIT: ["{{1}} vendor name, or Dhruva", "{{2}} lead name and phone (or the phone)",
                            "{{3}} branch visited", "{{4}} visit date (IST)"],
    AlertType.VENDOR_LEAD: ["{{1}} vendor", "{{2}} lead name (the phone when none)", "{{3}} lead phone", "{{4}} city",
                            "{{5}} source", "{{6}} date (IST)"],
    AlertType.VENDOR_BULK: ["{{1}} date (IST)", "{{2}} vendor", "{{3}} number of leads",
                            "{{4}} per source (Spin 3, Wedding 1)"],
}
DEFAULT_TOGGLES = {                         # a new contact, when none are sent
    KOC_OWNER: {AlertType.UPLOAD_SUMMARY: True, AlertType.STORE_VISIT: True, AlertType.VENDOR_LEAD: False,
                AlertType.VENDOR_BULK: False},
    DHRUVA_OWNER: {AlertType.UPLOAD_SUMMARY: True, AlertType.STORE_VISIT: True, AlertType.VENDOR_LEAD: False,
                   AlertType.VENDOR_BULK: False},
    ContactOwner.VENDOR: dict.fromkeys(AlertType.ALL, True),
}


def utcnow():
    from app.services import whatsapp_alerts

    return whatsapp_alerts.utcnow()


# ── Templates ──────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Template:
    alert_type: str
    template_id: str
    language: str
    enabled: bool
    source: str                     # "table" or "env" (no row yet)

    @property
    def usable(self) -> bool:
        return self.enabled and bool(self.template_id)


def env_template(alert_type: str) -> Template:
    template_id = getattr(settings, ENV_IDS[alert_type], "") or ""
    enabled = bool(template_id)
    if alert_type in VENDOR_ALERTS:
        enabled = enabled and bool(settings.VENDOR_ASSIGNMENT_ALERTS_ENABLED)
    return Template(alert_type, template_id, settings.KWIKENGAGE_TEMPLATE_LANGUAGE or "en", enabled, "env")


def _from_row(row: WhatsAppTemplate) -> Template:
    return Template(row.alert_type, row.template_id or "", row.language or "en", bool(row.enabled), "table")


def template(db: Session, alert_type: str) -> Template:
    row = db.get(WhatsAppTemplate, alert_type)
    return _from_row(row) if row is not None else env_template(alert_type)


def usable(db: Session, alert_type: str) -> Template | None:
    """The template when it is on and has an id; else None (nothing is queued for this alert)."""
    t = template(db, alert_type)
    return t if t.usable else None


def seed_templates(db: Session) -> list[str]:
    """Add the missing rows from .env (startup). Returns the alert types added."""
    have = {r.alert_type for r in db.exec(select(WhatsAppTemplate))}
    added = []
    for alert_type in AlertType.ALL:
        if alert_type not in have:
            t = env_template(alert_type)
            db.add(WhatsAppTemplate(alert_type=alert_type, template_id=t.template_id, language=t.language,
                                    enabled=t.enabled, updated_by=None, updated_at=utcnow()))
            added.append(alert_type)
    if added:
        db.commit()
    return added


def template_out(t: Template, row: WhatsAppTemplate | None = None) -> dict:
    from app.services import whatsapp_alerts

    return {"alert_type": t.alert_type, "label": LABELS[t.alert_type], "template_id": t.template_id or None,
            "language": t.language, "enabled": t.enabled, "ready": t.usable, "source": t.source,
            "parameters": PARAMETERS[t.alert_type],
            "updated_by": getattr(row, "updated_by", None),
            "updated_at": whatsapp_alerts.iso(getattr(row, "updated_at", None))}


def templates_out(db: Session) -> list[dict]:
    rows = {r.alert_type: r for r in db.exec(select(WhatsAppTemplate))}
    return [template_out(_from_row(rows[a]) if a in rows else env_template(a), rows.get(a)) for a in AlertType.ALL]


def assignment_alerts_on(db: Session) -> bool:
    """Vendor "new lead assigned" alerts at all: the vendor_lead or the vendor_bulk template is on."""
    return any(template(db, a).enabled for a in VENDOR_ALERTS)


# ── Vendors and Dhruva paused ──────────────────────────────────────────
def is_paused(db: Session, vendor_id: int | None) -> bool:
    if vendor_id is None:
        return False
    setting = db.get(VendorAlertSetting, vendor_id)
    return setting is not None and not setting.alerts_enabled


def dhruva_paused(db: Session) -> bool:
    setting = db.get(WhatsAppOwnerSetting, DHRUVA_OWNER)
    return setting is not None and bool(setting.paused)


def paused_vendors(db: Session) -> set[int]:
    return {s.vendor_id for s in db.exec(select(VendorAlertSetting).where(VendorAlertSetting.alerts_enabled == False))}  # noqa: E712


# ── Contacts ───────────────────────────────────────────────────────────
def owner_key(vendor_id: int | None, owner: str | None = None) -> str:
    """"koc", "dhruva" or "vendor:<id>". owner None: vendor when vendor_id is set, else koc."""
    if vendor_id is not None:
        return f"vendor:{vendor_id}"
    return DHRUVA_OWNER if owner == DHRUVA_OWNER else KOC_OWNER


def owner_of(contact: WhatsAppContact) -> str:
    """koc, dhruva or vendor (ContactOwner)."""
    if contact.vendor_id is not None:
        return ContactOwner.VENDOR
    return DHRUVA_OWNER if contact.owner_key == DHRUVA_OWNER else KOC_OWNER


def allowed(contact: WhatsAppContact, alert_type: str) -> bool:
    """A Dhruva contact never gets the vendor alerts (whatever its toggles say)."""
    return not (owner_of(contact) == DHRUVA_OWNER and alert_type in VENDOR_ALERTS)


def toggle(contact: WhatsAppContact, alert_type: str) -> bool:
    return bool(getattr(contact, f"alert_{alert_type}"))


def set_toggle(contact: WhatsAppContact, alert_type: str, value: bool) -> None:
    setattr(contact, f"alert_{alert_type}", bool(value))


def branch_ok(contact: WhatsAppContact, branch_id) -> bool:
    """The alert's branch (None: the alert has none) is one of the contact's branches."""
    if branch_id in (None, "") or contact.all_branches:
        return True
    return str(branch_id) in {str(b) for b in (contact.branch_ids or [])}


def recipient_type(contact: WhatsAppContact) -> str:
    return {ContactOwner.VENDOR: RecipientType.VENDOR, DHRUVA_OWNER: RecipientType.DHRUVA}.get(
        owner_of(contact), RecipientType.ADMIN)


def _active(db: Session) -> list[WhatsAppContact]:
    return list(db.exec(select(WhatsAppContact).where(WhatsAppContact.is_active == True)  # noqa: E712
                        .order_by(WhatsAppContact.id)).all())                # oldest first, as before


def for_vendor(db: Session, vendor_id: int | None, *, dhruva: bool = False) -> list[WhatsAppContact]:
    """Active contacts an alert may go to: about a vendor, the vendor's own (unless it is paused); about
    Dhruva (dhruva=True), the Dhruva contacts (unless Dhruva is paused); then, always, the KOC contacts.
    Toggles and branches are not checked here."""
    contacts = _active(db)
    if dhruva:
        own = [] if dhruva_paused(db) else [c for c in contacts if owner_of(c) == DHRUVA_OWNER]
    elif vendor_id is not None and not is_paused(db, vendor_id):
        own = [c for c in contacts if c.vendor_id == vendor_id]
    else:
        own = []
    return own + [c for c in contacts if owner_of(c) == KOC_OWNER]


def recipients(db: Session, alert_type: str, vendor_id: int | None, branch_id=None, *,
               dhruva: bool = False) -> list[WhatsAppContact]:
    """Who gets this alert about this vendor (dhruva=True: about Dhruva), for a lead of this branch (None:
    the alert has no branch). The template is not checked here (usable())."""
    return [c for c in for_vendor(db, vendor_id, dhruva=dhruva)
            if allowed(c, alert_type) and toggle(c, alert_type) and branch_ok(c, branch_id)]


def contact_out(c: WhatsAppContact, vendor_names: dict[int, str] | None = None) -> dict:
    from app.services import whatsapp_alerts

    return {"id": c.id, "name": c.name, "phone": c.phone_e164, "owner": owner_of(c), "vendor_id": c.vendor_id,
            "vendor_name": (vendor_names or {}).get(c.vendor_id) if c.vendor_id is not None else None,
            "all_branches": c.all_branches, "branch_ids": [] if c.all_branches else list(c.branch_ids or []),
            "is_active": c.is_active, "alerts": {a: toggle(c, a) for a in AlertType.ALL},
            "created_at": whatsapp_alerts.iso(c.created_at), "updated_at": whatsapp_alerts.iso(c.updated_at)}


def log_values(c: WhatsAppContact) -> dict:
    """A contact as the change log keeps it (before / after)."""
    out = contact_out(c)
    for k in ("vendor_name", "created_at", "updated_at"):
        out.pop(k)
    return out


def vendor_names(db: Session) -> dict[int, str]:
    return {v.id: v.name for v in db.exec(select(Vendor))}


def legacy_not_moved(db: Session) -> bool:
    """The old number lists have rows but crm_whatsapp_contacts is empty: the migration was not run."""
    try:
        if db.exec(select(WhatsAppContact.id).limit(1)).first() is not None:
            return False
        return (db.exec(select(WhatsAppRecipient.id).limit(1)).first() is not None
                or db.exec(select(VendorWhatsAppNumber.id).limit(1)).first() is not None)
    except Exception:  # noqa: BLE001  (an old table missing)
        db.rollback()
        return False


# ── Test sends ─────────────────────────────────────────────────────────
def sample_parameters(alert_type: str, owner_name: str) -> list[str]:
    from app.services import shared_lead_alerts, vendor_alerts

    if alert_type == AlertType.UPLOAD_SUMMARY:
        return shared_lead_alerts.sample_parameters("upload_summary", owner_name)
    if alert_type == AlertType.STORE_VISIT:
        return shared_lead_alerts.sample_parameters("visit", owner_name)
    return vendor_alerts.sample_parameters("lead" if alert_type == AlertType.VENDOR_LEAD else "bulk", owner_name)


def send_test(db: Session, contact: WhatsAppContact, alert_type: str, actor_user_id: int, client=None):
    """A sample of this alert's template to one contact, sent now: works while the template is off, the
    contact paused or WHATSAPP_ALERTS_ENABLED false. ValueError when the template has no id."""
    from app.services import whatsapp_alerts

    t = template(db, alert_type)
    if not t.template_id:
        raise ValueError(f"The {alert_type} template has no KwikEngage template id")
    if owner_of(contact) == DHRUVA_OWNER:
        owner = DHRUVA_NAME
    else:
        owner = vendor_names(db).get(contact.vendor_id, "Test vendor") if contact.vendor_id else "Test vendor"
    return whatsapp_alerts.send_now(db, contact, t.template_id, sample_parameters(alert_type, owner), actor_user_id,
                                    client=client, recipient_type=recipient_type(contact),
                                    vendor_id=contact.vendor_id, language=t.language)
