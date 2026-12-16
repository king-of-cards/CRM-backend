"""Spin partner rules and vendor service conditions, edited by admins in the CRM (tables in
app/models/assignment_rule.py). lead_crm.Book.vendor_set applies them; the API is
app/api/v1/endpoints/assignment_rules.py.

Partner rules (spin leads only): a lead goes, next to its main vendor, to every ACTIVE vendor with a rule
whose keyword is in the lead's Other wedding services (otherWeddingServices; any case, anywhere in the
text) and whose dates contain the lead's received date (workflow created_at, or the upload's Created):
active_from included, active_to excluded, active_to None = no end. A lead without a received date gets
no partner. Manual additions and removals still win (lead_crm.vendor_set).

Service conditions (spin leads only): a vendor with an active condition gets a spin lead AUTOMATICALLY
(branch / area rules) only when one of the lead's services contains one of its keywords as whole words
(any case; lead_crm._norm_text); [] = never automatically. No row, or an inactive one: no condition.
Manual assignments are never checked.

Branch vendor rules (spin leads only; crm_branch_vendor_rules): the branch vendor of a spin lead is the
vendor of its branch's rule whose dates contain the lead's received date (active_from included, None =
from the beginning; active_to excluded, None = no end). One rule per branch at any time (overlaps: 409),
so a change from a date (e.g. HSR Layout: Phodeo until 5 Dec 2026 00:00 IST, OHP from then) never moves
leads received before it. No rule for the branch and date, or no received date: the branch's own vendor
(crm_branches.vendor_id), else the area rules, as before. The rule's vendor is then the main automatic
vendor (lead_crm.Book.main_vendor), so the service condition still applies. Changing a branch's vendor on
the Branches page ends the rule in force now and starts one from now (set_branch_vendor_now).

Fallback: while crm_partner_rules has no rows at all, the old gift setting applies (WEDDING_GIFTS_VENDOR_NAME
for "Wedding Gifts & Return Gifts" from WEDDING_GIFTS_FROM); while crm_vendor_service_conditions has no rows
at all, SPIN_VENDOR_SERVICES applies (vendors by name). The first change to an empty table first copies
its fallback into rows (logged, "copied_from_settings"), so that change alters only what it names. Ended
rules and removed conditions keep their rows, so the fallback never comes back once the tables are used.

Every change is logged in crm_assignment_rule_log and applies at once: the caches that hold vendor sets
are cleared here, and the tables are data-versioned (app/core/data_version.py), so other server
processes see a change within DATA_VERSION_REUSE_SECONDS.
"""
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, col, func, select

from app.models.assignment_rule import AssignmentRuleLog, BranchVendorRule, CrmPartnerRule, VendorServiceCondition
from app.models.branch import Branch
from app.models.vendor import Vendor

IST = timezone(timedelta(hours=5, minutes=30))
PARTNER_SOURCES = ("spin",)               # sources whose leads partner rules apply to
CACHE_SECONDS = 30                        # as lead_crm.VENDOR_CACHE_SECONDS; cleared on every change
KIND_RULE, KIND_CONDITION, KIND_BRANCH = "partner_rule", "service_condition", "branch_vendor"
NO_RULE = object()                        # Rules.branch_vendor_id: no branch rule covers the lead


class RuleError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code, self.message = status_code, message


# ── Times ──────────────────────────────────────────────────────────────
def now_utc() -> datetime:
    """Aware UTC, whole seconds (what the models take; MySQL stores it as naive UTC)."""
    return datetime.now(timezone.utc).replace(microsecond=0)


def to_utc(value: datetime | None) -> datetime | None:
    """An India-time value (naive = India time; an offset is respected) -> aware UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=IST)
    return value.astimezone(timezone.utc)


def to_ist(value: datetime | None) -> str | None:
    """UTC (naive = UTC) -> ISO India time ("2026-11-21T00:00:00+05:30")."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).isoformat()


def norm_keyword(text: str) -> str:
    """For comparing keywords (overlaps): any case, spaces collapsed."""
    return " ".join(str(text or "").split()).casefold()


