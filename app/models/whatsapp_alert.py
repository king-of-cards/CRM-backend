"""WhatsApp alerts (KwikEngage): who gets them, and every message queued for them.

Not to be confused with app/models/whatsapp_lead.py (leads that come in from the WhatsApp sheet).

  crm_whatsapp_recipients        the admin numbers: upload summaries and store visits (app/services/shared_lead_alerts.py)
  crm_vendor_whatsapp_numbers    each vendor's numbers: alerted when a KOC -> Vendors lead is assigned to it
  crm_vendor_alert_settings      a vendor's alerts switch (no row = on)
  crm_whatsapp_change_log        every change to both lists and the switches, with before / after values
  crm_vendor_lead_alerts         one row per (lead, vendor) ever handled: alerted or why not. The unique
                                 key is what makes "never twice" hold (app/services/vendor_alerts.py)
  crm_vendor_alert_baselines     per source: when vendor alerts started (leads seen before never alert);
                                 the row "store_visit": when store visit alerts started
  crm_store_visit_alerts         one row per (spin visit, vendor or Dhruva, phone) ever handled: alerted
                                 or why not. The unique key is what makes "a visit alerts once" hold
  crm_whatsapp_messages          the outbox: one row per message per recipient. Requests only add rows;
                                 the background worker (app/services/whatsapp_worker.py) sends them and
                                 records the result, retrying when KwikEngage is down.

All datetimes are timezone-aware UTC (SQLModel stores them as UTC), from whatsapp_alerts.utcnow().
"""
from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, field_validator
from typing import Any

from sqlalchemy import JSON, Column, Index, Text, UniqueConstraint
from sqlmodel import Field, SQLModel


class MessageStatus:
    PENDING = "pending"     # waiting for the worker (also: waiting for the next retry)
    SENDING = "sending"     # a worker claimed it and is calling KwikEngage
    SENT = "sent"           # KwikEngage accepted it (2xx)
    FAILED = "failed"       # gave up: a permanent error, or out of retries


class MessageKind:
    VENDOR_LEAD = "vendor_lead"     # (before Dec 2026) one Vendor -> KOC lead added: the old admin per-lead template
    VENDOR_BULK = "vendor_bulk"     # (before Dec 2026) a Vendor -> KOC upload: the old admin bulk template
    UPLOAD_SUMMARY = "upload_summary"   # a Vendor -> KOC / Dhruva -> KOC upload or single add: the summary
    STORE_VISIT = "store_visit"         # a shared lead's phone spun at a store
    TEST = "test"                   # POST /whatsapp-alerts/test, /vendor-numbers/{id}/test
    VENDOR_ASSIGNED = "vendor_assigned"              # to a vendor: one lead assigned to it
    VENDOR_ASSIGNED_BULK = "vendor_assigned_bulk"    # to a vendor: several at once (the summary)


class RecipientType:
    ADMIN = "admin"         # crm_whatsapp_recipients
    VENDOR = "vendor"       # crm_vendor_whatsapp_numbers


class AlertState:
    """crm_vendor_lead_alerts.state: what happened to a (lead, vendor) pair. Only "alerted" sent
    anything; every other state is final too (no backlog is sent later)."""
    ALERTED = "alerted"         # messages queued
    BASELINE = "baseline"       # the vendor already had the lead when alerts started for the source
    OLD_LEAD = "old_lead"       # automatic / upload: arrived before alerts started or > 7 days ago
    ALERTS_OFF = "alerts_off"   # WHATSAPP_ALERTS_ENABLED=false
    VENDOR_OFF = "vendor_off"   # the vendor's alerts switch is off
    NO_NUMBERS = "no_numbers"   # the vendor has no active number
    NO_TEMPLATE = "no_template" # the vendor template id is not set


# ── Tables ─────────────────────────────────────────────────────────────
class WhatsAppRecipient(SQLModel, table=True):
    __tablename__ = "crm_whatsapp_recipients"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(max_length=100)
    phone_e164: str = Field(max_length=20, unique=True)     # "+919845012345"
    is_active: bool = Field(default=True)
    created_at: datetime
    updated_at: datetime


