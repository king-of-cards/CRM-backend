"""Leads refused by the "already with KOC" check (app/services/already_with_koc.py): one row per lead a
vendor or Dhruva login tried to add or upload whose phone KOC already has (Kwik Engage contacts,
spin, International (WhatsApp), wedding, wedding planner, and since 2026-12-08 also Dhruva -> KOC and
Vendor -> KOC leads of any vendor). The lead itself is not saved.

flow: vendor_to_koc (vendor_id = the uploading login's vendor) or dhruva (vendor_id NULL).
entry: bulk (the bulk save after an upload preview) or manual (the single add form).
matched_source / matched_ref: where KOC has the phone (kwik: the crm_kwik_contacts id; spin: the
workflow lead id or crm-<id>; whatsapp / wedding: the sheet key; wedding_planner: the Plan ID;
dhruva: the Dhruva lead id; vendor_to_koc: the Vendor -> KOC lead id, whose vendor admins see as
matched_vendor_id, worked out when reading). phone is "" for a Dhruva lead without a phone matched by
its name and first event date.
koc_first_seen_at: when KOC first had it there. All datetimes are UTC.
"""
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Column, Index
from sqlmodel import Field, SQLModel

FLOW_VTK, FLOW_DHRUVA = "vendor_to_koc", "dhruva"
ENTRY_BULK, ENTRY_MANUAL = "bulk", "manual"
# The source recorded is where the phone was first seen (earliest date); on a tie (or no date), this order
MATCH_SOURCES = ("kwik", "spin", "whatsapp", "wedding", "wedding_planner", "dhruva", "vendor_to_koc")


class UploadAlreadyKnown(SQLModel, table=True):
    __tablename__ = "crm_upload_already_known"
    __table_args__ = (Index("ix_crm_upload_already_known_flow_vendor_at", "flow", "vendor_id", "uploaded_at"),)

    id: int | None = Field(default=None, primary_key=True)
    uploaded_by: int = Field(index=True)       # user id; no foreign key: history outlives deleted logins
    flow: str = Field(max_length=20)
    vendor_id: int | None = Field(default=None)
    entry: str = Field(max_length=10)
    uploaded_at: datetime = Field(index=True)
    name: str | None = Field(default=None, max_length=200)
    phone: str = Field(max_length=10, index=True)                 # the matched number, last 10 digits
    raw_values: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))   # as sent
    matched_source: str = Field(max_length=20, index=True)
    matched_ref: str | None = Field(default=None, max_length=100)
    koc_first_seen_at: datetime | None = None
    campaign: str | None = Field(default=None, max_length=300)    # Kwik matches: the campaign of that send