# ── What lead_crm reads ────────────────────────────────────────────────
@dataclass(frozen=True)
class Rules:
    """The rules one Book applies. partners: [(keyword casefolded, vendor id or None, vendor name or None,
    from, to)] (naive UTC); vendor name only for the settings fallback. conditions: {vendor id: keywords}
    of the active conditions, or None = the settings fallback (SPIN_VENDOR_SERVICES, by vendor name)."""
    partners: tuple[tuple, ...]
    conditions: dict[int, list[str]] | None
    # {branch id: ((vendor id, from or None, to or None), ...)} (naive UTC); a branch not here: no rule
    branches: dict[int, tuple[tuple, ...]] = field(default_factory=dict)

    def branch_vendor_id(self, branch_id, received: datetime | None):
        """The vendor id of the branch's rule containing `received`, or NO_RULE (no rule for the branch and
        date, or no received date: the caller keeps the branch's own vendor / the area rules)."""
        if received is None or branch_id is None:
            return NO_RULE
        try:
            spans = self.branches.get(int(branch_id))
        except (TypeError, ValueError):
            return NO_RULE
        for vendor_id, start, end in spans or ():
            if (start is None or received >= start) and (end is None or received < end):
                return vendor_id
        return NO_RULE

    def partner_vendors(self, services: str | None, received: datetime | None, active: list[Vendor],
                        by_id: dict[int, Vendor]) -> list[Vendor]:
        """The active vendors whose partner rules match (each once, in rule order)."""
        if received is None or not services:
            return []
        from app.services import lead_crm

        text = str(services).casefold()
        out: list[Vendor] = []
        for keyword, vendor_id, vendor_name, start, end in self.partners:
            if not keyword or keyword not in text or received < start or (end is not None and received >= end):
                continue
            if vendor_id is not None:
                vendor = by_id.get(vendor_id)
                vendor = vendor if vendor is not None and vendor.is_active else None
            else:
                vendor = lead_crm.vendor_by_name(active, vendor_name)
            if vendor is not None and all(v.id != vendor.id for v in out):
                out.append(vendor)
        return out

    def allows(self, vendor: Vendor, services: str | None) -> bool:
        """May this vendor get the lead automatically (service condition)?"""
        from app.services import lead_crm

        if self.conditions is None:
            return lead_crm.services_allow(vendor.name, services)
        if vendor.id not in self.conditions:
            return True
        return terms_allow(self.conditions[vendor.id], services)

    def paused(self, vendor: Vendor) -> bool:
        """Its service condition is [] ("Pause automatic Spin leads" in Lead rules): no spin lead
        automatically. No condition, or one with keywords: not paused."""
        from app.services import lead_crm

        if self.conditions is None:
            return lead_crm.vendor_services(vendor.name) == []
        return vendor.id in self.conditions and not [k for k in self.conditions[vendor.id] if str(k or "").strip()]


def terms_allow(terms: Iterable[str], services: str | None) -> bool:
    """One of the lead's services contains one of the terms as whole words (any case)."""
    from app.api.v1.endpoints.spin_leads import split_services
    from app.services.lead_crm import _norm_text

    parts = [_norm_text(p) for p in split_services(services)]
    wanted = [_norm_text(t) for t in terms if str(t or "").strip()]
    return any(t.strip() and t in p for p in parts for t in wanted)


def _table_rows(session: Session) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """(partner rules, conditions, branch vendor rules) as plain tuples; cached like the vendor snapshot."""
    from app.core import data_version, request_memo, response_cache

    def build():
        rules = [(r.id, r.keyword, r.vendor_id, r.active_from, r.active_to)
                 for r in session.exec(select(CrmPartnerRule).order_by(CrmPartnerRule.id))]
        conditions = [(c.vendor_id, list(c.keywords or []), c.is_active)
                      for c in session.exec(select(VendorServiceCondition))]
        branch_rules = [(r.branch_id, r.vendor_id, r.active_from, r.active_to)
                        for r in session.exec(select(BranchVendorRule).order_by(BranchVendorRule.id))]
        return rules, conditions, branch_rules

    if request_memo.active():                 # GET requests: kept until a table changes
        return response_cache.get_versioned(
            ("vendors", "assignment_rules", "versioned"),
            lambda: data_version.version(session, (data_version.PARTNER_RULES, data_version.SERVICE_CONDITIONS,
                                                   data_version.BRANCH_VENDOR_RULES)),
            build)
    return response_cache.get(("vendors", "assignment_rules"), build, fresh=CACHE_SECONDS, stale=CACHE_SECONDS)


