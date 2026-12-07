"""WhatsApp alerts (KwikEngage): who gets them, and every message queued for them.

Not to be confused with app/models/whatsapp_lead.py (leads that come in from the WhatsApp sheet).

  crm_whatsapp_templates         one row per alert type (AlertType): KwikEngage template id, language, on/off.
                                 Seeded from .env at startup; .env is only the fallback for a missing row
  crm_whatsapp_contacts          everyone who gets alerts: KOC / admin contacts (vendor_id null) and vendor
                                 contacts, with their branches and one toggle per alert type
                                 (app/services/whatsapp_contacts.py decides who gets what)
  crm_whatsapp_owner_settings    Dhruva's "paused" flag (owner_key "dhruva"; no row = not paused)
  crm_vendor_alert_settings      a vendor's "paused" flag (alerts_enabled false = paused; no row = not
                                 paused): while paused, none of its contacts gets any alert; their toggles
                                 are kept and apply again when unpaused
  crm_whatsapp_change_log        every change to contacts, templates and pauses, and every test send, with
                                 before / after values
  crm_whatsapp_recipients,       the admin numbers and the vendor numbers before 2026-12-08: moved into
  crm_vendor_whatsapp_numbers    crm_whatsapp_contacts by migrations/2026-12-08_whatsapp_contacts_templates.sql;
                                 kept unchanged, no longer read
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
    TEST = "test"                   # POST /whatsapp-alerts/contacts/{id}/test, /templates/{type}/test
    VENDOR_ASSIGNED = "vendor_assigned"              # to a vendor: one lead assigned to it
    VENDOR_ASSIGNED_BULK = "vendor_assigned_bulk"    # to a vendor: several at once (the summary)


class RecipientType:
    """crm_whatsapp_messages.recipient_type: admin = a KOC contact, vendor = a vendor's contact, dhruva = a
    Dhruva contact (since 2026-12-09)."""
    ADMIN = "admin"
    VENDOR = "vendor"
    DHRUVA = "dhruva"


class ContactOwner:
    """Whose a contact is (crm_whatsapp_contacts.owner_key: "koc", "dhruva" or "vendor:<id>")."""
    KOC = "koc"             # every alert (with the toggles): about any vendor and about Dhruva
    DHRUVA = "dhruva"       # Dhruva -> KOC upload summaries and store visits only; never vendor alerts
    VENDOR = "vendor"       # only alerts about its own vendor
    ALL = (KOC, DHRUVA, VENDOR)


class AlertType:
    """The alerts, each with its template row (crm_whatsapp_templates) and a toggle on every contact.
    (Not the message kinds: vendor_lead / vendor_bulk alerts are logged as vendor_assigned /
    vendor_assigned_bulk; the old message kinds vendor_lead / vendor_bulk are from before Dec 2026.)"""
    UPLOAD_SUMMARY = "upload_summary"   # Vendor -> KOC / Dhruva -> KOC upload or single add
    STORE_VISIT = "store_visit"         # a shared lead's phone spun at a store (has a branch)
    VENDOR_LEAD = "vendor_lead"         # one KOC -> Vendors lead assigned to a vendor (spin: has a branch)
    VENDOR_BULK = "vendor_bulk"         # several at once (one upload, one scan): the summary
    ALL = (UPLOAD_SUMMARY, STORE_VISIT, VENDOR_LEAD, VENDOR_BULK)


class AlertState:
    """crm_vendor_lead_alerts.state: what happened to a (lead, vendor) pair. Only "alerted" sent
    anything; every other state is final too (no backlog is sent later)."""
    ALERTED = "alerted"         # messages queued
    BASELINE = "baseline"       # the vendor already had the lead when alerts started for the source
    OLD_LEAD = "old_lead"       # automatic / upload: arrived before alerts started or > 7 days ago
    ALERTS_OFF = "alerts_off"   # WHATSAPP_ALERTS_ENABLED=false
    VENDOR_OFF = "vendor_off"   # the vendor is paused (and no KOC contact gets these alerts)
    NO_NUMBERS = "no_numbers"   # nobody to send to: no active contact with the toggle on (and the branch)
    NO_TEMPLATE = "no_template" # someone would get it, but its template is off or has no id


# ── Tables ─────────────────────────────────────────────────────────────
class WhatsAppRecipient(SQLModel, table=True):
    __tablename__ = "crm_whatsapp_recipients"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(max_length=100)
    phone_e164: str = Field(max_length=20, unique=True)     # "+919845012345"
    is_active: bool = Field(default=True)
    created_at: datetime
    updated_at: datetime


class WhatsAppTemplate(SQLModel, table=True):
    """One per AlertType. No row: the .env values apply (whatsapp_contacts.env_template)."""
    __tablename__ = "crm_whatsapp_templates"

    alert_type: str = Field(primary_key=True, max_length=30)    # AlertType
    template_id: str = Field(default="", max_length=100)        # the approved KwikEngage template; "" = none
    language: str = Field(default="en", max_length=20)
    enabled: bool = Field(default=False)                        # off = nothing queued for this alert
    updated_by: int | None = None                               # null: seeded from .env
    updated_at: datetime


class WhatsAppContact(SQLModel, table=True):
    """Someone who gets alerts. vendor_id null = KOC / admin; otherwise only alerts about that vendor."""
    __tablename__ = "crm_whatsapp_contacts"
    __table_args__ = (UniqueConstraint("owner_key", "phone_e164", name="uq_crm_whatsapp_contacts_owner_phone"),)

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(max_length=100)
    phone_e164: str = Field(max_length=20)                       # "+919845012345"
    vendor_id: int | None = Field(default=None, foreign_key="crm_vendors.id", index=True)
    owner_key: str = Field(max_length=20)                        # "koc" or "vendor:<id>": a phone once per owner
    all_branches: bool = Field(default=True)
    branch_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))   # when not all_branches
    is_active: bool = Field(default=True)                        # false = paused: kept, gets nothing
    alert_upload_summary: bool = Field(default=True)
    alert_store_visit: bool = Field(default=True)
    alert_vendor_lead: bool = Field(default=False)
    alert_vendor_bulk: bool = Field(default=False)
    # Where it came from (migration from the old number lists), for tracing old message log rows
    legacy_table: str | None = Field(default=None, max_length=40)
    legacy_id: int | None = None
    created_by: int | None = None
    created_at: datetime
    updated_by: int | None = None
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
    """A vendor's "paused" flag: alerts_enabled false = paused (none of its contacts gets any alert;
    their toggles are kept). No row = not paused."""
    __tablename__ = "crm_vendor_alert_settings"

    vendor_id: int = Field(primary_key=True, foreign_key="crm_vendors.id", sa_column_kwargs={"autoincrement": False})
    alerts_enabled: bool = Field(default=True)
    updated_by: int | None = None
    updated_at: datetime


class WhatsAppOwnerSetting(SQLModel, table=True):
    """A non-vendor owner's "paused" flag: today only "dhruva" (none of its contacts gets any alert; their
    toggles are kept). No row = not paused. (Vendors: crm_vendor_alert_settings.)"""
    __tablename__ = "crm_whatsapp_owner_settings"

    owner_key: str = Field(primary_key=True, max_length=20)
    paused: bool = Field(default=False)
    updated_by: int | None = None
    updated_at: datetime


class WhatsAppChangeLog(SQLModel, table=True):
    """Every change to the admin numbers, the vendor numbers and the vendor switches, and every test send."""
    __tablename__ = "crm_whatsapp_change_log"

    id: int | None = Field(default=None, primary_key=True)
    # contact | template | vendor_paused | dhruva_paused; before 2026-12-08: admin_number | vendor_number | vendor_alerts
    kind: str = Field(max_length=20, index=True)
    number_id: int | None = Field(default=None, index=True)   # the contact id (old rows: the old lists' ids)
    vendor_id: int | None = Field(default=None, index=True)
    # added | edited | paused | resumed | removed | test (contacts, templates); paused | unpaused (vendors);
    # old rows also alerts_on | alerts_off
    action: str = Field(max_length=20)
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


class AlertToggles(SQLModel):
    """One switch per alert type (only those sent change, in a PATCH)."""
    model_config = ConfigDict(extra="forbid")
    upload_summary: bool | None = None
    store_visit: bool | None = None
    vendor_lead: bool | None = None
    vendor_bulk: bool | None = None


class ContactCreate(SQLModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    phone: str = Field(description="Any Indian format (9845012345, +91 98450 12345) or +<country code>...")
    owner: Literal["koc", "dhruva", "vendor"] | None = Field(
        default=None, description="Default: vendor when vendor_id is set, else koc. vendor needs vendor_id")
    vendor_id: int | None = Field(default=None, description="The vendor of a vendor contact; null for koc / dhruva")
    all_branches: bool = True
    branch_ids: list[str] = Field(default_factory=list, description="When all_branches is false: Branches page ids")
    is_active: bool = True
    alerts: AlertToggles | None = Field(default=None, description="Default: KOC and Dhruva contacts upload_summary + "
                                                                  "store_visit; vendor contacts all four. Dhruva "
                                                                  "contacts can't have the vendor ones")

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _clean_name(v)


class ContactUpdate(SQLModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    phone: str | None = None
    owner: Literal["koc", "dhruva", "vendor"] | None = None
    vendor_id: int | None = None
    all_branches: bool | None = None
    branch_ids: list[str] | None = None
    is_active: bool | None = None
    alerts: AlertToggles | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return None if v is None else _clean_name(v)


class TemplateUpdate(SQLModel):
    model_config = ConfigDict(extra="forbid")
    template_id: str | None = Field(default=None, max_length=100)
    language: str | None = Field(default=None, min_length=1, max_length=20)
    enabled: bool | None = None


class ContactTestBody(SQLModel):
    model_config = ConfigDict(extra="forbid")
    template: Literal["upload_summary", "store_visit", "vendor_lead", "vendor_bulk"] = "upload_summary"


class TemplateTestBody(SQLModel):
    model_config = ConfigDict(extra="forbid")
    contact_id: int


class OwnerPause(SQLModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool


class VendorPause(SQLModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool
