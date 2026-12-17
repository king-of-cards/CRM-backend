"""CRM details for leads from every source (the sidecar), and vendor assignment.

A KOC -> Vendors lead (spin, whatsapp, wedding, wedding_planner) can have SEVERAL vendors
(vendor_set), each working its own copy of the CRM details (crm_lead_meta.copy_vendor_id): Update,
quoted amount / date, conversion amount, follow-up date, notes and the hot flag (crm_hot_leads.vendor_id).

Who has a lead (vendor_set):
  0. "Unassigned" (auto_assign = False on the vendor-less row): nobody.
  1. main vendor(s): the manual ones (crm_lead_assignments "added"; legacy: crm_lead_meta.vendor_id
     on the vendor-less row) if any, otherwise the main automatic vendor:
       sheet     – the sheet's "leads shared" column names a vendor
       branch    – spin leads: the lead's branch (store) vendor: the branch vendor rule whose dates
                   contain the lead's received date (crm_branch_vendor_rules), else the vendor set on
                   the branch (or its area rules)
       suggested – the vendors' area rules (pincode / city), see Vendor
     spin only – the service condition: the automatic vendor is kept only when the lead's Other
     wedding services name one of the vendor's keywords (crm_vendor_service_conditions, edited by admins;
     app/services/assignment_rules.py); otherwise the lead gets no automatic vendor (no falling through
     to the next rule). Manual vendors are never checked.
  2. spin only – plus every partner rule that matches (crm_partner_rules: keyword in the Other wedding
     services, received date in the rule's dates; e.g. Kraftyz for "Wedding Gifts & Return Gifts") –
     "partner"; never replacing anyone
  3. minus the vendors removed by hand (crm_lead_assignments "removed": removing sticks).
Only active vendors come from rules; a vendor added by hand that was later deactivated keeps its name.

Each lead row sent to the frontend gets a "crm" object (attach) with the overall view and one entry
per vendor ("vendors"); for_viewer() turns it into the vendor's own copy for vendor logins:
  {
    "lead_key": "...",
    "vendor": {"id": 2, "name": "Phodeo"} | None,          # the first vendor
    "vendor_source": "manual" | "sheet" | "branch" | "suggested" | "partner" | None,
    "vendors": [{"vendor", "vendor_source", "update_status", "quoted_amount", "quoted_date",
                 "conversion_amount", "payout_percent", "payout_amount", "follow_up_date", "notes", "updated_at", "updated_by_name", "is_hot"}],
    "suggested_vendor": {...} | None,     # what the area rules say (spin: None when that vendor's
                                          # service condition rejects the lead); a hint, NOT an assignment
    "unassigned_reason": {"code", "vendor": {...} | None} | None,   # spin only: Automatic, no vendors: why
                                          # (Book.unassigned_reason); None otherwise and for vendor logins
    "update_status", "quoted_date", "quoted_amount", "conversion_amount", "follow_up_date", "notes",
    "updated_at", "updated_by_name", "is_hot", "auto_assign"      # overall (see merge_copies)
  }
"""
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlmodel import Session, select

from app.models.lead_meta import LeadMeta
from app.models.vendor import Vendor

SOURCES = ("spin", "whatsapp", "wedding", "wedding_planner")
# Sources whose leads are never assigned to a vendor (no rules, no default vendor)
UNASSIGNED_SOURCES = ("koc_to_dhruva",)
# Sources whose gift leads go to the gifts vendor (the settings fallback of the partner rules)
GIFT_SOURCES = ("spin",)


def gift_vendor_name() -> str | None:
    """The vendor spin gift leads go to while crm_partner_rules has no rows (WEDDING_GIFTS_VENDOR_NAME,
    read on every call), or None."""
    from app.core.config import settings

    return (settings.WEDDING_GIFTS_VENDOR_NAME or "").strip() or None