def _naive(value: datetime | None) -> datetime | None:
    """-> naive UTC (lead received dates are naive UTC)."""
    if value is not None and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def rules(session: Session) -> Rules:
    """The rules in force: the tables, or the settings for a table without rows (read on every call)."""
    from app.services import lead_crm

    table_rules, table_conditions, table_branch_rules = _table_rows(session)
    branches: dict[int, list[tuple]] = {}
    for branch_id, vendor_id, start, end in table_branch_rules:
        branches.setdefault(branch_id, []).append((vendor_id, _naive(start), _naive(end)))
    if table_rules:
        partners = tuple((norm_keyword(k), vid, None, _naive(start), _naive(end))
                         for _, k, vid, start, end in table_rules)
    else:
        from app.api.v1.endpoints.spin_leads import GIFT_PHRASE

        name = lead_crm.gift_vendor_name()
        partners = ((norm_keyword(GIFT_PHRASE), None, name, _naive(lead_crm.gifts_from_utc()), None),) if name else ()
    conditions = ({vid: kws for vid, kws, on in table_conditions if on} if table_conditions else None)
    return Rules(partners, conditions, {b: tuple(spans) for b, spans in branches.items()})


# ── Changes (admins) ───────────────────────────────────────────────────
def _changed() -> None:
    """Vendor sets change: clear what holds them (as a vendor edit does)."""
    from app.api.v1.endpoints.vendors import _changed as vendors_changed

    vendors_changed()


def _active_vendor(db: Session, vendor_id: int) -> Vendor:
    vendor = db.get(Vendor, vendor_id)
    if vendor is None or not vendor.is_active:
        raise RuleError(422, "Choose an active vendor.")
    return vendor


def _aware(value: datetime | None) -> datetime | None:
    """-> aware UTC (SQLite / MySQL may give naive UTC back)."""
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _ended(rule: CrmPartnerRule, now: datetime) -> bool:
    """Can never apply again: its end has passed, or it ends before it starts (an upcoming rule ended)."""
    end = _aware(rule.active_to)
    return end is not None and end <= max(now, _aware(rule.active_from))


def rule_dict(rule: CrmPartnerRule, vendors: dict[int, Vendor] | None = None, now: datetime | None = None) -> dict:
    now = now or now_utc()
    status = "ended" if _ended(rule, now) else "upcoming" if _aware(rule.active_from) > now else "active"
    vendor = (vendors or {}).get(rule.vendor_id)
    return {"id": rule.id, "keyword": rule.keyword, "vendor_id": rule.vendor_id,
            "vendor_name": vendor.name if vendor else None, "vendor_is_active": bool(vendor and vendor.is_active),
            "active_from": to_ist(rule.active_from), "active_to": to_ist(rule.active_to), "status": status,
            "created_by": rule.created_by, "created_at": to_ist(rule.created_at), "updated_by": rule.updated_by,
            "updated_at": to_ist(rule.updated_at)}


def _snapshot(rule: CrmPartnerRule) -> dict:
    return {"keyword": rule.keyword, "vendor_id": rule.vendor_id, "active_from": to_ist(rule.active_from),
            "active_to": to_ist(rule.active_to)}


def _log(db: Session, user, kind: str, rule_id: int | None, vendor_id: int | None, action: str,
         before: dict | None, after: dict | None) -> None:
    db.add(AssignmentRuleLog(kind=kind, rule_id=rule_id, vendor_id=vendor_id, action=action, before=before,
                             after=after, actor_user_id=user.id, actor_name=user.name, created_at=now_utc()))


def _check(db: Session, keyword: str, vendor_id: int, start: datetime, end: datetime | None,
           exclude_id: int | None = None) -> None:
    if not norm_keyword(keyword):
        raise RuleError(422, "Keyword is required.")
    if len(keyword.strip()) > 200:
        raise RuleError(422, "Keyword is at most 200 characters.")
    if end is not None and end <= start:
        raise RuleError(422, "active_to must be after active_from.")
    for other in db.exec(select(CrmPartnerRule).where(CrmPartnerRule.vendor_id == vendor_id)):
        if other.id == exclude_id or norm_keyword(other.keyword) != norm_keyword(keyword):
            continue
        o_start, o_end = _aware(other.active_from), _aware(other.active_to)
        if (o_end is None or start < o_end) and (end is None or o_start < end):
            raise RuleError(409, f"Overlaps rule {other.id} for the same keyword and vendor "
                                 f"({to_ist(other.active_from)} – {to_ist(other.active_to) or 'no end'}).")


