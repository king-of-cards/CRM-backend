"""WhatsApp alerts when a KOC -> Vendors lead (spin, whatsapp, wedding, wedding_planner) is assigned to
a vendor. Who gets them and with which template: app/services/whatsapp_contacts.py.

Assignments are mostly computed live (branch / area / sheet / partner rules: lead_crm.vendor_sets), not
stored, so "newly assigned" is found by comparing them with a ledger, crm_vendor_lead_alerts: one row per
(lead, vendor) pair ever handled, with what happened (AlertState). Its unique key (source, lead_key,
vendor_id) is what makes "never alert twice" hold, also with several server processes.

  1. Go-live (per source). The first scan of a source records every pair that exists then as
     "baseline" and stores the time in crm_vendor_alert_baselines: nothing that exists at go-live alerts.
  2. Scan (every VENDOR_ALERT_SCAN_SECONDS, and after each scheduled sheet sync): every pair not in the
     ledger yet is new. Automatic ones alert only for a lead that arrived after go-live and within the
     last NEW_LEAD_DAYS days ("old_lead" otherwise), so a new rule giving a vendor old leads sends nothing.
  3. Right away, from the requests: an admin assigning a lead (PUT .../crm, POST .../vendors/{id}) or
     adding one: always alerts (unless that vendor was already alerted for the lead); an upload
     (import): the same 7-day / go-live rule as the scan.
  Grouping: per vendor and per scan / upload, and per contact: the vendor's contacts (unless it is paused)
  and the KOC contacts, each with the leads of its branches (spin leads have a branch; sheet leads have
  none and match every contact). One lead -> the vendor_lead template (the contact's vendor_lead toggle),
  several -> one summary (vendor_bulk template and toggle). Through the existing outbox, worker, retries
  and delivery tracking (app/services/whatsapp_alerts.py).

Both vendor templates off (crm_whatsapp_templates; before the row exists: VENDOR_ASSIGNMENT_ALERTS_ENABLED
and the .env ids) turns all of this off: the requests queue and record nothing, and the scan skips steps
1-2 (it still runs the store visit check of shared_lead_alerts). Turned on, a source that never started
starts at the next scan (go-live then). A source that had started before keeps its go-live: assignments
made while off are then new pairs, with the usual rules (automatic ones alert only for leads that arrived
in the last NEW_LEAD_DAYS days).

While WHATSAPP_ALERTS_ENABLED is false, the vendor is paused, nobody qualifies or the template needed is
off, new pairs are still recorded (alerts_off, vendor_off, no_numbers, no_template): handled, and never
sent later.

Arrived: spin = created_at (workflow row, or the CRM lead's "Received"); International / Wedding = the
sheet's submitted time (first seen when blank); planner = first seen. "Seen" (for go-live): spin =
created_at; sheets = first seen by the CRM.
"""
import logging
import threading
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterator

from sqlalchemy import text, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.config import settings
from app.models.vendor import Vendor
from app.models.whatsapp_alert import (
    AlertState, AlertType, MessageKind, VendorAlertBaseline, VendorLeadAlert, WhatsAppChangeLog, WhatsAppMessage,
)
from app.services import kwikengage, whatsapp_alerts, whatsapp_contacts

logger = logging.getLogger(__name__)

SOURCES = ("spin", "whatsapp", "wedding", "wedding_planner")          # access.KOC_VENDOR_SOURCES
SOURCE_LABELS = {"spin": "Spin", "whatsapp": "International", "wedding": "Wedding",
                 "wedding_planner": "Wedding planner"}
NEW_LEAD_DAYS = 7
DB_LOCK_NAME = "crm_vendor_alert_scan"
_lock = threading.Lock()


def utcnow() -> datetime:
    return whatsapp_alerts.utcnow()


