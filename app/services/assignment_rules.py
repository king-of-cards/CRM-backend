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

Fallback: while crm_partner_rules has no rows at all, the old gift setting applies (WEDDING_GIFTS_VENDOR_NAME
for "Wedding Gifts & Return Gifts" from WEDDING_GIFTS_FROM); while crm_vendor_service_conditions has no rows
at all, SPIN_VENDOR_SERVICES applies (vendors by name). The first change to an empty table first copies
its fallback into rows (logged, "copied_from_settings"), so that change alters only what it names. Ended
rules and removed conditions keep their rows, so the fallback never comes back once the tables are used.

Every change is logged in crm_assignment_rule_log and applies at once: the caches that hold vendor sets
are cleared here, and both tables are data-versioned (app/core/data_version.py), so other server
processes see a change within DATA_VERSION_REUSE_SECONDS.
"""
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlmodel import Session, col, func, select

from app.models.assignment_rule import AssignmentRuleLog, CrmPartnerRule, VendorServiceCondition
from app.models.vendor import Vendor

IST = timezone(timedelta(hours=5, minutes=30))
PARTNER_SOURCES = ("spin",)               # sources whose leads partner rules apply to
CACHE_SECONDS = 30                        # as lead_crm.VENDOR_CACHE_SECONDS; cleared on every change
KIND_RULE, KIND_CONDITION = "partner_rule", "service_condition"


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


def terms_allow(terms: Iterable[str], services: str | None) -> bool:
    """One of the lead's services contains one of the terms as whole words (any case)."""
    from app.api.v1.endpoints.spin_leads import split_services
    from app.services.lead_crm import _norm_text

    parts = [_norm_text(p) for p in split_services(services)]
    wanted = [_norm_text(t) for t in terms if str(t or "").strip()]
    return any(t.strip() and t in p for p in parts for t in wanted)


def _table_rows(session: Session) -> tuple[list[tuple], list[tuple]]:
    """(partner rules, conditions) as plain tuples; cached like the vendor snapshot."""
    from app.core import data_version, request_memo, response_cache

    def build():
        rules = [(r.id, r.keyword, r.vendor_id, r.active_from, r.active_to)
                 for r in session.exec(select(CrmPartnerRule).order_by(CrmPartnerRule.id))]
        conditions = [(c.vendor_id, list(c.keywords or []), c.is_active)
                      for c in session.exec(select(VendorServiceCondition))]
        return rules, conditions

    if request_memo.active():                 # GET requests: kept until either table changes
        return response_cache.get_versioned(
            ("vendors", "assignment_rules", "versioned"),
            lambda: data_version.version(session, (data_version.PARTNER_RULES, data_version.SERVICE_CONDITIONS)),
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

    table_rules, table_conditions = _table_rows(session)
    if table_rules:
        partners = tuple((norm_keyword(k), vid, None, _naive(start), _naive(end))
                         for _, k, vid, start, end in table_rules)
    else:
        from app.api.v1.endpoints.spin_leads import GIFT_PHRASE

        name = lead_crm.gift_vendor_name()
        partners = ((norm_keyword(GIFT_PHRASE), None, name, _naive(lead_crm.gifts_from_utc()), None),) if name else ()
    conditions = ({vid: kws for vid, kws, on in table_conditions if on} if table_conditions else None)
    return Rules(partners, conditions)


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
    return {"items": [{"id": r.id, "kind": r.kind, "rule_id": r.rule_id, "vendor_id": r.vendor_id,
                       "vendor_name": names.get(r.vendor_id), "action": r.action, "before": r.before,
                       "after": r.after, "actor_user_id": r.actor_user_id, "actor_name": r.actor_name,
                       "created_at": to_ist(r.created_at)} for r in rows],
            "total": total, "page": page, "page_size": page_size}


def overview(db: Session, vendor_id: int | None = None) -> dict:
    """Everything at once (or one vendor's): partner rules, service conditions, and whether each still
    runs on the settings fallback."""
    has_rules = db.exec(select(func.count()).select_from(CrmPartnerRule)).one() > 0
    has_conditions = db.exec(select(func.count()).select_from(VendorServiceCondition)).one() > 0
    conditions = conditions_view(db)
    if vendor_id is not None:
        conditions = [c for c in conditions if c["vendor_id"] == vendor_id]
    return {"partner_rules": list_rules(db, vendor_id), "service_conditions": conditions,
            "fallback": {"partner_rules": not has_rules, "service_conditions": not has_conditions}}