def _copy_rules_from_settings(db: Session, user) -> None:
    """crm_partner_rules has no rows: add the settings fallback rule (the gifts vendor) first, so adding
    another rule doesn't silently end it. Not committed."""
    if db.exec(select(func.count()).select_from(CrmPartnerRule)).one():
        return
    from app.api.v1.endpoints.spin_leads import GIFT_PHRASE
    from app.services import lead_crm

    active = list(db.exec(select(Vendor).where(Vendor.is_active == True)))  # noqa: E712
    vendor = lead_crm.vendor_by_name(active, lead_crm.gift_vendor_name())
    if vendor is None:
        return
    now = now_utc()
    rule = CrmPartnerRule(keyword=GIFT_PHRASE, vendor_id=vendor.id, active_from=_aware(lead_crm.gifts_from_utc()),
                          active_to=None, created_by=user.id, created_at=now, updated_by=user.id, updated_at=now)
    db.add(rule)
    db.flush()
    _log(db, user, KIND_RULE, rule.id, vendor.id, "created", None, {**_snapshot(rule), "copied_from_settings": True})


def create_rule(db: Session, user, keyword: str, vendor_id: int, active_from: datetime | None,
                active_to: datetime | None) -> CrmPartnerRule:
    _active_vendor(db, vendor_id)
    _copy_rules_from_settings(db, user)
    now = now_utc()
    start, end = to_utc(active_from) or now, to_utc(active_to)
    keyword = " ".join(str(keyword or "").split())
    try:
        _check(db, keyword, vendor_id, start, end)
    except RuleError:
        db.rollback()                         # drop the copied fallback rule too
        raise
    rule = CrmPartnerRule(keyword=keyword, vendor_id=vendor_id, active_from=start, active_to=end,
                          created_by=user.id, created_at=now, updated_by=user.id, updated_at=now)
    db.add(rule)
    db.flush()
    _log(db, user, KIND_RULE, rule.id, vendor_id, "created", None, _snapshot(rule))
    db.commit()
    db.refresh(rule)
    _changed()
    return rule


def update_rule(db: Session, user, rule_id: int, changes: dict) -> CrmPartnerRule:
    """changes: the fields sent (keyword, vendor_id, active_from, active_to; active_to None = no end)."""
    rule = db.get(CrmPartnerRule, rule_id)
    if rule is None:
        raise RuleError(404, "Rule not found.")
    before = _snapshot(rule)
    keyword = " ".join(str(changes.get("keyword", rule.keyword) or "").split())
    vendor_id = changes.get("vendor_id", rule.vendor_id)
    if "vendor_id" in changes:
        _active_vendor(db, vendor_id)
    start = to_utc(changes["active_from"]) if changes.get("active_from") is not None else _aware(rule.active_from)
    end = to_utc(changes["active_to"]) if "active_to" in changes else _aware(rule.active_to)
    _check(db, keyword, vendor_id, start, end, exclude_id=rule.id)
    rule.keyword, rule.vendor_id, rule.active_from, rule.active_to = keyword, vendor_id, start, end
    rule.updated_by, rule.updated_at = user.id, now_utc()
    db.add(rule)
    _log(db, user, KIND_RULE, rule.id, vendor_id, "updated", before, _snapshot(rule))
    db.commit()
    db.refresh(rule)
    _changed()
    return rule


def end_rule(db: Session, user, rule_id: int) -> CrmPartnerRule:
    """active_to = now (a rule that hasn't started yet: active_to = active_from, so it never applies).
    409 when it has already ended."""
    rule = db.get(CrmPartnerRule, rule_id)
    if rule is None:
        raise RuleError(404, "Rule not found.")
    now = now_utc()
    if _ended(rule, now):
        raise RuleError(409, "This rule has already ended.")
    before = _snapshot(rule)
    rule.active_to = max(now, _aware(rule.active_from))
    rule.updated_by, rule.updated_at = user.id, now
    db.add(rule)
    _log(db, user, KIND_RULE, rule.id, rule.vendor_id, "ended", before, _snapshot(rule))
    db.commit()
    db.refresh(rule)
    _changed()
    return rule


def list_rules(db: Session, vendor_id: int | None = None, status: str = "all") -> list[dict]:
    vendors = {v.id: v for v in db.exec(select(Vendor))}
    query = select(CrmPartnerRule).order_by(CrmPartnerRule.keyword, CrmPartnerRule.vendor_id, CrmPartnerRule.active_from)
    if vendor_id is not None:
        query = query.where(CrmPartnerRule.vendor_id == vendor_id)
    now = now_utc()
    out = [rule_dict(r, vendors, now) for r in db.exec(query)]
    return out if status == "all" else [r for r in out if r["status"] == status]


def _clean_keywords(keywords: list[str]) -> list[str]:
    out, seen = [], set()
    for k in keywords:
        text = " ".join(str(k or "").split())
        if not text:
            raise RuleError(422, "Keywords can't be empty.")
        if len(text) > 100:
            raise RuleError(422, "Each keyword is at most 100 characters.")
        if text.casefold() not in seen:
            seen.add(text.casefold())
            out.append(text)
    return out