# The three partners and the areas they cover. Created once if the vendors table is empty;
# after that, edit them on the Vendors page.
DEFAULT_VENDORS = [
    {
        "name": "RJ",
        "coverage": "Chamrajpet (Bangalore)",
        "areas": ["chamrajpet", "chamarajpet", "chamraj pet", "chamaraj pet"],
        "pincodes": ["560018"],
        "pincode_prefixes": [],
        "is_fallback": False,
        "priority": 10,
    },
    {
        "name": "Phodeo",
        "coverage": "All Bangalore stores except Chamrajpet",
        "areas": ["bangalore", "bengaluru", "banglore", "bangaluru", "blr"],
        "pincodes": [],
        "pincode_prefixes": ["560"],
        "is_fallback": False,
        "priority": 20,
    },
    {
        "name": "OHP",
        "coverage": "All stores outside Bangalore",
        "areas": [],
        "pincodes": [],
        "pincode_prefixes": [],
        "is_fallback": True,
        "priority": 100,
    },
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def seed_vendors(session: Session) -> None:
    if session.exec(select(Vendor).limit(1)).first():
        return
    now = _now()
    for v in DEFAULT_VENDORS:
        session.add(Vendor(**v, created_at=now, updated_at=now))
    session.commit()


def vendors_by_id(session: Session) -> dict[int, Vendor]:
    """Every vendor (inactive ones too): a lead manually assigned to a vendor that was made
    inactive keeps showing that vendor's name. Automatic rules only ever use active_vendors."""
    return {v.id: v for v in session.exec(select(Vendor))}


def active_vendors(session: Session) -> list[Vendor]:
    return list(session.exec(select(Vendor).where(Vendor.is_active == True).order_by(Vendor.priority, Vendor.id)))  # noqa: E712


VENDOR_CACHE_SECONDS = 30       # as the access cache; cleared with every "vendors" cache clear


def vendor_snapshot(session: Session) -> tuple[list[Vendor], dict[int, Vendor]]:
    """(active_vendors, vendors_by_id) for read paths (Book: lists, visibility, dashboards), from one
    query, cached briefly as detached copies (never added to a session). Vendor and branch changes
    clear it (response_cache.clear("vendors")); writes that check a vendor read the database."""
    from app.core import data_version, request_memo, response_cache

    def build():
        rows = [Vendor(**v.model_dump()) for v in session.exec(select(Vendor))]
        active = sorted((v for v in rows if v.is_active), key=lambda v: (v.priority, v.id))
        return active, {v.id: v for v in rows}

    if request_memo.active():                 # GET requests: kept until crm_vendors changes
        return response_cache.get_versioned(("vendors", "snapshot", "versioned"),
                                            lambda: data_version.version(session, (data_version.VENDORS,)), build)
    return response_cache.get(("vendors", "snapshot"), build, fresh=VENDOR_CACHE_SECONDS, stale=VENDOR_CACHE_SECONDS)


# ── Area rules ─────────────────────────────────────────────────────────
_PINCODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def _norm_text(text: str) -> str:
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


def suggest_vendor(vendors: list[Vendor], location: str | None, pincode: str | None = None) -> Vendor | None:
    """First vendor (by priority) whose pincodes, pincode prefixes or area words match.
    The fallback vendor only applies when the lead has some location at all."""
    location = (location or "").strip()
    pins = set(_PINCODE.findall(f"{pincode or ''} {location}"))
    text = _norm_text(location) if location else ""
    if not pins and not text.strip():
        return None
    fallback = None
    for v in vendors:
        if v.is_fallback:
            fallback = fallback or v
            continue
        if pins & set(v.pincodes or []):
            return v
        if any(p.startswith(prefix) for p in pins for prefix in (v.pincode_prefixes or []) if prefix):
            return v
        if text and any(_norm_text(area) in text for area in (v.areas or []) if area.strip()):
            return v
    return fallback


def vendor_by_name(vendors: list[Vendor], name: str | None) -> Vendor | None:
    """Match the sheet's 'leads shared' text ('OHP', 'phodeo ') to a vendor."""
    if not name:
        return None
    key = name.strip().lower()
    return next((v for v in vendors if v.name.lower() == key), None)


# ── Attaching CRM details to lead rows ─────────────────────────────────
def _vendor_out(v: Vendor | None) -> dict | None:
    return {"id": v.id, "name": v.name} if v else None


def _iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def meta_out(
    meta: LeadMeta | None,
    lead_key: str,
    vendors_by_id: dict[int, Vendor],
    sheet_vendor: Vendor | None,
    suggested: Vendor | None,
    branch_vendor: Vendor | None = None,
    default_vendor: Vendor | None = None,
    names: dict[int, str] | None = None,
) -> dict:
    """One CRM row as a crm object (single-row sections such as koc_to_dhruva)."""
    vendor = sheet_vendor or branch_vendor or suggested or default_vendor
    return {
        "lead_key": lead_key,
        "vendor": _vendor_out(vendor),
        "vendor_source": None,
        "suggested_vendor": _vendor_out(suggested),
        **_copy_fields(meta, names),
        "auto_assign": meta.auto_assign is not False if meta else True,
    }


def _copy_fields(meta: LeadMeta | None, names: dict[int, str] | None) -> dict:
    return {
        "update_status": meta.update_status if meta else None,
        "quoted_date": meta.quoted_date.isoformat() if meta and meta.quoted_date else None,
        "follow_up_date": meta.follow_up_date.isoformat() if meta and meta.follow_up_date else None,
        "quoted_amount": meta.quoted_amount if meta else None,
        "conversion_amount": meta.conversion_amount if meta else None,
        # Payout (commission): the % as a number (10, 7.5) and the rupees it works out to
        "payout_percent": float(meta.payout_percent) if meta and meta.payout_percent is not None else None,
        "payout_amount": meta.payout_amount if meta else None,
        "notes": meta.notes if meta else None,
        "updated_at": _iso(meta.updated_at) if meta else None,
        "updated_by_name": (names.get(meta.updated_by) if names is not None and meta and meta.updated_by is not None
                            else None),                    # who last saved the CRM details ("Deleted user")
    }


def assigned_label(crm: dict | None) -> str:
    """The "Assigned to" text on the list screens and exports: every vendor, "Phodeo · auto" for a
    rule-based one (area rules, a partner such as Kraftyz), joined with ", "; or "Unassigned"."""
    entries = (crm or {}).get("vendors")
    if entries is None:                                   # a single-vendor crm object
        entries = [crm] if (crm or {}).get("vendor") else []
    labels = []
    for entry in entries:
        vendor = entry.get("vendor")
        if not vendor:
            continue
        auto = entry.get("vendor_source") in ("suggested", "partner")
        labels.append(f"{vendor['name']} · auto" if auto else vendor["name"])
    return ", ".join(labels) or "Unassigned"


# ── Partner rules: vendors that get a lead next to its main vendor ─────
@dataclass(frozen=True)
class LeadFacts:
    """What the rules look at, for one lead."""
    key: str
    location: str | None = None
    pincode: str | None = None
    sheet_vendor: str | None = None
    branch_vendor_id: int | None = None
    gift: bool = False
    received: datetime | None = None            # naive UTC: workflow created_at, or the upload's Created
    services: str | None = None                 # spin: the otherWeddingServices value ("A, B")
    branch_id: int | str | None = None          # spin: the lead's branch (the branch vendor rules)
    main_service: str | None = None             # spin: the main service (details "service", e.g. "Return Gifts")

    @property
    def rule_services(self) -> str | None:
        """What the partner rules and service conditions match: the main service and the Other wedding
        services together ("Main, A, B")."""
        return rule_services(self.main_service, self.services)


def rule_services(main: Any, other: Any) -> str | None:
    """A spin lead's main service and its Other wedding services as one value ("Main, A, B"): the main
    service first, left out when empty or already one of the others."""
    from app.api.v1.endpoints.spin_leads import split_services

    main_text = str(main).strip() if main is not None else ""
    other_text = None if other is None else str(other)
    if not main_text:
        return other_text
    if main_text.casefold() in {s.casefold() for s in split_services(other_text)}:
        return other_text
    return f"{main_text}, {other_text}" if other_text and other_text.strip() else main_text


# ── Service rule: which spin leads a vendor may get automatically ──────
# Sources whose automatic (sheet / branch / area) vendor must also offer one of the lead's services
SERVICE_RULE_SOURCES = ("spin",)


def vendor_services(vendor_name: str) -> list[str] | None:
    """The settings fallback (used while crm_vendor_service_conditions has no rows): the services
    (settings.SPIN_VENDOR_SERVICES, read on every call; names match any case) a vendor gets spin leads
    for automatically, or None: no condition (vendor not in the setting)."""
    from app.core.config import settings

    wanted = vendor_name.strip().casefold()
    for name, services in (settings.SPIN_VENDOR_SERVICES or {}).items():
        if name.strip().casefold() == wanted:
            return list(services or [])
    return None


def services_allow(vendor_name: str, services: str | None) -> bool:
    """True when the vendor may get a lead with these Other wedding services automatically: the vendor
    has no condition, or one of the lead's services contains one of its services as whole words
    (any case: "photography" matches "Photography & Videography"; "not interested" matches
    "Not Interested"). Gifts, decor, makeup… alone don't match."""
    allowed = vendor_services(vendor_name)
    if allowed is None:
        return True
    from app.services.assignment_rules import terms_allow

    return terms_allow(allowed, services)


def gifts_from_utc() -> datetime:
    """WEDDING_GIFTS_FROM (India time) as naive UTC (the partner rules' settings fallback)."""
    from datetime import timedelta

    from app.core.config import settings

    value = settings.WEDDING_GIFTS_FROM
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value - timedelta(hours=5, minutes=30)


def _naive_utc(value: Any) -> datetime | None:
    from app.api.v1.endpoints.spin_leads import to_naive_utc

    return to_naive_utc(value)


# ── Copies and assignments of a set of leads ──────────────────────────
class Book:
    """Everything the vendor sets and crm objects of one source's leads need, loaded at once:
    vendors, every CRM copy, the manual assignments, the hot flags and the editors' names."""

    def __init__(self, session: Session, source: str, keys: Iterable[str] | None = None):
        from app.crud.user import user_names
        from app.models.hot_lead import CrmHotLead
        from app.models.lead_assignment import LeadAssignment

        from app.services import assignment_rules

        self.source = source
        self.active, self.by_id = vendor_snapshot(session)
        # Partner rules and service conditions (spin): admins edit them (assignment_rules)
        self.rules = assignment_rules.rules(session) if source in assignment_rules.PARTNER_SOURCES else None
        wanted = None if keys is None else sorted({str(k) for k in keys})
        self.copies: dict[str, dict[int, LeadMeta]] = {}
        self.assigned: dict[str, list[LeadAssignment]] = {}
        self.hot: dict[str, dict[int, Any]] = {}
        if wanted == []:
            self.names = {}
            return
        from app.core import request_memo

        if wanted is not None and request_memo.active():
            # GET requests: these leads' rows from the source's rows kept in memory (_rows), instead
            # of one query per 500 leads and table (each lead's rows in the same order)
            keep = set(wanted)

            def only(model, order_by=None) -> list:
                return [r for r in _rows(session, model, source, None, order_by=order_by) if r.lead_key in keep]
            loads = [(only(LeadMeta), only(LeadAssignment, LeadAssignment.id), only(CrmHotLead))]
        else:
            loads = ((_rows(session, LeadMeta, source, chunk),
                      _rows(session, LeadAssignment, source, chunk, order_by=LeadAssignment.id),
                      _rows(session, CrmHotLead, source, chunk))
                     for chunk in ([None] if wanted is None else list(_chunks(wanted))))
        for metas, assignments, hots in loads:
            for m in metas:
                self.copies.setdefault(m.lead_key, {})[m.copy_vendor_id or 0] = m
            for a in assignments:
                self.assigned.setdefault(a.lead_key, []).append(a)
            for h in hots:
                self.hot.setdefault(h.lead_key, {})[h.vendor_id or 0] = h
        self.names = user_names(session, (m.updated_by for c in self.copies.values() for m in c.values()))

    def main_vendor(self, facts: LeadFacts) -> tuple[Vendor | None, str | None]:
        """The main automatic vendor: sheet, then branch, then the area rules (active vendors). Branch, spin:
        the branch vendor rule containing the lead's received date (assignment_rules), else the branch's
        own vendor (branch_vendor_id: crm_branches.vendor_id or its area rules)."""
        sheet = vendor_by_name(self.active, facts.sheet_vendor)
        if sheet:
            return sheet, "sheet"
        branch = self._branch_vendor(facts)
        if branch is not None and branch.is_active:
            return branch, "branch"
        suggested = suggest_vendor(self.active, facts.location, facts.pincode)
        return (suggested, "suggested") if suggested else (None, None)

    def _branch_vendor(self, facts: LeadFacts) -> Vendor | None:
        """The lead's branch vendor, active or not: spin, the branch vendor rule containing its received
        date (assignment_rules), else the branch's own vendor (branch_vendor_id)."""
        branch_vendor_id = facts.branch_vendor_id
        if self.rules is not None and facts.branch_id is not None:
            from app.services.assignment_rules import NO_RULE

            ruled = self.rules.branch_vendor_id(facts.branch_id, facts.received)
            if ruled is not NO_RULE:
                branch_vendor_id = ruled
        return self.by_id.get(branch_vendor_id) if branch_vendor_id is not None else None

    def unassigned_reason(self, facts: LeadFacts, vendors: list[tuple[Vendor, str]]) -> dict | None:
        """Why a spin lead in Automatic mode has no vendor (crm.unassigned_reason), or None: it has
        vendors, it is manual Unassigned, or the source has no assignment rules. In this order:
          vendor_removed   an admin removed the vendor a rule gave it (the main vendor, when its condition
                           takes the lead; else a partner)
          vendor_paused    the branch / area vendor's service condition is [] ("Pause automatic Spin leads")
          service_not_taken  the branch / area vendor's service condition doesn't name the lead's services
          vendor_inactive  the branch vendor is inactive and the area rules found nobody
          no_branch_vendor no branch vendor and no area rule (no location)"""
        if vendors or self.source not in SERVICE_RULE_SOURCES or self.rules is None:
            return None
        key = str(facts.key)
        base = self.copies.get(key, {}).get(0)
        if base is not None and base.auto_assign is False:
            return None
        rows = self.assigned.get(key, [])
        removed = {a.vendor_id for a in rows if a.state == "removed"}

        def reason(code: str, vendor: Vendor | None = None) -> dict:
            return {"code": code, "vendor": _vendor_out(vendor)}

        vendor, _ = self.main_vendor(facts)
        if vendor is not None and vendor.id in removed and self.allows(vendor, facts):
            return reason("vendor_removed", vendor)
        for partner in self.rules.partner_vendors(facts.rule_services, facts.received, self.active, self.by_id):
            if partner.id in removed:
                return reason("vendor_removed", partner)
        if vendor is not None:
            if not self.allows(vendor, facts):
                return reason("vendor_paused" if self.rules.paused(vendor) else "service_not_taken", vendor)
            return None                           # would have a vendor (cannot happen: vendors is empty)
        branch = self._branch_vendor(facts)
        if branch is not None and not branch.is_active:
            return reason("vendor_inactive", branch)
        return reason("no_branch_vendor")

    def allows(self, vendor: Vendor | None, facts: LeadFacts) -> bool:
        """May `vendor` get this lead automatically? Spin: its service condition (assignment_rules);
        other sources: always. The automatic vendor and the suggested vendor both pass through here."""
        if vendor is None:
            return False
        return self.source not in SERVICE_RULE_SOURCES or self.rules is None or self.rules.allows(vendor, facts.rule_services)

    def vendor_set(self, facts: LeadFacts) -> list[tuple[Vendor, str]]:
        """[(vendor, how)] for one lead (see the module docstring), in a stable order."""
        if self.source in UNASSIGNED_SOURCES:
            return []
        key = str(facts.key)
        base = self.copies.get(key, {}).get(0)
        if base is not None and base.auto_assign is False:
            return []                                     # "Unassigned": nobody
        rows = self.assigned.get(key, [])
        removed = {a.vendor_id for a in rows if a.state == "removed"}
        added = [self.by_id[a.vendor_id] for a in rows if a.state == "added" and a.vendor_id in self.by_id]
        if not rows and base is not None and base.vendor_id in self.by_id:
            added = [self.by_id[base.vendor_id]]          # legacy manual vendor (before the migration)
        out: list[tuple[Vendor, str]] = [(v, "manual") for v in added]
        if not out:
            vendor, how = self.main_vendor(facts)
            # Service condition: a spin lead whose services the automatic vendor doesn't take gets no
            # automatic vendor (no falling through to the next rule)
            if self.allows(vendor, facts):
                out.append((vendor, how))
        if self.rules is not None:                        # partner rules (spin)
            for vendor in self.rules.partner_vendors(facts.rule_services, facts.received, self.active, self.by_id):
                if all(v.id != vendor.id for v, _ in out):
                    out.append((vendor, "partner"))
        return [(v, how) for v, how in out if v.id not in removed]

    def copy(self, key: str, vendor_id: int) -> LeadMeta | None:
        return self.copies.get(str(key), {}).get(vendor_id)

    def is_hot(self, key: str, vendor_id: int) -> bool:
        return vendor_id in self.hot.get(str(key), {})

    def crm(self, facts: LeadFacts, vendors: list[tuple[Vendor, str]] | None = None) -> dict:
        """The full crm object of one lead (admins / view-only; for_viewer() for vendor logins).
        vendors: its vendor set when already known (single-lead answers)."""
        key = str(facts.key)
        if vendors is None:
            vendors = self.vendor_set(facts)
        base = self.copies.get(key, {}).get(0)
        entries = []
        for vendor, how in vendors:
            meta = self.copy(key, vendor.id)
            entries.append({"vendor": _vendor_out(vendor), "vendor_source": how, **_copy_fields(meta, self.names),
                            "is_hot": self.is_hot(key, vendor.id)})
        merged = merge_copies(list(self.copies.get(key, {}).values()))
        latest = max(self.copies.get(key, {}).values(), key=lambda m: _naive_utc(m.updated_at) or datetime.min,
                     default=None)
        merged["updated_by_name"] = (self.names.get(latest.updated_by) if latest is not None
                                     and latest.updated_by is not None else None)
        suggested = suggest_vendor(self.active, facts.location, facts.pincode) if self.source not in UNASSIGNED_SOURCES else None
        if suggested is not None and not self.allows(suggested, facts):
            suggested = None                      # spin: the area rules' vendor doesn't take these services
        hot = bool(self.hot.get(key))
        return {
            "lead_key": key,
            "vendor": entries[0]["vendor"] if entries else None,
            "vendor_source": entries[0]["vendor_source"] if entries else None,
            "vendors": entries,
            "suggested_vendor": _vendor_out(suggested),
            # spin only (the sources with service conditions); other sources don't have the key
            **({"unassigned_reason": self.unassigned_reason(facts, vendors)}
               if self.source in SERVICE_RULE_SOURCES else {}),
            **merged,
            "notes": base.notes if base else merged["notes"],
            "is_hot": hot,
            "auto_assign": base.auto_assign is not False if base else True,
        }


def _chunks(items: list[str], size: int = 500):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _where(query, model, source: str, keys: list[str] | None):
    query = query.where(model.source == source)
    return query if keys is None else query.where(model.lead_key.in_(keys))


def _rows(session: Session, model, source: str, keys: list[str] | None, order_by=None) -> list:
    """The model's rows of one source (keys: only these leads). Every row of a source (keys None) is
    loaded once per GET request (request_memo): the same query, so the same rows in the same order."""
    query = _where(select(model), model, source, keys)
    if order_by is not None:
        query = query.order_by(order_by)
    if keys is not None:
        return list(session.exec(query))
    from app.core import data_version, request_memo, response_cache

    if not request_memo.active():
        return list(session.exec(query))      # writes, scripts: straight from the database

    def every_source() -> list:
        # GET requests: the whole table in one query (every source at once, in id order, which is
        # also each source's own order), kept until the table changes; read-only
        from app.services.crm_spin_leads import detached_rows

        table = model.__tablename__
        return response_cache.get_versioned(
            ("access", "lead_crm._all_rows", table),
            lambda: data_version.version(session, (table,)),
            lambda: detached_rows(session, lambda own: own.exec(select(model).order_by(model.id))))

    def kept() -> list:
        all_rows = request_memo.get(("lead_crm._all_rows", model.__tablename__, session), every_source)
        return [r for r in all_rows if r.source == source]

    return request_memo.get(("lead_crm._rows", model.__tablename__, source, order_by is not None, session), kept)


# Overall Update of a lead with several copies: the furthest one (converted if any vendor converted)
STATUS_RANK = ("converted", "purchased_with_us", "interested", "will_call_back", "did_not_pick_call",
               "not_converted",
               "purchased_elsewhere", "not_interested")


def best_status(statuses: Iterable[str | None]) -> str | None:
    found = [s for s in statuses if s]
    if not found:
        return None
    return min(found, key=lambda s: STATUS_RANK.index(s) if s in STATUS_RANK else len(STATUS_RANK))


def merge_copies(copies: list[LeadMeta]) -> dict:
    """The overall CRM values of a lead from all its copies: the furthest Update (best_status), the
    quoted and conversion amounts summed, the latest quoted date, the earliest follow-up, the last
    change. Notes: the first copy's with notes."""
    def total(name):
        values = [getattr(m, name) for m in copies if getattr(m, name) is not None]
        return sum(values) if values else None

    quoted = [m.quoted_date for m in copies if m.quoted_date]
    follow = [m.follow_up_date for m in copies if m.follow_up_date]
    latest = max(copies, key=lambda m: _naive_utc(m.updated_at) or datetime.min, default=None)
    return {
        "update_status": best_status(m.update_status for m in copies),
        "quoted_date": max(quoted).isoformat() if quoted else None,
        "follow_up_date": min(follow).isoformat() if follow else None,
        "quoted_amount": total("quoted_amount"),
        "conversion_amount": total("conversion_amount"),
        # Payout: the copies' rupees summed; a single % only when one copy has one
        "payout_percent": (float(pct[0]) if len(pct := [m.payout_percent for m in copies
                                                        if m.payout_percent is not None]) == 1 else None),
        "payout_amount": total("payout_amount"),
        "notes": next((m.notes for m in copies if m.notes), None),
        "updated_at": _iso(latest.updated_at) if latest else None,
        "updated_by_name": None,
    }


class Record:
    """A lead's CRM values as one row (kpis.compute, filters, reminders): the overall view, or one
    vendor's copy."""

    def __init__(self, update_status=None, quoted_amount=None, conversion_amount=None, quoted_date=None,
                 follow_up_date=None, notes=None, payout_amount=None):
        self.update_status = update_status
        self.quoted_amount = quoted_amount
        self.conversion_amount = conversion_amount
        self.quoted_date = quoted_date
        self.follow_up_date = follow_up_date
        self.notes = notes
        self.payout_amount = payout_amount


def _record(copies: list[LeadMeta]) -> Record | None:
    if not copies:
        return None
    if len(copies) == 1:
        return copies[0]                                   # a LeadMeta has the same attributes
    from datetime import date as _date

    merged = merge_copies(copies)
    return Record(merged["update_status"], merged["quoted_amount"], merged["conversion_amount"],
                  _date.fromisoformat(merged["quoted_date"]) if merged["quoted_date"] else None,
                  _date.fromisoformat(merged["follow_up_date"]) if merged["follow_up_date"] else None,
                  merged["notes"], merged["payout_amount"])


def records(session: Session, source: str, vendor_id: int | None = None) -> dict[str, Any]:
    """{lead key: CRM values}: overall (every copy of the lead merged: merge_copies), or with
    vendor_id only that vendor's copy. A lead without CRM details is missing (= Pending)."""
    from app.core import request_memo

    if vendor_id is None:
        rows = _rows(session, LeadMeta, source, None)      # the same query as Book's (once per request)
    elif request_memo.active():                            # GET: the cached table, this vendor's copies
        rows = [m for m in _rows(session, LeadMeta, source, None) if m.copy_vendor_id == vendor_id]
    else:
        rows = session.exec(select(LeadMeta).where(LeadMeta.source == source,
                                                   LeadMeta.copy_vendor_id == vendor_id))
    by_key: dict[str, list[LeadMeta]] = {}
    for m in rows:
        by_key.setdefault(m.lead_key, []).append(m)
    return {k: _record(v) for k, v in by_key.items()}


def hot_keys(session: Session, source: str, vendor_id: int | None = None) -> set[str]:
    """Leads with a hot flag on any copy (vendor_id: on that vendor's copy). GET requests: from the
    whole table, kept until it changes (_rows)."""
    from app.core import request_memo
    from app.models.hot_lead import CrmHotLead

    if request_memo.active():
        return {h.lead_key for h in _rows(session, CrmHotLead, source, None)
                if vendor_id is None or h.vendor_id == vendor_id}
    query = select(CrmHotLead.lead_key).where(CrmHotLead.source == source)
    if vendor_id is not None:
        query = query.where(CrmHotLead.vendor_id == vendor_id)
    return set(session.exec(query).all())


def viewer_copy(viewer) -> int | None:
    """Whose copy a viewer reads: a vendor login its own (vendor id); everyone else the overall view (None)."""
    if viewer is None or getattr(viewer, "sees_all", True):
        return None
    return getattr(viewer, "vendor_id", None)


def for_viewer(item: dict, viewer) -> dict:
    """A list item (with its full crm object) as this viewer may see it: admins and view-only logins
    get everything; a vendor login gets only its own copy (no other vendors)."""
    if viewer_copy(viewer) is None or not item.get("crm"):
        return item
    crm = item["crm"]
    own = next((e for e in crm.get("vendors") or [] if (e.get("vendor") or {}).get("id") == viewer.vendor_id), None)
    if own is None:
        own = {"vendor": None, "vendor_source": None, **_copy_fields(None, None), "is_hot": False}
    item["crm"] = {"lead_key": crm["lead_key"], "vendor": own["vendor"], "vendor_source": own["vendor_source"],
                   "vendors": [own], "suggested_vendor": None,
                   **({"unassigned_reason": None} if "unassigned_reason" in crm else {}),
                   **{k: own[k] for k in ("update_status", "quoted_date", "follow_up_date", "quoted_amount",
                                          "conversion_amount", "payout_percent", "payout_amount", "notes", "updated_at", "updated_by_name", "is_hot")},
                   "auto_assign": crm.get("auto_assign", True)}
    item["is_hot"] = own["is_hot"]
    item["follow_up_date"] = own["follow_up_date"]
    item["hot_marked_by"] = item["hot_marked_at"] = None
    return item


def attach(
    session: Session,
    source: str,
    items: list[dict],
    key: Callable[[dict], Any],
    location: Callable[[dict], str | None],
    pincode: Callable[[dict], str | None] = lambda _: None,
    sheet_vendor: Callable[[dict], str | None] = lambda _: None,
    branch_vendor: Callable[[dict], int | None] = lambda _: None,
    gift: Callable[[dict], bool] | None = None,
    received: Callable[[dict], Any] | None = None,
    services: Callable[[dict], str | None] | None = None,
    branch_id: Callable[[dict], Any] | None = None,
    main_service: Callable[[dict], Any] | None = None,
) -> list[dict]:
    """Return copies of `items`, each with its full "crm" object (the overall view and one entry per
    vendor; see for_viewer). One query per table for the whole page."""
    book = Book(session, source, [str(key(i)) for i in items if key(i) is not None])
    out = []
    for item in items:
        k = key(item)
        copy = dict(item)
        if k is None:
            copy["crm"] = None
            copy["is_hot"] = False
        else:
            facts = LeadFacts(str(k), location(item), pincode(item), sheet_vendor(item), branch_vendor(item),
                              bool(gift(item)) if gift is not None else False,
                              _naive_utc(received(item)) if received is not None else None,
                              services(item) if services is not None else None,
                              branch_id(item) if branch_id is not None else None,
                              main_service(item) if main_service is not None else None)
            crm = book.crm(facts)
            marked = next(iter(book.hot.get(str(k), {}).values()), None)
            copy["follow_up_date"] = crm["follow_up_date"]
            copy["is_hot"] = crm["is_hot"]
            copy["hot_marked_by"] = marked.hot_marked_by if marked else None
            copy["hot_marked_at"] = _iso(marked.hot_marked_at) if marked else None
            copy["crm"] = crm
        out.append(copy)
    return out


def crm_for_key(session: Session, source: str, lead_key: str, entries: list[tuple[int, str]]) -> dict:
    """The full crm object of one lead whose vendors are known (access.vendor_entries)."""
    book = Book(session, source, [lead_key])
    vendors = [(book.by_id[vid], how) for vid, how in entries if vid in book.by_id]
    facts = LeadFacts(str(lead_key))
    if not vendors and source in SERVICE_RULE_SOURCES:
        # No vendor: the lead's row (branch, services, location), so unassigned_reason (and the suggestion)
        # are the same as in the list
        from app.services import access

        row = next((r for r in access._rows(session, source) if str(r[0]) == str(lead_key)), None)
        if row is not None:
            facts = facts_of(row)
    return book.crm(facts, vendors)


def facts_of(row: tuple) -> LeadFacts:
    """rows: (lead_key, location, pincode, sheet_vendor[, branch_vendor_id[, is_gift[, received[, services
    [, branch_id[, main_service]]]]]])."""
    return LeadFacts(str(row[0]), row[1], row[2], row[3], row[4] if len(row) > 4 else None,
                     bool(row[5]) if len(row) > 5 else False, _naive_utc(row[6]) if len(row) > 6 else None,
                     row[7] if len(row) > 7 else None, row[8] if len(row) > 8 else None,
                     row[9] if len(row) > 9 else None)


def vendor_sets(session: Session, source: str, rows: Iterable[tuple]) -> dict[str, list[tuple[Vendor, str]]]:
    """{lead key: [(vendor, how)]} for every lead (rows as in facts_of): visibility, filters, counts."""
    rows = list(rows)
    book = Book(session, source)
    return {str(row[0]): book.vendor_set(facts_of(row)) for row in rows}


def effective_vendor_counts(session: Session, source: str, rows: Iterable[tuple]) -> list[dict]:
    """One dict per (lead, vendor) with that vendor's copy (vendor statistics), and one per lead
    without a vendor ({"vendor": None, …})."""
    rows = list(rows)
    book = Book(session, source)
    out = []
    for row in rows:
        facts = facts_of(row)
        vendors = book.vendor_set(facts)
        if not vendors:
            out.append({"lead_key": facts.key, "vendor": None, "vendor_source": None,
                        **_copy_fields(book.copy(facts.key, 0), None)})
        for vendor, how in vendors:
            out.append({"lead_key": facts.key, "vendor": _vendor_out(vendor), "vendor_source": how,
                        **_copy_fields(book.copy(facts.key, vendor.id), None)})
    return out


# ── Writing assignments and copies ─────────────────────────────────────
def copy_row(session: Session, source: str, lead_key: str, vendor_id: int, create: bool = False) -> LeadMeta | None:
    """One copy of a lead's CRM details (vendor_id 0 = the vendor-less row); create: a new, unsaved one."""
    row = session.exec(select(LeadMeta).where(LeadMeta.source == source, LeadMeta.lead_key == str(lead_key),
                                              LeadMeta.copy_vendor_id == vendor_id)).first()
    if row is None and create:
        row = LeadMeta(source=source, lead_key=str(lead_key), copy_vendor_id=vendor_id, updated_at=_now())
    return row


def _assignment_rows(session: Session, source: str, lead_key: str) -> list:
    """The lead's manual choices; a legacy manual vendor (crm_lead_meta.vendor_id) becomes one."""
    from app.models.lead_assignment import LeadAssignment

    rows = list(session.exec(select(LeadAssignment).where(LeadAssignment.source == source,
                                                          LeadAssignment.lead_key == str(lead_key))
                             .order_by(LeadAssignment.id)))
    base = copy_row(session, source, lead_key, 0)
    if base is not None and base.vendor_id is not None:
        if not rows:
            row = LeadAssignment(source=source, lead_key=str(lead_key), vendor_id=base.vendor_id, state="added",
                                 updated_by=base.updated_by, updated_at=_now())
            session.add(row)
            rows = [row]
        base.vendor_id = None
        session.add(base)
    return rows


def _put(session: Session, rows: list, source: str, lead_key: str, vendor_id: int, state: str, user_id) -> None:
    from app.models.lead_assignment import LeadAssignment

    row = next((r for r in rows if r.vendor_id == vendor_id), None)
    if row is None:
        row = LeadAssignment(source=source, lead_key=str(lead_key), vendor_id=vendor_id, state=state,
                             updated_by=user_id, updated_at=_now())
        rows.append(row)
    row.state, row.updated_by, row.updated_at = state, user_id, _now()
    session.add(row)


def set_manual(session: Session, source: str, lead_key: str, vendor_ids: list[int], user_id: int | None,
               automatic: bool = True) -> None:
    """Replace the lead's manual choices (not committed): vendor_ids become its only manual vendors
    ([] = back to the rules); automatic False = "Unassigned" (nobody, not even a partner rule)."""
    for row in _assignment_rows(session, source, lead_key):
        session.delete(row)
    session.flush()
    rows: list = []
    for vendor_id in vendor_ids:
        _put(session, rows, source, lead_key, vendor_id, "added", user_id)
    base = copy_row(session, source, lead_key, 0, create=not automatic)
    if base is not None:
        base.auto_assign = automatic
        base.updated_at, base.updated_by = _now(), user_id
        session.add(base)


def add_vendor(session: Session, source: str, lead_key: str, vendor_id: int, entries: list[tuple[int, str]],
               user_id: int | None) -> None:
    """Give the lead to one more vendor (not committed). Its current main vendors are kept as manual
    ones (a manual vendor replaces the automatic one, so they are pinned first); an "Unassigned" lead
    becomes assigned again."""
    rows = _assignment_rows(session, source, lead_key)
    if not any(r.state == "added" for r in rows):
        for current, how in entries:
            if how != "partner":
                _put(session, rows, source, lead_key, current, "added", user_id)
    _put(session, rows, source, lead_key, vendor_id, "added", user_id)
    base = copy_row(session, source, lead_key, 0)
    if base is not None and base.auto_assign is False:
        base.auto_assign = True
        session.add(base)


def remove_vendor(session: Session, source: str, lead_key: str, vendor_id: int, entries: list[tuple[int, str]],
                  user_id: int | None) -> None:
    """Take the lead away from one vendor for good (not committed): no rule gives it back. The other
    vendors keep it (main automatic ones are pinned as manual, so they don't change either)."""
    rows = _assignment_rows(session, source, lead_key)
    if not any(r.state == "added" for r in rows):
        for current, how in entries:
            if how != "partner" and current != vendor_id:
                _put(session, rows, source, lead_key, current, "added", user_id)
    _put(session, rows, source, lead_key, vendor_id, "removed", user_id)


def payout_of(conversion_amount, payout_percent) -> int | None:
    """Payout in rupees: conversion amount x % / 100, rounded half up; None without both."""
    if not conversion_amount or payout_percent is None or payout_percent <= 0:
        return None
    from decimal import ROUND_HALF_UP, Decimal

    amount = Decimal(conversion_amount) * Decimal(str(payout_percent)) / Decimal(100)
    return int(amount.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def apply_payout(row) -> None:
    """Set row.payout_amount from its conversion amount and payout %. The server always works it out,
    so it stays right when a vendor changes the conversion amount, whatever the client sent."""
    row.payout_amount = payout_of(row.conversion_amount, row.payout_percent)