def _naive(value: datetime | None) -> datetime | None:
    """UTC without tzinfo (MySQL / SQLite return naive UTC), so values compare."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if value is None or not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


# ── The change log (contacts, templates, vendor pauses) ────────────────
def log_change(db: Session, *, kind: str, action: str, actor, number_id: int | None = None,
               vendor_id: int | None = None, before: dict | None = None, after: dict | None = None) -> None:
    """Add one change log row (not committed: it is saved with the change itself)."""
    db.add(WhatsAppChangeLog(kind=kind, action=action, number_id=number_id, vendor_id=vendor_id,
                             before=before, after=after, actor_user_id=getattr(actor, "id", None),
                             actor_name=(getattr(actor, "name", None) or "system")[:100], created_at=utcnow()))


def log_out(row: WhatsAppChangeLog) -> dict:
    return {"id": row.id, "kind": row.kind, "action": row.action, "number_id": row.number_id,
            "vendor_id": row.vendor_id, "before": row.before, "after": row.after,
            "actor_user_id": row.actor_user_id, "actor_name": row.actor_name,
            "created_at": whatsapp_alerts.iso(row.created_at)}


# ── Template parameters (the order of {{1}}, {{2}}, ... in the approved templates) ──
def lead_parameters(vendor_name: str, lead: "LeadInfo", source: str, now: datetime | None = None) -> list[str]:
    """{{1}} vendor {{2}} lead name {{3}} phone {{4}} city {{5}} source {{6}} date (IST)."""
    return [kwikengage.clean_parameter(v) for v in (
        vendor_name, lead.name or lead.phone or "-", lead.phone or "-", lead.city or "-",
        SOURCE_LABELS.get(source, source), whatsapp_alerts.today_label(now))]


def bulk_parameters(vendor_name: str, per_source: dict[str, int], now: datetime | None = None) -> list[str]:
    """{{1}} date (IST) {{2}} vendor {{3}} number of leads {{4}} per source ("Spin 3, Wedding 1")."""
    summary = ", ".join(f"{SOURCE_LABELS.get(s, s)} {n}" for s, n in per_source.items())
    return [kwikengage.clean_parameter(v) for v in (
        whatsapp_alerts.today_label(now), vendor_name, sum(per_source.values()), summary)]


def sample_parameters(template: str, vendor_name: str) -> list[str]:
    if template == "lead":
        return lead_parameters(vendor_name, LeadInfo("test", "Test lead", "9999999999", "Bangalore"), "spin")
    return bulk_parameters(vendor_name, {"spin": 3, "wedding": 1})


# ── Leads: who they are and when they arrived ──────────────────────────
@dataclass
class LeadInfo:
    key: str
    name: str | None = None
    phone: str | None = None
    city: str | None = None
    arrived: datetime | None = None      # for the 7-day rule (naive UTC)
    seen: datetime | None = None         # for go-live (naive UTC)
    branch: str | None = None            # spin: the lead's branch (contacts' branch lists); sheets: none


def _workflow_details(keys: list[str]) -> dict[str, tuple]:
    """{workflow id: (name, phone)} from the spin workflow database ({} when it can't be read)."""
    ids = [int(k) for k in keys if str(k).isdigit()]
    if not ids:
        return {}
    try:
        from sqlalchemy import select as sa_select

        from app.api.v1.endpoints import spin_leads
        from app.db.session import read_connection, read_engine

        if read_engine is None:
            return {}
        table = spin_leads._get_table()
        pk = next(iter(table.primary_key.columns))
        name_col = next((c for c in table.columns if c.name.lower() in ("name", "lead_name", "customer_name")), None)
        phone_col = next((c for c in table.columns if c.name.lower() == "phone"), None)
        cols = [pk, name_col if name_col is not None else pk, phone_col if phone_col is not None else pk]
        out = {}
        with read_connection() as conn:
            for start in range(0, len(ids), 1000):
                for r in conn.execute(sa_select(*cols).where(pk.in_(ids[start:start + 1000]))):
                    out[str(r[0])] = (r[1] if name_col is not None else None, r[2] if phone_col is not None else None)
        return out
    except Exception:  # noqa: BLE001  (the alert still goes, with what the CRM knows)
        logger.warning("Vendor alerts: workflow lead details unavailable", exc_info=True)
        return {}


def lead_infos(db: Session, source: str, keys, rows: list[tuple] | None = None) -> dict[str, LeadInfo]:
    """Name, phone, city and arrival of each lead (rows: access._rows(db, source), when already read)."""
    keys = {str(k) for k in keys}
    if not keys:
        return {}
    if source == "spin":
        from app.services import crm_spin_leads

        rows = rows if rows is not None else _source_rows(db, source)
        out = {}
        for row in rows:
            key = str(row[0])
            if key in keys:
                received = _naive(row[6]) if len(row) > 6 else None
                branch = row[8] if len(row) > 8 and row[8] not in (None, "") else None
                out[key] = LeadInfo(key, city=row[1], arrived=received, seen=received,
                                    branch=None if branch is None else str(branch))
        crm = [k for k in out if not k.isdigit()]
        if crm:
            for lead in crm_spin_leads.active(db):
                if lead.lead_key in out:
                    info = out[lead.lead_key]
                    info.name, info.phone = lead.name, lead.phone
        details = _workflow_details([k for k in out if k.isdigit()])
        for key, (name, phone) in details.items():
            if key in out:
                out[key].name, out[key].phone = name, phone
        return out

    from app.models.wedding_lead import WeddingLead
    from app.models.wedding_plan import WeddingPlan
    from app.models.whatsapp_lead import WhatsAppLead

    model, key_col = {"whatsapp": (WhatsAppLead, WhatsAppLead.sheet_key), "wedding": (WeddingLead, WeddingLead.sheet_key),
                      "wedding_planner": (WeddingPlan, WeddingPlan.plan_id)}[source]
    out = {}
    key_list = sorted(keys)
    for start in range(0, len(key_list), 1000):
        for lead in db.exec(select(model).where(col(key_col).in_(key_list[start:start + 1000]))):
            key = str(getattr(lead, key_col.key))
            seen = _naive(lead.first_seen_at)
            if source == "whatsapp":
                city, name = lead.country, None
            elif source == "wedding":
                city, name = lead.city, lead.name
            else:
                city, name = lead.city or lead.home_city, lead.name
            arrived = _naive(getattr(lead, "submitted_at", None)) or seen
            out[key] = LeadInfo(key, name=name, phone=lead.phone, city=city, arrived=arrived, seen=seen)
    return out


def _source_rows(db: Session, source: str) -> list[tuple]:
    from app.services import access

    return access._rows(db, source)


def current_entries(db: Session, source: str, rows: list[tuple] | None = None) -> dict[str, list[tuple[int, str]]]:
    """{lead key: [(vendor id, how)]} read fresh (not the lists' cache)."""
    from app.services import lead_crm

    rows = rows if rows is not None else _source_rows(db, source)
    return {key: [(v.id, how) for v, how in vendors] for key, vendors in lead_crm.vendor_sets(db, source, rows).items()}


def _is_old(info: LeadInfo | None, go_live: datetime | None, now: datetime) -> bool:
    if info is None or info.arrived is None:
        return True                                       # unknown arrival: never alert automatically
    if info.arrived < _naive(now) - timedelta(days=NEW_LEAD_DAYS):
        return True
    return go_live is not None and (info.seen or info.arrived) < _naive(go_live)


# ── Deciding and queueing ──────────────────────────────────────────────
@dataclass
class Pair:
    source: str
    lead_key: str
    vendor_id: int
    how: str | None
    info: LeadInfo | None
    state: str | None = None
    messages: list = field(default_factory=list)       # the messages covering this pair (_queue)
    wanted: bool = False                               # a contact would get it, but its template is off

    @property
    def branch(self) -> str | None:
        return self.info.branch if self.info is not None else None


def _go_lives(db: Session) -> dict[str, datetime]:
    return {b.source: b.started_at for b in db.exec(select(VendorAlertBaseline))}


def _decide(db: Session, pairs: list[Pair], manual: bool, now: datetime) -> dict[int, list[Pair]]:
    """Old leads and alerts off get their state here; returns {vendor id: [the other pairs]} for _queue."""
    go_lives = _go_lives(db)
    to_send: dict[int, list[Pair]] = defaultdict(list)
    for pair in pairs:
        if not manual and _is_old(pair.info, go_lives.get(pair.source), now):
            pair.state = AlertState.OLD_LEAD
        elif not settings.WHATSAPP_ALERTS_ENABLED:
            pair.state = AlertState.ALERTS_OFF
        else:
            to_send[pair.vendor_id].append(pair)
    return to_send


def _message_values(name: str, pairs: list[Pair], now: datetime) -> dict:
    """kind, source, lead fields and parameters: per lead (one pair) or the summary (several)."""
    if len(pairs) == 1:
        pair = pairs[0]
        return {"kind": MessageKind.VENDOR_ASSIGNED, "source": pair.source, "lead_key": pair.lead_key,
                "lead_count": 1,
                "parameters": lead_parameters(name, pair.info or LeadInfo(pair.lead_key), pair.source, now)}
    per_source: dict[str, int] = {}
    for s in SOURCES:
        n = sum(p.source == s for p in pairs)
        if n:
            per_source[s] = n
    return {"kind": MessageKind.VENDOR_ASSIGNED_BULK, "lead_count": len(pairs),
            "source": next(iter(per_source)) if len(per_source) == 1 else "several",
            "parameters": bulk_parameters(name, per_source, now)}


def _queue(db: Session, vendor_id: int, pairs: list[Pair], actor_user_id: int | None, now: datetime) -> list[WhatsAppMessage]:
    """The messages for one vendor's new pairs (added, not committed). Each contact the alerts may go to
    (whatsapp_contacts.for_vendor: the vendor's own unless paused, then KOC's) gets the pairs of its
    branches: one -> per-lead (vendor_lead toggle and template), several -> the summary (vendor_bulk).
    Sets every pair's state: alerted (a message covers it), no_template (a contact wanted it but the
    template is off), vendor_off (the vendor is paused), else no_numbers."""
    vendor = db.get(Vendor, vendor_id)
    name = vendor.name if vendor is not None else str(vendor_id)
    templates = {a: whatsapp_contacts.usable(db, a) for a in (AlertType.VENDOR_LEAD, AlertType.VENDOR_BULK)}
    messages = []
    for contact in whatsapp_contacts.for_vendor(db, vendor_id):
        mine = [p for p in pairs if whatsapp_contacts.branch_ok(contact, p.branch)]
        if not mine:
            continue
        alert = AlertType.VENDOR_LEAD if len(mine) == 1 else AlertType.VENDOR_BULK
        if not whatsapp_contacts.toggle(contact, alert):
            continue
        template = templates[alert]
        if template is None:
            for p in mine:
                p.wanted = True
            continue
        values = _message_values(name, mine, now)
        message = whatsapp_alerts.new_message(contact, now, template_id=template.template_id,
                                              language=template.language,
                                              recipient_type=whatsapp_contacts.recipient_type(contact),
                                              vendor_id=vendor_id, actor_user_id=actor_user_id, **values)
        message.parameters = list(values["parameters"])
        messages.append(message)
        for p in mine:
            p.messages.append(message)
    paused = whatsapp_contacts.is_paused(db, vendor_id)
    for p in pairs:
        if p.messages:
            p.state = AlertState.ALERTED
        elif p.wanted:
            p.state = AlertState.NO_TEMPLATE
        elif paused:
            p.state = AlertState.VENDOR_OFF
        else:
            p.state = AlertState.NO_NUMBERS
    if any(p.state == AlertState.NO_TEMPLATE for p in pairs):
        logger.info("Vendor WhatsApp alert not queued for some contacts: the vendor_lead / vendor_bulk template is off")
    db.add_all(messages)
    return messages


def _save(db: Session, pairs: list[Pair], *, manual: bool, trigger: str, actor_user_id: int | None,
          now: datetime) -> dict[str, int]:
    """Decide, queue and record the pairs in one commit. Pairs already in the ledger are skipped
    (manual: one not alerted yet is alerted now). Returns counts per state."""
    if not pairs:
        return {}
    existing: dict[tuple, VendorLeadAlert] = {}
    by_source: dict[str, set[str]] = defaultdict(set)
    for p in pairs:
        by_source[p.source].add(p.lead_key)
    for source, keys in by_source.items():
        key_list = sorted(keys)
        for start in range(0, len(key_list), 1000):
            for row in db.exec(select(VendorLeadAlert).where(VendorLeadAlert.source == source,
                                                             col(VendorLeadAlert.lead_key).in_(key_list[start:start + 1000]))):
                existing[(row.source, row.lead_key, row.vendor_id)] = row
    seen: set[tuple] = set()
    fresh, upgrades = [], []
    for p in pairs:
        k = (p.source, p.lead_key, p.vendor_id)
        if k in seen:
            continue
        seen.add(k)
        row = existing.get(k)
        if row is None:
            fresh.append(p)
        elif manual and row.state != AlertState.ALERTED:
            upgrades.append((p, row))
    todo = fresh + [p for p, _ in upgrades]
    if not todo:
        return {}
    to_send = _decide(db, todo, manual, now)
    queued: dict[int, list[WhatsAppMessage]] = {}
    for vendor_id, vendor_pairs in to_send.items():
        queued[vendor_id] = _queue(db, vendor_id, vendor_pairs, actor_user_id, now)
    if any(queued.values()):
        db.flush()                                        # message ids

    def covering(p: Pair) -> tuple[int | None, int]:
        """The ledger's message_id (the first message covering the pair) and message_count."""
        return (p.messages[0].id, len(p.messages)) if p.messages else (None, 0)

    for p in fresh:
        message_id, count = covering(p)
        db.add(VendorLeadAlert(source=p.source, lead_key=p.lead_key, vendor_id=p.vendor_id, state=p.state, how=p.how,
                               trigger=trigger, message_id=message_id, message_count=count,
                               actor_user_id=actor_user_id, created_at=now, updated_at=now))
    for p, row in upgrades:
        message_id, count = covering(p)
        # Conditional, so a pair two requests alert at once is alerted by one of them only
        result = db.exec(update(VendorLeadAlert).where(VendorLeadAlert.id == row.id,
                                                       VendorLeadAlert.state != AlertState.ALERTED)
                         .values(state=p.state, how=p.how, trigger=trigger, message_id=message_id,
                                 message_count=count, actor_user_id=actor_user_id, updated_at=now))
        if result.rowcount != 1:
            raise IntegrityError("vendor lead alert changed meanwhile", None, Exception())
    db.commit()
    counts: dict[str, int] = defaultdict(int)
    for p in todo:
        counts[p.state] += 1
    counts["messages"] = sum(len(m) for m in queued.values())
    return dict(counts)


def _save_retrying(db: Session, make_pairs, **kwargs) -> dict[str, int]:
    """_save; when another process recorded one of the pairs meanwhile (unique key), start again once:
    the second time those pairs are skipped."""
    for attempt in (1, 2):
        try:
            return _save(db, make_pairs(), **kwargs)
        except IntegrityError:
            db.rollback()
            if attempt == 2:
                logger.warning("Vendor alerts: pairs recorded by another process; skipped")
    return {}


# ── Entry points ───────────────────────────────────────────────────────
def assignment_alerts_on(db: Session) -> bool:
    """Vendor "new lead assigned" alerts at all: the vendor_lead or vendor_bulk template is on
    (whatsapp_contacts; before its row exists: VENDOR_ASSIGNMENT_ALERTS_ENABLED and the .env id).
    False when the templates can't be read: an alert problem must never fail an assignment."""
    try:
        return whatsapp_contacts.assignment_alerts_on(db)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Vendor alerts: the templates could not be read; treated as off")
        return False


def on_assigned(db: Session, source: str, assigned: dict[str, list[tuple[int, str | None]]], *, manual: bool,
                trigger: str, actor_user_id: int | None = None) -> dict[str, int]:
    """Leads just assigned in a request ({lead key: [(vendor id, how)]}). manual: an admin's own
    assignment, always alerted; otherwise (uploads) the 7-day / go-live rule. Never raises: an alert
    problem must not fail the assignment. Nothing while both vendor templates are off."""
    if source not in SOURCES or not any(assigned.values()) or not assignment_alerts_on(db):
        return {}
    try:
        now = utcnow()
        infos = lead_infos(db, source, [k for k, v in assigned.items() if v])

        def make():
            return [Pair(source, str(key), vid, how, infos.get(str(key)))
                    for key, entries in assigned.items() for vid, how in entries]

        counts = _save_retrying(db, make, manual=manual, trigger=trigger, actor_user_id=actor_user_id, now=now)
        if counts:
            logger.info("Vendor alerts (%s, %s): %s", trigger, source, counts)
        return counts
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Vendor alerts: could not record the %s assignment", trigger)
        return {}


def on_new_leads(db: Session, source: str, keys, *, trigger: str, actor_user_id: int | None = None,
                 manual: bool = False) -> dict[str, int]:
    """Leads just added or uploaded: their vendors now (automatic, manual or partner). Uploads: the
    7-day / go-live rule; manual (one lead added by an admin): always."""
    keys = {str(k) for k in keys}
    if source not in SOURCES or not keys or not assignment_alerts_on(db):
        return {}
    try:
        entries = current_entries(db, source)
    except Exception:  # noqa: BLE001
        logger.exception("Vendor alerts: could not read the vendors of the %s leads", trigger)
        return {}
    return on_assigned(db, source, {k: entries.get(k, []) for k in keys}, manual=manual, trigger=trigger,
                       actor_user_id=actor_user_id)


@contextmanager
def _db_lock(db: Session) -> Iterator[bool]:
    """MySQL: GET_LOCK on a connection of its own, so one process scans at a time. Others: True."""
    bind = db.get_bind()
    if bind.dialect.name != "mysql":
        yield True
        return
    with bind.connect() as conn:
        got = conn.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": DB_LOCK_NAME}).scalar()
        try:
            yield got == 1
        finally:
            if got == 1:
                conn.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": DB_LOCK_NAME})


def _baseline(db: Session, source: str, entries: dict, now: datetime) -> int:
    """First scan of a source: every pair now is "baseline"; go-live = now."""
    known = {(k, v) for k, v in db.exec(select(VendorLeadAlert.lead_key, VendorLeadAlert.vendor_id)
                                        .where(VendorLeadAlert.source == source))}
    rows = [VendorLeadAlert(source=source, lead_key=key, vendor_id=vid, state=AlertState.BASELINE, how=how,
                            trigger="baseline", created_at=now, updated_at=now)
            for key, pairs in entries.items() for vid, how in pairs if (key, vid) not in known]
    db.add(VendorAlertBaseline(source=source, started_at=now, pairs=len(rows)))
    db.add_all(rows)
    db.commit()
    logger.info("Vendor alerts: %s starts now; %d existing (lead, vendor) pairs never alert", source, len(rows))
    return len(rows)


def scan(db: Session) -> dict[str, dict]:
    """One scan of every source: pairs not in the ledger yet are new assignments (see the module
    docstring). All new pairs of one scan are grouped per vendor (one summary across sources).
    Skipped while another process scans."""
    if not _lock.acquire(blocking=False):
        return {}
    try:
        with _db_lock(db) as mine:
            if not mine:
                return {}
            return _scan(db)
    finally:
        _lock.release()


def _scan(db: Session) -> dict[str, dict]:
    now = utcnow()
    result: dict[str, dict] = {}
    started = {b.source for b in db.exec(select(VendorAlertBaseline))}
    new: list[Pair] = []
    # Both vendor templates off: no assignment is looked at (only the store visits below)
    for source in SOURCES if assignment_alerts_on(db) else ():
        # One source failing (e.g. crm_vendor_lead_alerts still in an older shape: its migration not
        # run) is logged and skipped: the other sources and the store visits below still run
        try:
            rows = _source_rows(db, source)
            entries = current_entries(db, source, rows)
            if source not in started:
                try:
                    result[source] = {AlertState.BASELINE: _baseline(db, source, entries, now)}
                except IntegrityError:                         # another process started it meanwhile
                    db.rollback()
                continue
            known = {(k, v) for k, v in db.exec(select(VendorLeadAlert.lead_key, VendorLeadAlert.vendor_id)
                                                .where(VendorLeadAlert.source == source))}
            pairs = [(key, vid, how) for key, vs in entries.items() for vid, how in vs if (key, vid) not in known]
            if not pairs:
                continue
            infos = lead_infos(db, source, {key for key, _, _ in pairs}, rows)
            new.extend(Pair(source, key, vid, how, infos.get(key)) for key, vid, how in pairs)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("Vendor alerts scan: %s failed (%s)", source, _schema_hint(db))
            result[source] = {"error": 1}
    if new:
        def make():
            return [Pair(p.source, p.lead_key, p.vendor_id, p.how, p.info) for p in new]

        try:
            result["new"] = _save_retrying(db, make, manual=False, trigger="scan", actor_user_id=None, now=now)
            logger.info("Vendor alerts scan: %s", result["new"])
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("Vendor alerts scan: saving new alerts failed (%s)", _schema_hint(db))
            result["new"] = {"error": 1}
    # Store visits of leads shared with KOC (app/services/shared_lead_alerts.py), under the same lock
    from app.services import shared_lead_alerts

    try:
        visits = shared_lead_alerts.scan_visits(db, now)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Store visit alerts: scan failed")
        visits = {}
    if visits:
        result["store_visit"] = visits
    return result


def _schema_hint(db: Session) -> str:
    """For the scan's error log: the alert tables still in an older shape, or "tables up to date"."""
    from app.core import schema_check

    try:
        bad = {name: schema_check.missing_columns(db.get_bind(), name)
               for name in ("crm_vendor_lead_alerts", "crm_whatsapp_messages")}
    except Exception:  # noqa: BLE001
        return "schema not checked"
    found = [f"{name} lacks {', '.join(cols)}: {schema_check.hint(name)}" for name, cols in bad.items() if cols]
    return "; ".join(found) or "tables up to date"


def run_scan() -> None:
    """One scan in its own session (the background loop and the sheet sync)."""
    from app.db.session import engine

    try:
        with Session(engine) as session:
            scan(session)
    except Exception:  # noqa: BLE001
        logger.exception("Vendor alerts scan crashed")


async def scan_loop() -> None:
    import asyncio

    seconds = settings.VENDOR_ALERT_SCAN_SECONDS
    if seconds <= 0:
        return
    await asyncio.sleep(20)  # let the server finish starting
    while True:
        await asyncio.to_thread(run_scan)
        await asyncio.sleep(seconds)


# ── Reading ────────────────────────────────────────────────────────────
def ledger_out(row: VendorLeadAlert) -> dict:
    return {"id": row.id, "source": row.source, "lead_key": row.lead_key, "vendor_id": row.vendor_id,
            "state": row.state, "how": row.how, "trigger": row.trigger, "message_id": row.message_id,
            "message_count": row.message_count, "actor_user_id": row.actor_user_id,
            "created_at": whatsapp_alerts.iso(row.created_at), "updated_at": whatsapp_alerts.iso(row.updated_at)}


def baselines(db: Session) -> dict[str, dict]:
    """Per source, when vendor alerts started (the store visit go-live is not one of them)."""
    return {b.source: {"started_at": whatsapp_alerts.iso(b.started_at), "pairs": b.pairs}
            for b in db.exec(select(VendorAlertBaseline)) if b.source in SOURCES}