def conditions_view(db: Session) -> list[dict]:
    """Every vendor with its service condition: keywords (None = no condition) and where it comes from:
    "table", "settings" (the fallback, while the table has no rows) or None."""
    from app.services import lead_crm

    vendors = list(db.exec(select(Vendor).order_by(Vendor.priority, Vendor.id)))
    rows = {c.vendor_id: c for c in db.exec(select(VendorServiceCondition))}
    out = []
    for v in vendors:
        row = rows.get(v.id)
        if rows:
            keywords = list(row.keywords or []) if row is not None and row.is_active else None
            origin = "table" if keywords is not None else None
        else:
            keywords = lead_crm.vendor_services(v.name)
            origin = "settings" if keywords is not None else None
        out.append({"vendor_id": v.id, "vendor_name": v.name, "vendor_is_active": v.is_active,
                    "keywords": keywords, "source": origin,
                    "updated_by": row.updated_by if row else None,
                    "updated_at": to_ist(row.updated_at) if row else None})
    return out


def _copy_conditions_from_settings(db: Session, user) -> None:
    """crm_vendor_service_conditions has no rows: add the settings fallback (SPIN_VENDOR_SERVICES) as rows
    first, so changing one vendor doesn't silently drop the others' conditions. Not committed."""
    if db.exec(select(func.count()).select_from(VendorServiceCondition)).one():
        return
    from app.services import lead_crm

    now = now_utc()
    for vendor in db.exec(select(Vendor).order_by(Vendor.id)).all():
        keywords = lead_crm.vendor_services(vendor.name)
        if keywords is None:
            continue
        row = VendorServiceCondition(vendor_id=vendor.id, keywords=list(keywords), is_active=True,
                                     created_by=user.id, created_at=now, updated_by=user.id, updated_at=now)
        db.add(row)
        db.flush()
        _log(db, user, KIND_CONDITION, row.id, vendor.id, "set", None,
             {"keywords": list(keywords), "copied_from_settings": True})


def set_condition(db: Session, user, vendor_id: int, keywords: list[str] | None, commit: bool = True) -> None:
    """keywords: the vendor's allowed keywords ([] = never automatically); None = remove the condition
    (the row is kept, inactive, so the settings fallback never comes back)."""
    if keywords is not None:
        _active_vendor(db, vendor_id)
        keywords = _clean_keywords(keywords)
    elif db.get(Vendor, vendor_id) is None:
        raise RuleError(422, "Unknown vendor.")
    _copy_conditions_from_settings(db, user)
    row = db.exec(select(VendorServiceCondition).where(VendorServiceCondition.vendor_id == vendor_id)).first()
    before = {"keywords": list(row.keywords or [])} if row is not None and row.is_active else None
    after = {"keywords": keywords} if keywords is not None else None
    if before == after:
        if commit:
            db.commit()                       # keeps a copied fallback, if any (the same rules)
        return
    now = now_utc()
    if row is None:
        row = VendorServiceCondition(vendor_id=vendor_id, keywords=keywords or [], is_active=keywords is not None,
                                     created_by=user.id, created_at=now, updated_by=user.id, updated_at=now)
    else:
        row.keywords = keywords if keywords is not None else list(row.keywords or [])
        row.is_active = keywords is not None
        row.updated_by, row.updated_at = user.id, now
    db.add(row)
    db.flush()
    _log(db, user, KIND_CONDITION, row.id, vendor_id, "set" if keywords is not None else "removed", before, after)
    if commit:
        db.commit()
        _changed()


def set_conditions(db: Session, user, items: list[tuple[int, list[str] | None]]) -> None:
    """Several vendors at once, in one transaction (nothing is saved when one is invalid)."""
    ids = [vid for vid, _ in items]
    if len(ids) != len(set(ids)):
        raise RuleError(422, "Each vendor at most once.")
    try:
        for vendor_id, keywords in items:
            set_condition(db, user, vendor_id, keywords, commit=False)
    except RuleError:
        db.rollback()
        raise
    db.commit()
    _changed()


# ── Branch vendor rules ────────────────────────────────────────────────
def _b_start(rule: BranchVendorRule) -> datetime | None:
    return _aware(rule.active_from)


def _branch_ended(rule: BranchVendorRule, now: datetime) -> bool:
    """Can never apply again: its end has passed (or it ends before it starts)."""
    end = _aware(rule.active_to)
    return end is not None and end <= max(now, _b_start(rule) or now)


def branch_rule_status(rule: BranchVendorRule, now: datetime) -> str:
    if _branch_ended(rule, now):
        return "ended"
    start = _b_start(rule)
    return "upcoming" if start is not None and start > now else "active"


def branch_rule_dict(rule: BranchVendorRule, vendors: dict[int, Vendor] | None = None,
                     branches: dict[int, Branch] | None = None, now: datetime | None = None) -> dict:
    now = now or now_utc()
    vendor = (vendors or {}).get(rule.vendor_id)
    branch = (branches or {}).get(rule.branch_id)
    return {"id": rule.id, "branch_id": rule.branch_id, "branch_name": branch.name if branch else None,
            "vendor_id": rule.vendor_id, "vendor_name": vendor.name if vendor else None,
            "vendor_is_active": bool(vendor and vendor.is_active),
            "active_from": to_ist(rule.active_from), "active_to": to_ist(rule.active_to),
            "status": branch_rule_status(rule, now),
            "created_by": rule.created_by, "created_at": to_ist(rule.created_at), "updated_by": rule.updated_by,
            "updated_at": to_ist(rule.updated_at)}


def _branch_snapshot(rule: BranchVendorRule) -> dict:
    return {"branch_id": rule.branch_id, "vendor_id": rule.vendor_id, "active_from": to_ist(rule.active_from),
            "active_to": to_ist(rule.active_to)}


def _branch_rules_of(db: Session, branch_id: int) -> list[BranchVendorRule]:
    rules = list(db.exec(select(BranchVendorRule).where(BranchVendorRule.branch_id == branch_id)))
    return sorted(rules, key=lambda r: (_b_start(r) is not None, _b_start(r) or datetime.min.replace(tzinfo=timezone.utc)))


def _check_branch(db: Session, branch_id: int, start: datetime | None, end: datetime | None,
                  exclude_id: int | None = None) -> None:
    if start is not None and end is not None and end <= start:
        raise RuleError(422, "active_to must be after active_from.")
    for other in _branch_rules_of(db, branch_id):
        if other.id == exclude_id:
            continue
        o_start, o_end = _b_start(other), _aware(other.active_to)
        if o_start is not None and o_end is not None and o_end <= o_start:
            continue                          # ended before it started: never applies
        if (o_end is None or start is None or start < o_end) and (end is None or o_start is None or o_start < end):
            raise RuleError(409, f"Overlaps rule {other.id} of this branch "
                                 f"({to_ist(other.active_from) or 'from the beginning'} – "
                                 f"{to_ist(other.active_to) or 'no end'}). End or change it first.")


def _known_branch(db: Session, branch_id: int) -> Branch:
    branch = db.get(Branch, branch_id)
    if branch is None:
        raise RuleError(422, "Unknown branch.")
    return branch


def _add_branch_rule(db: Session, user, branch_id: int, vendor_id: int, start: datetime | None,
                     end: datetime | None, now: datetime, extra: dict | None = None) -> BranchVendorRule:
    rule = BranchVendorRule(branch_id=branch_id, vendor_id=vendor_id, active_from=start, active_to=end,
                            created_by=user.id, created_at=now, updated_by=user.id, updated_at=now)
    db.add(rule)
    db.flush()
    _log(db, user, KIND_BRANCH, rule.id, vendor_id, "created", None, {**_branch_snapshot(rule), **(extra or {})})
    return rule


def _branches_changed() -> None:
    _changed()
    from app.services import branches

    branches.forget_cache()


def create_branch_rule(db: Session, user, branch_id: int, vendor_id: int, active_from: datetime | None,
                       active_to: datetime | None, from_beginning: bool = False) -> BranchVendorRule:
    """active_from None: now, unless from_beginning (then no start)."""
    _known_branch(db, branch_id)
    _active_vendor(db, vendor_id)
    now = now_utc()
    start = None if from_beginning else (to_utc(active_from) or now)
    end = to_utc(active_to)
    _check_branch(db, branch_id, start, end)
    rule = _add_branch_rule(db, user, branch_id, vendor_id, start, end, now)
    db.commit()
    db.refresh(rule)
    _branches_changed()
    return rule


