"""WhatsApp alerts about leads shared WITH KOC (Vendor -> KOC and Dhruva -> KOC): the upload summary and
the store visit. Both go through the outbox, worker, retries and message log of
app/services/whatsapp_alerts.py; nothing is sent inside a request.

Templates and who gets them: app/services/whatsapp_contacts.py (the upload_summary and store_visit
template rows; contacts with those toggles on).

1. Upload summary (template upload_summary), queued by queue_upload_summary() after every
   Vendor -> KOC and Dhruva -> KOC upload (bulk save) and single add:
       {{1}} vendor name, or "Dhruva"
       {{2}} leads shared: every row submitted (1 for a single add)
       {{3}} already with KOC (not saved)
       {{4}} uploaded to the CRM (saved)
   Sent even when {{4}} is 0. A single add is summarised only when the lead was saved or is already with
   KOC (a 409 duplicate or a 422 sends nothing). To: the KOC contacts with the toggle on and, for
   Vendor -> KOC, that vendor's contacts with the toggle on (unless the vendor is paused); for Dhruva -> KOC,
   the Dhruva contacts with the toggle on (unless Dhruva is paused). No branch.

2. Store visit (template store_visit), found by scan_visits() inside the vendor alert scan
   (app/services/vendor_alerts.py, every VENDOR_ALERT_SCAN_SECONDS). Every spin workflow row with a phone
   is a visit. A visit alerts when it was created after go-live (the first scan stores it as the
   "store_visit" row of crm_vendor_alert_baselines; earlier visits never alert) and within the last
   VISIT_DAYS days, and its phone (last 10 digits) matches a Vendor -> KOC lead or one of a Dhruva -> KOC
   lead's phones shared BEFORE the visit (share date: created_at / sent_at):
       {{1}} vendor name, or "Dhruva"
       {{2}} "<lead name>, <phone>" (the shared lead's name), or just "<phone>" (10 digits)
       {{3}} the visit's branch name ("our store" if unknown)
       {{4}} the visit date (IST, e.g. "4 Dec 2026")
   Once per (visit, vendor or Dhruva, phone), through the ledger crm_store_visit_alerts (its unique key):
   a vendor that shared the same phone twice still gets one message. "Visited <branch> on <date>" is
   logged in the activity of every matching shared lead. To: the contacts with the toggle on whose
   branches include the visit's branch: Vendor -> KOC: the vendor's (unless paused) + KOC's; Dhruva -> KOC:
   Dhruva's (unless Dhruva is paused) + KOC's. vendor_off: the owner (vendor or Dhruva) paused, nobody else.

No parameter is ever empty. While WHATSAPP_ALERTS_ENABLED is false or the template is off / has no id,
nothing is queued: upload summaries are simply not sent; visits are recorded (alerts_off / no_template)
and never sent later (no backlog).
"""
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.config import settings
from app.models.dhruva import DhruvaLead, DhruvaPhone
from app.models.vendor import Vendor
from app.models.vendor_to_koc import VendorToKocLead
from app.models.whatsapp_alert import (
    AlertType, MessageKind, StoreVisitAlert, VendorAlertBaseline, VisitState, WhatsAppMessage,
)
from app.services import kwikengage, lead_activity, vendor_alerts, whatsapp_alerts, whatsapp_contacts
from app.services.periods import IST

logger = logging.getLogger(__name__)

FLOW_VTK, FLOW_DHRUVA = "vendor_to_koc", "dhruva"
DHRUVA_NAME = "Dhruva"
VISIT_SOURCE = "store_visit"          # its go-live row in crm_vendor_alert_baselines
VISIT_DAYS = 7                        # older visits never alert (e.g. after the server was down)
UNKNOWN_BRANCH = "our store"
ACTIVITY_ACTION = ACTIVITY_FIELD = "store_visit"
CHUNK = 1000


def _p(values) -> list[str]:
    return [kwikengage.clean_parameter(v) for v in values]


def last10(value) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-10:] if len(digits) >= 10 else None