class WhatsAppMessage(SQLModel, table=True):
    __tablename__ = "crm_whatsapp_messages"
    __table_args__ = (
        # The worker's query: pending rows whose retry time has come
        Index("ix_crm_whatsapp_messages_status_next", "status", "next_attempt_at"),
        # Cleanup deletes old rows by created_at
        Index("ix_crm_whatsapp_messages_created_at", "created_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(max_length=20)                         # MessageKind
    recipient_type: str = Field(default=RecipientType.ADMIN, max_length=10)   # RecipientType
    # Recipient as it was when queued (the recipient may be edited or deleted later)
    recipient_id: int | None = None                          # no foreign key: the log outlives recipients
    recipient_name: str = Field(max_length=100)
    to_phone: str = Field(max_length=20)                     # E.164
    template_id: str = Field(max_length=100)
    language: str = Field(max_length=20)
    parameters: list[str] = Field(default_factory=list, sa_column=Column(JSON))   # {{1}}, {{2}}, ...
    # What triggered it
    source: str | None = Field(default=None, max_length=30)  # "vendor_to_koc"
    lead_id: int | None = None                               # per-lead messages only (Vendor -> KOC)
    lead_key: str | None = Field(default=None, max_length=100)   # per-lead vendor alerts (KOC -> Vendors)
    lead_count: int = 1
    vendor_id: int | None = None
    actor_user_id: int | None = None
    # Delivery
    status: str = Field(default=MessageStatus.PENDING, max_length=20)
    attempts: int = 0
    next_attempt_at: datetime
    last_error: str | None = Field(default=None, sa_type=Text)
    provider_status_code: int | None = None
    provider_response: str | None = Field(default=None, sa_type=Text)
    provider_message_id: str | None = Field(default=None, max_length=200, index=True)
    created_at: datetime
    updated_at: datetime
    sent_at: datetime | None = None
    # What happened after KwikEngage accepted it, from the delivery webhook
    # (app/services/whatsapp_delivery.py): sent, delivered, read or failed
    delivery_status: str | None = Field(default=None, max_length=20)
    delivery_error: str | None = Field(default=None, sa_type=Text)
    delivered_at: datetime | None = None
    read_at: datetime | None = None
    delivery_updated_at: datetime | None = None


class VendorWhatsAppNumber(SQLModel, table=True):
    __tablename__ = "crm_vendor_whatsapp_numbers"
    __table_args__ = (UniqueConstraint("vendor_id", "phone_e164", name="uq_crm_vendor_whatsapp_numbers_vendor_phone"),)

    id: int | None = Field(default=None, primary_key=True)
    vendor_id: int = Field(foreign_key="crm_vendors.id", index=True)
    name: str = Field(max_length=100)
    phone_e164: str = Field(max_length=20)
    is_active: bool = Field(default=True)                    # false = paused
    created_by: int | None = None
    created_at: datetime
    updated_by: int | None = None
    updated_at: datetime


class VendorAlertSetting(SQLModel, table=True):
    """A vendor's WhatsApp alerts switch. No row = on."""
    __tablename__ = "crm_vendor_alert_settings"

    vendor_id: int = Field(primary_key=True, foreign_key="crm_vendors.id", sa_column_kwargs={"autoincrement": False})
    alerts_enabled: bool = Field(default=True)
    updated_by: int | None = None
    updated_at: datetime


class WhatsAppChangeLog(SQLModel, table=True):
    """Every change to the admin numbers, the vendor numbers and the vendor switches, and every test send."""
    __tablename__ = "crm_whatsapp_change_log"

    id: int | None = Field(default=None, primary_key=True)
    kind: str = Field(max_length=20, index=True)            # admin_number | vendor_number | vendor_alerts
    number_id: int | None = Field(default=None, index=True)   # crm_whatsapp_recipients / crm_vendor_whatsapp_numbers id
    vendor_id: int | None = Field(default=None, index=True)
    action: str = Field(max_length=20)    # added | edited | paused | resumed | removed | test | alerts_on | alerts_off
    before: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    after: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    actor_user_id: int | None = None
    actor_name: str = Field(max_length=100)
    created_at: datetime = Field(index=True)


class VendorLeadAlert(SQLModel, table=True):
    __tablename__ = "crm_vendor_lead_alerts"
    __table_args__ = (
        UniqueConstraint("source", "lead_key", "vendor_id", name="uq_crm_vendor_lead_alerts_lead_vendor"),
        Index("ix_crm_vendor_lead_alerts_vendor_created", "vendor_id", "created_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    source: str = Field(max_length=30)                      # spin | whatsapp | wedding | wedding_planner
    lead_key: str = Field(max_length=100)
    vendor_id: int
    state: str = Field(max_length=20)                       # AlertState
    how: str | None = Field(default=None, max_length=20)    # manual, branch, sheet, suggested, partner
    trigger: str = Field(max_length=20)                     # baseline | scan | manual | added | import
    message_id: int | None = None                           # the first message queued (no FK: messages are cleaned up)
    message_count: int = 0
    actor_user_id: int | None = None
    created_at: datetime
    updated_at: datetime


class VendorAlertBaseline(SQLModel, table=True):
    __tablename__ = "crm_vendor_alert_baselines"

    source: str = Field(primary_key=True, max_length=30)
    started_at: datetime                                    # go-live: leads seen before it never alert
    pairs: int = 0                                          # (lead, vendor) pairs recorded as "baseline"


class VisitState:
    """crm_store_visit_alerts.state. Only "alerted" sent anything; every state is final (no backlog)."""
    ALERTED = "alerted"         # messages queued (admins, and the vendor's numbers when it is switched on)
    ALERTS_OFF = "alerts_off"   # WHATSAPP_ALERTS_ENABLED=false
    NO_TEMPLATE = "no_template" # KWIKENGAGE_VISIT_TEMPLATE_ID is not set
    VENDOR_OFF = "vendor_off"   # nobody to send to: the vendor is switched off and no admin number is active
    NO_NUMBERS = "no_numbers"   # nobody to send to: no active admin number, and the vendor has none


class StoreVisitAlert(SQLModel, table=True):
    """A spin workflow row (a store visit) whose phone matches leads a vendor or Dhruva shared with KOC.
    One row per (visit, owner, phone): a vendor never gets the same visit twice."""
    __tablename__ = "crm_store_visit_alerts"
    __table_args__ = (
        UniqueConstraint("visit_id", "owner_key", "phone", name="uq_crm_store_visit_alerts_visit_owner_phone"),
        Index("ix_crm_store_visit_alerts_created_at", "created_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    visit_id: str = Field(max_length=40)                    # the workflow spin_lead id
    owner_key: str = Field(max_length=20)                   # "vendor:<id>" or "dhruva"
    phone: str = Field(max_length=10)                       # last 10 digits
    flow: str = Field(max_length=20)                        # vendor_to_koc | dhruva
    vendor_id: int | None = Field(default=None, index=True)   # Vendor -> KOC only (no FK: kept as history)
    lead_ids: list[int] = Field(default_factory=list, sa_column=Column(JSON))   # the matching shared leads
    branch: str = Field(max_length=150)                     # the branch name as sent ("our store" if unknown)
    visited_at: datetime                                    # the workflow row's created_at (UTC)
    state: str = Field(max_length=20)                       # VisitState
    message_id: int | None = None                           # the first message queued (no FK)
    message_count: int = 0
    created_at: datetime


class WhatsAppWebhookEvent(SQLModel, table=True):
    """Every call KwikEngage makes to the delivery webhook, as received (kept 30 days)."""
    __tablename__ = "crm_whatsapp_webhook_events"

    id: int | None = Field(default=None, primary_key=True)
    received_at: datetime = Field(index=True)
    provider_message_id: str | None = Field(default=None, max_length=200)
    status: str | None = Field(default=None, max_length=20)
    message_id: int | None = None
    payload: dict | list | None = Field(default=None, sa_column=Column(JSON))


# ── API bodies ─────────────────────────────────────────────────────────
def _clean_name(value: str) -> str:
    value = " ".join(value.split())
    if not 1 <= len(value) <= 100:
        raise ValueError("Name must be 1-100 characters")
    return value


class RecipientCreate(SQLModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    phone: str = Field(description="Any Indian format (9845012345, +91 98450 12345) or +<country code>...")
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _clean_name(v)


class RecipientUpdate(SQLModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    phone: str | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return None if v is None else _clean_name(v)


class SendTestBody(SQLModel):
    model_config = ConfigDict(extra="forbid")
    recipient_id: int
    template: Literal["upload_summary", "visit"] = Field(
        default="upload_summary", description="upload_summary: the upload summary template; visit: the store visit template")


class VendorNumberCreate(RecipientCreate):
    pass


class VendorNumberUpdate(RecipientUpdate):
    pass


class VendorAlertsSwitch(SQLModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class VendorTestBody(SQLModel):
    model_config = ConfigDict(extra="forbid")
    template: Literal["lead", "bulk", "upload_summary", "visit"] = Field(
        default="lead", description="lead: the vendor per-lead template; bulk: the vendor summary template; "
                                    "upload_summary / visit: the upload summary / store visit template")