def update_branch_rule(db: Session, user, rule_id: int, changes: dict) -> BranchVendorRule:
    """changes: the fields sent (vendor_id, active_from, active_to; active_from None = from the beginning,
    active_to None = no end)."""
    rule = db.get(BranchVendorRule, rule_id)
    if rule is None:
        raise RuleError(404, "Rule not found.")
    before = _branch_snapshot(rule)
    vendor_id = changes.get("vendor_id", rule.vendor_id)
    if "vendor_id" in changes:
        _active_vendor(db, vendor_id)
    start = to_utc(changes["active_from"]) if "active_from" in changes else _b_start(rule)
    end = to_utc(changes["active_to"]) if "active_to" in changes else _aware(rule.active_to)
    _check_branch(db, rule.branch_id, start, end, exclude_id=rule.id)
    rule.vendor_id, rule.active_from, rule.active_to = vendor_id, start, end
    rule.updated_by, rule.updated_at = user.id, now_utc()
    db.add(rule)
    _log(db, user, KIND_BRANCH, rule.id, vendor_id, "updated", before, _branch_snapshot(rule))
    db.commit()
    db.refresh(rule)
    _branches_changed()
    return rule


def _end_branch_rule(db: Session, user, rule: BranchVendorRule, now: datetime) -> None:
    before = _branch_snapshot(rule)
    rule.active_to = max(now, _b_start(rule) or now)
    rule.updated_by, rule.updated_at = user.id, now
    db.add(rule)
    _log(db, user, KIND_BRANCH, rule.id, rule.vendor_id, "ended", before, _branch_snapshot(rule))


def end_branch_rule(db: Session, user, rule_id: int) -> BranchVendorRule:
    """active_to = now (not started yet: active_to = active_from, so it never applies). 409: already ended."""
    rule = db.get(BranchVendorRule, rule_id)
    if rule is None:
        raise RuleError(404, "Rule not found.")
    now = now_utc()
    if _branch_ended(rule, now):
        raise RuleError(409, "This rule has already ended.")
    _end_branch_rule(db, user, rule, now)
    db.commit()
    db.refresh(rule)
    _branches_changed()
    return rule


def list_branch_rules(db: Session, branch_id: int | None = None, vendor_id: int | None = None,
                      status: str = "all") -> list[dict]:
    vendors = {v.id: v for v in db.exec(select(Vendor))}
    branches = {b.id: b for b in db.exec(select(Branch))}
    query = select(BranchVendorRule)
    if branch_id is not None:
        query = query.where(BranchVendorRule.branch_id == branch_id)
    if vendor_id is not None:
        query = query.where(BranchVendorRule.vendor_id == vendor_id)
    rows = sorted(db.exec(query), key=lambda r: (r.branch_id, _b_start(r) is not None,
                                                 _b_start(r) or datetime.min.replace(tzinfo=timezone.utc), r.id))
    now = now_utc()
    out = [branch_rule_dict(r, vendors, branches, now) for r in rows]
    return out if status == "all" else [r for r in out if r["status"] == status]


def rule_in_force(db: Session, branch_id: int, now: datetime | None = None) -> BranchVendorRule | None:
    now = now or now_utc()
    for rule in _branch_rules_of(db, branch_id):
        start, end = _b_start(rule), _aware(rule.active_to)
        if (start is None or start <= now) and (end is None or now < end):
            return rule
    return None


def next_branch_rule(db: Session, branch_id: int, now: datetime | None = None) -> BranchVendorRule | None:
    """The branch's next rule to start after now (an upcoming change), or None."""
    now = now or now_utc()
    upcoming = [r for r in _branch_rules_of(db, branch_id)
                if _b_start(r) is not None and _b_start(r) > now and not _branch_ended(r, now)]
    return upcoming[0] if upcoming else None


def branch_rules_now(db: Session, now: datetime | None = None) -> dict[int, dict]:
    """{branch id: {"current": the rule in force now or None, "next": the next rule to start or None}} for
    every branch with rules (one query; the Branches page)."""
    now = now or now_utc()
    by_branch: dict[int, list[BranchVendorRule]] = {}
    for rule in db.exec(select(BranchVendorRule)):
        by_branch.setdefault(rule.branch_id, []).append(rule)
    out = {}
    for branch_id, rules_ in by_branch.items():
        current = next((r for r in rules_ if (_b_start(r) is None or _b_start(r) <= now)
                        and (r.active_to is None or now < _aware(r.active_to))), None)
        upcoming = sorted((r for r in rules_ if _b_start(r) is not None and _b_start(r) > now
                           and not _branch_ended(r, now)), key=_b_start)
        out[branch_id] = {"current": current, "next": upcoming[0] if upcoming else None}
    return out


