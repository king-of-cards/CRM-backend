"""Kwik Engage contacts: one row per phone of the Kwik Engage campaign sheet (tab Sheet1), copied by
app/services/kwik_sync.py. Used by the "already with KOC" upload check (app/services/already_with_koc.py).

Every sheet row is synced, whatever its status; `statuses` keeps, per status, the earliest send and its
campaign, so the check can decide which statuses block (KWIK_BLOCKING_STATUSES) without a new sync.
Phones that disappear from the sheet are kept (KOC has messaged them). All datetimes are UTC.
"""
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel

NAME_MAX, STATUS_MAX, CAMPAIGN_MAX, SOURCE_MAX = 200, 30, 300, 100


class KwikContact(SQLModel, table=True):
    __tablename__ = "crm_kwik_contacts"

    id: int | None = Field(default=None, primary_key=True)
    phone: str = Field(max_length=10, unique=True)                # last 10 digits
    name: str | None = Field(default=None, max_length=NAME_MAX)   # of the latest send
    status: str | None = Field(default=None, max_length=STATUS_MAX)       # latest send's status
    campaign: str | None = Field(default=None, max_length=CAMPAIGN_MAX)   # latest send's campaign
    source: str | None = Field(default=None, max_length=SOURCE_MAX)       # latest send's Source
    # {status (lower case): {"at": earliest Sent At (ISO, UTC) or null, "campaign": that send's campaign}}
    statuses: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    first_seen_at: datetime | None = None                         # earliest Sent At of any row
    last_seen_at: datetime | None = None                          # latest Sent / Delivered / Seen At
    sheet_rows: int = 0                                           # rows of this phone in the sheet
    row_hash: str = Field(max_length=40)                          # detects changes between syncs
    synced_at: datetime                                           # last sync that changed the row
