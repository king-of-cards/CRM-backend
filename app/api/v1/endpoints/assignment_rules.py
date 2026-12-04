"""Spin assignment rules (prefix /api/v1/assignment-rules): partner rules, vendor service conditions and
branch vendor rules (app/services/assignment_rules.py). Admins read and change them; view-only logins read (the central
403 on writes); vendor and Dhruva logins: 403.

Times are India time: send "2026-11-21T00:00" (no offset = India time; an offset is respected); answers
give ISO times with +05:30. active_to is excluded; null = no end.
"""
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import ConfigDict, Field
from sqlmodel import SQLModel, select

from app.api.deps import AdminUser, DbSession, PageSize, ReadAdmin
from app.models.vendor import Vendor
from app.services import assignment_rules as service

router = APIRouter(prefix="/assignment-rules", tags=["assignment rules"])


class PartnerRuleCreate(SQLModel):
    model_config = ConfigDict(extra="forbid")
    keyword: str = Field(min_length=1, max_length=200)
    vendor_id: int
    active_from: datetime | None = None         # default: now
    active_to: datetime | None = None           # null: no end


class PartnerRuleUpdate(SQLModel):
    """Only the fields sent change; active_to: null = no end."""
    model_config = ConfigDict(extra="forbid")
    keyword: str | None = Field(default=None, min_length=1, max_length=200)
    vendor_id: int | None = None
    active_from: datetime | None = None
    active_to: datetime | None = None


class ConditionSet(SQLModel):
    model_config = ConfigDict(extra="forbid")
    keywords: list[str] = Field(max_length=50)  # [] = the vendor never gets spin leads automatically


class ConditionItem(SQLModel):
    model_config = ConfigDict(extra="forbid")
    vendor_id: int
    keywords: list[str] | None = Field(default=None, max_length=50)   # null = remove the condition


class BranchRuleCreate(SQLModel):
    model_config = ConfigDict(extra="forbid")
    branch_id: int
    vendor_id: int
    active_from: datetime | None = None         # default: now (from_beginning: no start)
    active_to: datetime | None = None           # null: no end
    from_beginning: bool = False                # true: covers every lead received before active_to


class BranchRuleUpdate(SQLModel):
    """Only the fields sent change; active_from: null = from the beginning; active_to: null = no end."""
    model_config = ConfigDict(extra="forbid")
    vendor_id: int | None = None
    active_from: datetime | None = None
    active_to: datetime | None = None


class ConditionsBulk(SQLModel):
    model_config = ConfigDict(extra="forbid")
    conditions: list[ConditionItem] = Field(max_length=200)