def set_branch_vendor_now(db: Session, user, branch: Branch, vendor_id: int | None) -> bool:
    """The Branches page changed the branch's vendor: from now on its spin leads go to `vendor_id`
    (None = automatic: the area rules). The rule in force now ends now and a new one starts now (until
    the next scheduled rule, if any; an ended rule's own end otherwise). A branch without rules first
    gets one from the beginning until now with its current vendor, so leads already received keep it.
    crm_branches.vendor_id follows (the fallback where no rule applies). Logged; not committed. Returns
    whether anything changed."""
    from app.services.branches import auto_vendor
    from app.services.lead_crm import active_vendors

    if vendor_id is not None:
        _active_vendor(db, vendor_id)
    now = now_utc()
    rules_of_branch = _branch_rules_of(db, branch.id)
    current = rule_in_force(db, branch.id, now)
    if current is not None:
        current_vendor = current.vendor_id
    elif not rules_of_branch:
        active = active_vendors(db)
        fixed = branch.vendor_id if branch.vendor_id in {v.id for v in active} else None
        auto = auto_vendor(active, branch)
        current_vendor = fixed or (auto.id if auto else None)
        # No rules and the same vendor from now on (automatic = the area rules): only the Branches page value
        if (vendor_id if vendor_id is not None else (auto.id if auto else None)) == current_vendor:
            return False
    else:
        current_vendor = None                 # a gap between rules: the fallback applies now
    if current is not None and current_vendor == vendor_id:
        return False
    if current is None and not rules_of_branch and current_vendor is not None:
        _add_branch_rule(db, user, branch.id, current_vendor, None, now, now, {"from_branches_page": True})
    upcoming = next_branch_rule(db, branch.id, now)
    end = _aware(current.active_to) if current is not None else None
    if upcoming is not None and (end is None or _b_start(upcoming) < end):
        end = _b_start(upcoming)
    if current is not None:
        _end_branch_rule(db, user, current, now)
    if vendor_id is not None:
        _add_branch_rule(db, user, branch.id, vendor_id, now, end, now, {"from_branches_page": True})
    return True


def log_entries(db: Session, page: int, page_size: int, kind: str | None = None,
                vendor_id: int | None = None) -> dict:
    cond = []
    if kind:
        cond.append(AssignmentRuleLog.kind == kind)
    if vendor_id is not None:
        cond.append(AssignmentRuleLog.vendor_id == vendor_id)
    total = db.exec(select(func.count()).select_from(AssignmentRuleLog).where(*cond)).one()
    rows = db.exec(select(AssignmentRuleLog).where(*cond).order_by(col(AssignmentRuleLog.id).desc())
                   .offset((page - 1) * page_size).limit(page_size)).all()
    names = {v.id: v.name for v in db.exec(select(Vendor))}
    branch_names = {b.id: b.name for b in db.exec(select(Branch))}

    def branch_of(r) -> int | None:           # branch vendor rules: the branch (from the snapshots)
        return ((r.after or r.before or {}).get("branch_id")) if r.kind == KIND_BRANCH else None

    return {"items": [{"id": r.id, "kind": r.kind, "rule_id": r.rule_id, "vendor_id": r.vendor_id,
                       "vendor_name": names.get(r.vendor_id), "branch_id": branch_of(r),
                       "branch_name": branch_names.get(branch_of(r)), "action": r.action, "before": r.before,
                       "after": r.after, "actor_user_id": r.actor_user_id, "actor_name": r.actor_name,
                       "created_at": to_ist(r.created_at)} for r in rows],
            "total": total, "page": page, "page_size": page_size}


def overview(db: Session, vendor_id: int | None = None) -> dict:
    """Everything at once (or one vendor's): partner rules, service conditions, branch vendor rules, and
    whether each still runs on the settings fallback (branch vendor rules: the Branches page vendors)."""
    has_rules = db.exec(select(func.count()).select_from(CrmPartnerRule)).one() > 0
    has_conditions = db.exec(select(func.count()).select_from(VendorServiceCondition)).one() > 0
    has_branch_rules = db.exec(select(func.count()).select_from(BranchVendorRule)).one() > 0
    conditions = conditions_view(db)
    if vendor_id is not None:
        conditions = [c for c in conditions if c["vendor_id"] == vendor_id]
    return {"partner_rules": list_rules(db, vendor_id), "service_conditions": conditions,
            "branch_vendor_rules": list_branch_rules(db, vendor_id=vendor_id),
            "fallback": {"partner_rules": not has_rules, "service_conditions": not has_conditions,
                         "branch_vendor_rules": not has_branch_rules}}