def date_label(value: datetime) -> str:
    """A UTC time (naive = UTC) as the India date: "4 Dec 2026"."""
    aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    day = aware.astimezone(IST)
    return f"{day.day} {day:%b %Y}"


# ── Template parameters (the order of {{1}}, {{2}}, ... in the approved templates) ──
def upload_parameters(owner_name: str, total: int, already: int, added: int) -> list[str]:
    """{{1}} vendor (or "Dhruva") {{2}} leads shared {{3}} already with KOC {{4}} uploaded."""
    return _p((owner_name, total, already, added))


def visit_parameters(owner_name: str, lead_name: str | None, phone: str, branch: str | None,
                     visited_at: datetime) -> list[str]:
    """{{1}} vendor (or "Dhruva") {{2}} "<name>, <phone>" or "<phone>" {{3}} branch {{4}} visit date."""
    name = " ".join((lead_name or "").split())
    return _p((owner_name, f"{name}, {phone}" if name else phone, branch or UNKNOWN_BRANCH, date_label(visited_at)))


def sample_parameters(template: str, owner_name: str = "Test vendor") -> list[str]:
    if template == "visit":
        return visit_parameters(owner_name, "Test lead", "9999999999", "HSR Layout", whatsapp_alerts.utcnow())
    return upload_parameters(owner_name, 10, 3, 7)


# ── Recipients ─────────────────────────────────────────────────────────
def _messages(targets, now: datetime, **values) -> list[WhatsAppMessage]:
    """One outbox row per contact (recipient_type from the contact: admin = KOC, vendor)."""
    out = []
    for contact in targets:
        message = whatsapp_alerts.new_message(contact, now, recipient_type=whatsapp_contacts.recipient_type(contact),
                                              **values)
        message.parameters = list(values["parameters"])
        out.append(message)
    return out


# ── 1. Upload summary ──────────────────────────────────────────────────
def queue_upload_summary(db: Session, *, flow: str, vendor: Vendor | None, total: int, already: int, added: int,
                         actor_user_id: int | None) -> int:
    """Queue the summary of one upload or single add. Returns the messages queued (0 when alerts are
    disabled, the template id is not set or nobody is on the lists). Never raises: the leads are saved."""
    try:
        if not settings.WHATSAPP_ALERTS_ENABLED or total <= 0:
            return 0
        template = whatsapp_contacts.usable(db, AlertType.UPLOAD_SUMMARY)
        if template is None:
            logger.info("Upload summary not queued: its template is off or has no id")
            return 0
        vendor_id = vendor.id if flow == FLOW_VTK and vendor is not None else None
        owner = vendor.name if vendor_id is not None else DHRUVA_NAME
        targets = whatsapp_contacts.recipients(db, AlertType.UPLOAD_SUMMARY, vendor_id, dhruva=flow == FLOW_DHRUVA)
        if not targets:
            return 0
        messages = _messages(targets, whatsapp_alerts.utcnow(), kind=MessageKind.UPLOAD_SUMMARY,
                             template_id=template.template_id, language=template.language, source=flow,
                             vendor_id=vendor_id, lead_count=total,
                             actor_user_id=actor_user_id, parameters=upload_parameters(owner, total, already, added))
        db.add_all(messages)
        db.commit()
        return len(messages)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Could not queue the upload summary (%s)", flow)
        return 0


# ── 2. Store visits ────────────────────────────────────────────────────
@dataclass(frozen=True)
class Visit:
    id: str
    phone: str                 # last 10 digits
    at: datetime               # naive UTC
    branch_id: str | None


@dataclass(frozen=True)
class Shared:
    flow: str
    lead_id: int
    vendor_id: int | None      # None: Dhruva
    name: str | None
    shared_at: datetime        # naive UTC