def _run(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except service.RuleError as exc:
        raise HTTPException(exc.status_code, exc.message) from None


def _rule_out(db, rule) -> dict:
    return service.rule_dict(rule, {v.id: v for v in db.exec(select(Vendor))})


@router.get("")
def overview(db: DbSession, _user: ReadAdmin):
    """Everything at once: {partner_rules, service_conditions, fallback: {partner_rules, service_conditions}}
    (fallback true: that table has no rows yet, so the old settings apply)."""
    return service.overview(db)


@router.get("/vendors/{vendor_id}")
def vendor_overview(vendor_id: int, db: DbSession, _user: ReadAdmin):
    """One vendor's partner rules and service condition (the same shape as GET /assignment-rules)."""
    if db.get(Vendor, vendor_id) is None:
        raise HTTPException(404, "Vendor not found")
    return service.overview(db, vendor_id)


# ── Partner rules ──────────────────────────────────────────────────────
@router.get("/partner-rules")
def list_partner_rules(db: DbSession, _user: ReadAdmin, vendor_id: int | None = None,
                       status: Literal["all", "active", "upcoming", "ended"] = "all"):
    """[{id, keyword, vendor_id, vendor_name, vendor_is_active, active_from, active_to, status, created_by,
    created_at, updated_by, updated_at}], by keyword, vendor and start."""
    return service.list_rules(db, vendor_id, status)


@router.post("/partner-rules", status_code=201)
def create_partner_rule(body: PartnerRuleCreate, db: DbSession, user: AdminUser):
    """422: unknown or inactive vendor, empty keyword, active_to not after active_from. 409: overlaps
    another rule for the same keyword (any case and spacing) and vendor."""
    rule = _run(service.create_rule, db, user, body.keyword, body.vendor_id, body.active_from, body.active_to)
    return _rule_out(db, rule)


@router.patch("/partner-rules/{rule_id}")
def update_partner_rule(rule_id: int, body: PartnerRuleUpdate, db: DbSession, user: AdminUser):
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(422, "Send at least one of keyword, vendor_id, active_from, active_to")
    for key in ("keyword", "vendor_id", "active_from"):
        if key in changes and changes[key] is None:
            raise HTTPException(422, f"{key} can't be null")
    return _rule_out(db, _run(service.update_rule, db, user, rule_id, changes))


@router.post("/partner-rules/{rule_id}/end")
def end_partner_rule(rule_id: int, db: DbSession, user: AdminUser):
    """active_to = now (not started yet: active_to = active_from, so it never applies). 409: already ended."""
    return _rule_out(db, _run(service.end_rule, db, user, rule_id))


# ── Service conditions ─────────────────────────────────────────────────
@router.get("/service-conditions")
def list_conditions(db: DbSession, _user: ReadAdmin):
    """Every vendor: {vendor_id, vendor_name, vendor_is_active, keywords (null = no condition), source
    ("table", "settings" while the table has no rows, or null), updated_by, updated_at}."""
    return service.conditions_view(db)


@router.put("/service-conditions/{vendor_id}")
def set_condition(vendor_id: int, body: ConditionSet, db: DbSession, user: AdminUser):
    """The vendor's allowed keywords (an active vendor; [] = never automatically)."""
    _run(service.set_condition, db, user, vendor_id, body.keywords)
    return next(c for c in service.conditions_view(db) if c["vendor_id"] == vendor_id)


@router.delete("/service-conditions/{vendor_id}")
def remove_condition(vendor_id: int, db: DbSession, user: AdminUser):
    """The vendor gets spin leads automatically whatever their services (no condition)."""
    _run(service.set_condition, db, user, vendor_id, None)
    return next(c for c in service.conditions_view(db) if c["vendor_id"] == vendor_id)


@router.put("/service-conditions")
def set_conditions(body: ConditionsBulk, db: DbSession, user: AdminUser):
    """Several vendors at once ({vendor_id, keywords}; keywords null = remove), in one transaction:
    nothing is saved when one is invalid. Vendors not listed are unchanged."""
    _run(service.set_conditions, db, user, [(c.vendor_id, c.keywords) for c in body.conditions])
    return service.conditions_view(db)


# ── Branch vendor rules ────────────────────────────────────────────────
def _branch_rule_out(db, rule) -> dict:
    from app.models.branch import Branch

    return service.branch_rule_dict(rule, {v.id: v for v in db.exec(select(Vendor))},
                                    {b.id: b for b in db.exec(select(Branch))})


@router.get("/branch-vendor-rules")
def list_branch_rules(db: DbSession, _user: ReadAdmin, branch_id: int | None = None, vendor_id: int | None = None,
                      status: Literal["all", "active", "upcoming", "ended"] = "all"):
    """[{id, branch_id, branch_name, vendor_id, vendor_name, vendor_is_active, active_from (null = from the
    beginning), active_to (null = no end), status, created_by, created_at, updated_by, updated_at}], by
    branch and start."""
    return service.list_branch_rules(db, branch_id, vendor_id, status)


@router.post("/branch-vendor-rules", status_code=201)
def create_branch_rule(body: BranchRuleCreate, db: DbSession, user: AdminUser):
    """422: unknown branch, unknown or inactive vendor, active_to not after active_from. 409: overlaps
    another rule of the same branch (one vendor per branch at any time)."""
    rule = _run(service.create_branch_rule, db, user, body.branch_id, body.vendor_id, body.active_from,
                body.active_to, from_beginning=body.from_beginning)
    return _branch_rule_out(db, rule)


@router.patch("/branch-vendor-rules/{rule_id}")
def update_branch_rule(rule_id: int, body: BranchRuleUpdate, db: DbSession, user: AdminUser):
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(422, "Send at least one of vendor_id, active_from, active_to")
    if "vendor_id" in changes and changes["vendor_id"] is None:
        raise HTTPException(422, "vendor_id can't be null")
    return _branch_rule_out(db, _run(service.update_branch_rule, db, user, rule_id, changes))


@router.post("/branch-vendor-rules/{rule_id}/end")
def end_branch_rule(rule_id: int, db: DbSession, user: AdminUser):
    """active_to = now (not started yet: active_to = active_from, so it never applies). 409: already ended.
    Leads received from now on that no rule covers go to the branch's own vendor / the area rules."""
    return _branch_rule_out(db, _run(service.end_branch_rule, db, user, rule_id))


# ── Log ────────────────────────────────────────────────────────────────
@router.get("/log")
def change_log(db: DbSession, _user: ReadAdmin, page: int = Query(1, ge=1), page_size: PageSize = 25,
               kind: Literal["partner_rule", "service_condition", "branch_vendor"] | None = None,
               vendor_id: int | None = None):
    """Every change, newest first: {items: [{id, kind, rule_id, vendor_id, vendor_name, branch_id, branch_name
    (branch_vendor only), action (created, updated, ended, set, removed), before, after, actor_user_id,
    actor_name, created_at}], total, page, page_size}."""
    return service.log_entries(db, page, page_size, kind, vendor_id)
