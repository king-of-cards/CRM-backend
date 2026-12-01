"""WhatsApp alerts (KwikEngage): who gets them, and every message queued for them.

Not to be confused with app/models/whatsapp_lead.py (leads that come in from the WhatsApp sheet).

  crm_whatsapp_recipients   the predefined list of numbers that get an alert when a vendor adds leads
  crm_whatsapp_messages     the outbox: one row per message per recipient. Requests only add rows;
                            the background worker (app/services/whatsapp_worker.py) sends them and
                            records the result, retrying when KwikEngage is down.

All datetimes are timezone-aware UTC (SQLModel stores them as UTC), from whatsapp_alerts.utcnow().
"""
from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, field_validator
from sqlalchemy import JSON, Column, Index, Text
from sqlmodel import Field, SQLModel


class MessageStatus:
    PENDING = "pending"     # waiting for the worker (also: waiting for the next retry)
    SENDING = "sending"     # a worker claimed it and is calling KwikEngage
    SENT = "sent"           # KwikEngage accepted it (2xx)
    FAILED = "failed"       # gave up: a permanent error, or out of retries


class MessageKind:
    VENDOR_LEAD = "vendor_lead"     # one lead added: the per-lead template
    VENDOR_BULK = "vendor_bulk"     # several leads uploaded at once: the summary template
    TEST = "test"                   # POST /whatsapp-alerts/test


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
    # Recipient as it was when queued (the recipient may be edited or deleted later)
    recipient_id: int | None = None                          # no foreign key: the log outlives recipients
    recipient_name: str = Field(max_length=100)
    to_phone: str = Field(max_length=20)                     # E.164
    template_id: str = Field(max_length=100)
    language: str = Field(max_length=20)
    parameters: list[str] = Field(default_factory=list, sa_column=Column(JSON))   # {{1}}, {{2}}, ...
    # What triggered it
    source: str | None = Field(default=None, max_length=30)  # "vendor_to_koc"
    lead_id: int | None = None                               # per-lead messages only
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
    template: Literal["lead", "bulk"] = Field(
        default="lead", description="lead: the per-lead template; bulk: the bulk-upload template")