def _workflow_visits(since: datetime) -> list[Visit] | None:
    """Every spin workflow row created after `since` (naive UTC) that has a phone. None when the
    workflow database can't be read (the next scan tries again: nothing is recorded)."""
    try:
        from sqlalchemy import select as sa_select

        from app.api.v1.endpoints import spin_leads as sl
        from app.db.session import read_connection, read_engine

        if read_engine is None:
            return None
        table = sl._get_table()
        created = sl._created_column(table)
        phone = next((c for c in table.columns if c.name.lower() == "phone"), None)
        if created is None or phone is None:
            return None
        pk = list(table.primary_key.columns)[0]
        _, branch = sl._branch_field(table, sl._get_json_fields(table, sl._required_filter(table)))
        exprs = [pk, phone, created] + ([branch] if branch is not None else [])
        out = []
        with read_connection() as conn:
            for r in conn.execute(sa_select(*exprs).where(created > since).order_by(created)):
                p, at = last10(r[1]), sl.to_naive_utc(r[2])
                if p and at is not None:
                    b = r[3] if len(r) > 3 else None
                    out.append(Visit(str(r[0]), p, at, None if b in (None, "") else str(b)))
        return out
    except Exception:  # noqa: BLE001
        logger.warning("Store visits: workflow database unavailable", exc_info=True)
        return None


def _naive(value: datetime | None) -> datetime | None:
    return vendor_alerts._naive(value)


def shared_leads(db: Session, phones: set[str]) -> dict[str, list[Shared]]:
    """{phone: [shared leads with that phone]}: Vendor -> KOC leads and Dhruva -> KOC leads (any of
    their phones)."""
    out: dict[str, list[Shared]] = defaultdict(list)
    plist = sorted(phones)
    for start in range(0, len(plist), CHUNK):
        part = plist[start:start + CHUNK]
        for lead in db.exec(select(VendorToKocLead).where(col(VendorToKocLead.phone).in_(part))):
            out[lead.phone].append(Shared(FLOW_VTK, lead.id, lead.vendor_id, lead.name, _naive(lead.created_at)))
        rows = db.exec(select(DhruvaPhone.phone, DhruvaLead).join(DhruvaLead, DhruvaLead.id == DhruvaPhone.lead_id)
                       .where(col(DhruvaPhone.phone).in_(part)))
        for p, lead in rows:
            out[p].append(Shared(FLOW_DHRUVA, lead.id, None, lead.name, _naive(lead.sent_at or lead.created_at)))
    return out


def go_live(db: Session) -> datetime | None:
    row = db.get(VendorAlertBaseline, VISIT_SOURCE)
    return _naive(row.started_at) if row is not None else None


def scan_visits(db: Session, now: datetime | None = None) -> dict[str, int]:
    """One pass (called from the vendor alert scan, under its lock). The first pass only stores go-live."""
    now = now or whatsapp_alerts.utcnow()
    started = go_live(db)
    if started is None:
        try:
            db.add(VendorAlertBaseline(source=VISIT_SOURCE, started_at=now, pairs=0))
            db.commit()
            logger.info("Store visit alerts start now; earlier visits never alert")
        except IntegrityError:
            db.rollback()
        return {"started": 1}
    since = max(started, _naive(now) - timedelta(days=VISIT_DAYS))
    visits = _workflow_visits(since)
    if not visits:
        return {}
    by_phone = shared_leads(db, {v.phone for v in visits})
    groups: list[tuple[Visit, str, list[Shared]]] = []     # (visit, owner key, its shared leads)
    for visit in visits:
        owners: dict[str, list[Shared]] = defaultdict(list)
        for s in by_phone.get(visit.phone, []):
            if s.shared_at is not None and s.shared_at < visit.at:
                owners[f"vendor:{s.vendor_id}" if s.flow == FLOW_VTK else FLOW_DHRUVA].append(s)
        groups += [(visit, key, leads) for key, leads in owners.items()]
    if not groups:
        return {}
    known = set()
    ids = sorted({v.id for v, _, _ in groups})
    for start in range(0, len(ids), CHUNK):
        known |= {tuple(r) for r in db.exec(select(StoreVisitAlert.visit_id, StoreVisitAlert.owner_key,
                                                   StoreVisitAlert.phone)
                                            .where(col(StoreVisitAlert.visit_id).in_(ids[start:start + CHUNK])))}
    groups = [g for g in groups if (g[0].id, g[1], g[0].phone) not in known]
    if not groups:
        return {}
    return _record(db, groups, now)


