"""Spin assignment rules that admins edit in the CRM (app/services/assignment_rules.py):

crm_partner_rules               a spin lead whose Other wedding services (otherWeddingServices) contain
                                `keyword` (any case) and whose received date falls in [active_from,
                                active_to) also goes to `vendor_id` (a "partner", next to its main vendor)
crm_vendor_service_conditions   a vendor with an active row gets spin leads AUTOMATICALLY (branch / area
                                rules) only when one of the lead's services names one of `keywords`;
                                no row, or an inactive one: no condition
crm_branch_vendor_rules         a spin lead from `branch_id` whose received date falls in [active_from,
                                active_to) has `vendor_id` as its branch vendor (the automatic main
                                vendor; service conditions still apply). active_from None = from the
                                beginning; one rule per branch at any time (no overlaps)
crm_assignment_rule_log         every change to any of them

Times are naive UTC in the database (entered and shown in India time by the API). The old settings
(WEDDING_GIFTS_*, SPIN_VENDOR_SERVICES) are used only while a table has no rows at all.
"""
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Column, Index
from sqlmodel import Field, SQLModel

KEYWORD_MAX = 200


class CrmPartnerRule(SQLModel, table=True):
    __tablename__ = "crm_partner_rules"
    __table_args__ = (Index("ix_crm_partner_rules_vendor_keyword", "vendor_id", "keyword"),)

    id: int | None = Field(default=None, primary_key=True)
    keyword: str = Field(max_length=KEYWORD_MAX)
    vendor_id: int = Field(foreign_key="crm_vendors.id")
    active_from: datetime                                   # UTC, included
    active_to: datetime | None = None                       # UTC, excluded; None = no end
    created_by: int | None = None      # user id; no foreign key: history outlives deleted logins (None: migration)
    created_at: datetime
    updated_by: int | None = None
    updated_at: datetime


class VendorServiceCondition(SQLModel, table=True):
    __tablename__ = "crm_vendor_service_conditions"

    id: int | None = Field(default=None, primary_key=True)
    vendor_id: int = Field(foreign_key="crm_vendors.id", unique=True)
    keywords: list[str] = Field(default_factory=list, sa_column=Column(JSON))   # [] = never automatically
    is_active: bool = True                                  # False: the condition was removed (no condition)
    created_by: int | None = None
    created_at: datetime
    updated_by: int | None = None
    updated_at: datetime


class BranchVendorRule(SQLModel, table=True):
    __tablename__ = "crm_branch_vendor_rules"
    __table_args__ = (Index("ix_crm_branch_vendor_rules_branch_from", "branch_id", "active_from"),)

    id: int | None = Field(default=None, primary_key=True)
    branch_id: int = Field(foreign_key="crm_branches.id")
    vendor_id: int = Field(foreign_key="crm_vendors.id", index=True)
    active_from: datetime | None = None                     # UTC, included; None = from the beginning
    active_to: datetime | None = None                       # UTC, excluded; None = no end
    created_by: int | None = None
    created_at: datetime
    updated_by: int | None = None
    updated_at: datetime


class AssignmentRuleLog(SQLModel, table=True):
    __tablename__ = "crm_assignment_rule_log"

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(max_length=20, index=True)            # partner_rule | service_condition | branch_vendor
    rule_id: int | None = Field(default=None, index=True)   # crm_partner_rules / crm_vendor_service_conditions / crm_branch_vendor_rules id
    vendor_id: int | None = Field(default=None, index=True)
    action: str = Field(max_length=20)                      # created | updated | ended | set | removed
    before: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    after: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    actor_user_id: int | None = None
    actor_name: str = Field(max_length=100)
    created_at: datetime = Field(index=True)
