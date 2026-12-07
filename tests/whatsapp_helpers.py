"""Test helpers: WhatsApp contacts (crm_whatsapp_contacts) added straight to the database."""
from sqlmodel import Session

from app.models.whatsapp_alert import AlertType, WhatsAppContact
from app.services import whatsapp_alerts, whatsapp_contacts


def contact(name: str, phone: str, vendor_id: int | None = None, active: bool = True, branches=None,
            alerts: dict | None = None) -> WhatsAppContact:
    """A contact with the default toggles of its kind (KOC: upload summary + store visit; vendor: all four),
    changed by alerts. branches: None = all branches, else a list of branch ids."""
    now = whatsapp_alerts.utcnow()
    c = WhatsAppContact(name=name, phone_e164=phone, vendor_id=vendor_id, owner_key=whatsapp_contacts.owner_key(vendor_id),
                        all_branches=branches is None, branch_ids=[str(b) for b in branches or []], is_active=active,
                        created_at=now, updated_at=now)
    toggles = dict(whatsapp_contacts.DEFAULT_TOGGLES["koc" if vendor_id is None else "vendor"])
    toggles.update(alerts or {})
    for a in AlertType.ALL:
        whatsapp_contacts.set_toggle(c, a, toggles[a])
    return c


def add_contacts(engine, *contacts: WhatsAppContact) -> list[int]:
    with Session(engine) as s:
        s.add_all(contacts)
        s.commit()
        return [c.id for c in contacts]