def _record(db: Session, groups, now: datetime) -> dict[str, int]:
    from app.services.branches import branches_by_id
    from app.services.stores import store_for

    branches = list(branches_by_id(db).values())
    vendors = {v.id: v for v in db.exec(select(Vendor))}
    counts: dict[str, int] = defaultdict(int)
    activity = []
    for visit, owner_key, leads in groups:
        flow = leads[0].flow
        vendor_id = leads[0].vendor_id
        store = store_for(visit.branch_id, branches) if visit.branch_id else None
        branch = (store or {}).get("name") or UNKNOWN_BRANCH
        owner = DHRUVA_NAME if flow == FLOW_DHRUVA else getattr(vendors.get(vendor_id), "name", None) or str(vendor_id)
        named = sorted((s for s in leads if (s.name or "").strip()), key=lambda s: s.shared_at, reverse=True)
        params = visit_parameters(owner, named[0].name if named else None, visit.phone, branch, visit.at)
        messages: list[WhatsAppMessage] = []
        template = whatsapp_contacts.usable(db, AlertType.STORE_VISIT)
        if not settings.WHATSAPP_ALERTS_ENABLED:
            state = VisitState.ALERTS_OFF
        elif template is None:
            state = VisitState.NO_TEMPLATE
        else:
            targets = whatsapp_contacts.recipients(db, AlertType.STORE_VISIT, vendor_id, visit.branch_id,
                                                   dhruva=flow == FLOW_DHRUVA)
            if targets:
                state = VisitState.ALERTED
                messages = _messages(targets, now, kind=MessageKind.STORE_VISIT,
                                     template_id=template.template_id, language=template.language, source=flow,
                                     vendor_id=vendor_id, lead_id=leads[0].lead_id, lead_key=visit.id,
                                     lead_count=len(leads), actor_user_id=None, parameters=params)
            elif (whatsapp_contacts.dhruva_paused(db) if flow == FLOW_DHRUVA
                  else whatsapp_contacts.is_paused(db, vendor_id)):   # nobody: the owner paused, no KOC contact
                state = VisitState.VENDOR_OFF
            else:
                state = VisitState.NO_NUMBERS
        if state == VisitState.NO_TEMPLATE:
            logger.info("Store visit alert not queued: its template is off or has no id")
        try:
            db.add_all(messages)
            db.flush()
            db.add(StoreVisitAlert(visit_id=visit.id, owner_key=owner_key, phone=visit.phone, flow=flow,
                                   vendor_id=vendor_id, lead_ids=sorted({s.lead_id for s in leads}),
                                   branch=branch[:150], visited_at=visit.at.replace(tzinfo=timezone.utc), state=state,
                                   message_id=messages[0].id if messages else None,
                                   message_count=len(messages), created_at=now))
            db.commit()
        except IntegrityError:                          # recorded by another process meanwhile
            db.rollback()
            continue
        counts[state] += 1
        counts["messages"] += len(messages)
        text = f"Visited {branch} on {date_label(visit.at)}"
        activity += [{"source": s.flow, "lead_key": str(s.lead_id), "action": ACTIVITY_ACTION,
                      "field": ACTIVITY_FIELD, "old": None, "new": text} for s in leads]
    if activity:
        lead_activity.log_actions(db, activity, actor_user_id=None, actor_name="System", actor_role="system")
    if counts:
        logger.info("Store visit alerts: %s", dict(counts))
    return dict(counts)


# ── Reading ────────────────────────────────────────────────────────────
def visit_out(row: StoreVisitAlert) -> dict:
    return {"id": row.id, "visit_id": row.visit_id, "flow": row.flow, "vendor_id": row.vendor_id,
            "phone": row.phone, "lead_ids": row.lead_ids, "branch": row.branch,
            "visited_at": whatsapp_alerts.iso(row.visited_at), "state": row.state, "message_id": row.message_id,
            "message_count": row.message_count, "created_at": whatsapp_alerts.iso(row.created_at)}
