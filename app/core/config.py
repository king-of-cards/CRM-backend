import os
from datetime import date, datetime
from typing import Literal
from urllib.parse import quote_plus

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def mysql_url(user: str, password: str, host: str, port: int, name: str) -> str:
    # quote_plus handles special characters like @ or # in the password
    return (
        f"mysql+pymysql://{quote_plus(user)}:{quote_plus(password)}"
        f"@{host}:{port}/{name}?charset=utf8mb4"
    )


def postgres_url(user: str, password: str, host: str, port: int, name: str) -> str:
    return (
        f"postgresql+pg8000://{quote_plus(user)}:{quote_plus(password)}"
        f"@{host}:{port}/{name}"
    )


class Settings(BaseSettings):
    # ENV_FILE selects the env file; ENV_FILE="" disables it (the tests use that)
    model_config = SettingsConfigDict(
        env_file=os.environ.get("ENV_FILE", ".env") or None, extra="ignore"
    )

    APP_NAME: str = "FastAPI RDS Backend"
    DEBUG: bool = False

    # ── Primary database: MySQL (read + write, tables created on startup) ──
    DB_HOST: str = "localhost"
    DB_PORT: int = 3306
    DB_USER: str = "root"
    DB_PASSWORD: str = ""
    DB_NAME: str = "CRM"
    DB_SSL_CA: str | None = None
    DATABASE_URL: str | None = None  # optional full override

    # ── Read-only database: PostgreSQL (SELECT only, never modified) ──
    READ_DB_HOST: str | None = None   # leave empty to disable the read database
    READ_DB_PORT: int = 5432
    READ_DB_USER: str = ""
    READ_DB_PASSWORD: str = ""
    READ_DB_NAME: str = "workflow-db"    # 'postgres' exists on every server; change to your database
    READ_DB_SCHEMA: str = "public"    # PostgreSQL schema the tables live in
    READ_DB_SSL_CA: str | None = None
    READ_DATABASE_URL: str | None = None  # optional full override

    # ── Google Sheets (read-only, through a service account) ──
    GOOGLE_SERVICE_ACCOUNT_FILE: str | None = None
    # Short name -> sheet id, as JSON in .env: GOOGLE_SHEETS={"whatsapp": "1DAnp5..."}
    GOOGLE_SHEETS: dict[str, str] = {}
    GOOGLE_SHEET_CACHE_SECONDS: int = 60
    GOOGLE_SHEETS_SYNC_MINUTES: int = 5   # copy sheets into the database this often; 0 = off

    # ── Kwik Engage contacts (app/services/kwik_sync.py) ──
    # The Kwik Engage campaign sheet (shared as Viewer with the same service account). Only the tab
    # KWIK_SHEET_TAB is read; it is copied into crm_kwik_contacts (one row per phone, last 10 digits).
    # Empty KWIK_SHEET_ID = no Kwik sync (the "already with KOC" check then skips Kwik).
    KWIK_SHEET_ID: str = "1pirWsPwgJX9_GI914Mcbf6favOZ4vIXZK-QJn1lRiTo"
    KWIK_SHEET_TAB: str = "Sheet1"
    # Background sync (the only one: uploads never wait for it); 0 = off
    KWIK_SYNC_MINUTES: int = Field(default=10, ge=0)
    # GET /already-with-koc/stats flags the Kwik contacts "stale" when the last successful sync is older
    KWIK_STALE_MINUTES: int = Field(default=60, ge=1)
    # Statuses (any case) that make a phone "already with KOC"; other rows (failed) are synced but
    # never block. Comma-separated in .env: KWIK_BLOCKING_STATUSES=accepted,delivered,seen
    KWIK_BLOCKING_STATUSES: str = "accepted,delivered,seen"
    # "Already with KOC" stats: new saved leads are counted from this India day (the day the check
    # went live; older leads were never checked). Set it to the deployment day.
    ALREADY_WITH_KOC_FROM: date = date(2026, 12, 3)

    # Auth. JWT_SECRET_KEY has no default on purpose: the app refuses to start without it.
    JWT_SECRET_KEY: str = Field(min_length=32)
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15

    # Refresh tokens: HttpOnly cookie, rotated on every use
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=7, ge=1)
    REFRESH_TOKEN_MAX_LIFETIME_DAYS: int = Field(default=30, ge=1)  # hard limit per session family
    # A token rotated this recently may be used again (parallel tabs); 0 disables the grace window
    REFRESH_REUSE_GRACE_SECONDS: int = Field(default=30, ge=0)
    REFRESH_COOKIE_NAME: str = "koc_refresh"
    REFRESH_COOKIE_SECURE: bool = True
    REFRESH_COOKIE_SAMESITE: Literal["lax", "strict", "none"] = "lax"

    # Frontend origins allowed to call the API (CORS) and to use the refresh cookie (CSRF check)
    CORS_ORIGINS: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]

    # FALLBACK ONLY, while the crm_partner_rules table has no rows (admins now edit the partner rules:
    # /api/v1/assignment-rules, app/services/assignment_rules.py): spin gift leads (Other wedding
    # services names "Wedding Gifts & Return Gifts") also go to the active vendor with this name
    # (case-insensitive exact match)
    WEDDING_GIFTS_VENDOR_NAME: str = Field(default="Kraftyz", min_length=1, max_length=100)
    # Spin cut-off (an India date, YYYY-MM-DD): workflow spin rows created before it are hidden from
    # spin everywhere; CRM-uploaded spin leads are always shown (see spin_leads.spin_filter)
    SPIN_LIVE_FROM: date = date(2026, 11, 21)
    # FALLBACK ONLY (as WEDDING_GIFTS_VENDOR_NAME): spin gift leads received on or after this moment
    # (India time, YYYY-MM-DDTHH:MM:SS) also go to the gifts vendor; older gift leads don't
    WEDDING_GIFTS_FROM: datetime = datetime(2026, 11, 21, 0, 0, 0)
    # Cached answers are kept until their data changes (app/core/data_version.py); the data version
    # itself is re-read at most this often (seconds; 0 = on every request). The app's own changes
    # reset it at once.
    DATA_VERSION_REUSE_SECONDS: float = 3
    # Background cache warm-up (app/services/sync_scheduler.warm_loop): checks the data versions every
    # N seconds (at least 30) and rebuilds the vendor assignment map and the spin list's first page only
    # when the data really changed; one server process at a time (MySQL GET_LOCK). 0 = off
    CACHE_WARM_SECONDS: int = Field(default=30, ge=0)
    # FALLBACK ONLY, while the crm_vendor_service_conditions table has no rows (admins now edit the
    # conditions: /api/v1/assignment-rules): spin leads go AUTOMATICALLY to a vendor named here only when
    # the lead's Other wedding services name one of its services (case-insensitive, whole words, e.g.
    # "photography" matches "Photography & Videography"). Vendors not named: no condition. JSON in .env.
    SPIN_VENDOR_SERVICES: dict[str, list[str]] = {
        "Phodeo": ["photography", "videography"],
        "OHP": ["photography", "videography"],
        "RJ": ["photography", "videography", "not interested"],
    }

    # ── WhatsApp alerts through KwikEngage (app/services/whatsapp_alerts.py) ──
    # Master switch: false = vendor leads queue no alerts (the test send still works)
    WHATSAPP_ALERTS_ENABLED: bool = False
    KWIKENGAGE_BASE_URL: str = "https://api.kwikengage.ai/send-message/v2"
    KWIKENGAGE_API_KEY: str = ""   # secret: only in .env, never in Git
    # Approved template ids (parameter order: app/services/whatsapp_contacts.PARAMETERS). These and the
    # language only SEED crm_whatsapp_templates at the first start (a missing row); then the app's
    # templates count (app/services/whatsapp_contacts.py). Who gets them: the contacts, in the app.
    # Upload summary, on every Vendor -> KOC / Dhruva -> KOC upload and single add: {{1}} vendor (or
    # "Dhruva") {{2}} leads shared {{3}} already with KOC {{4}} uploaded to the CRM
    KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID: str = ""
    # Store visit, when a shared lead's phone spins at a store: {{1}} vendor (or "Dhruva")
    # {{2}} "<lead name>, <phone>" {{3}} branch {{4}} visit date
    KWIKENGAGE_VISIT_TEMPLATE_ID: str = ""
    # When a KOC -> Vendors lead is assigned to a vendor. Per lead: {{1}} vendor {{2}} lead name
    # {{3}} phone {{4}} city {{5}} source {{6}} date. Summary: {{1}} date {{2}} vendor {{3}} number of
    # leads {{4}} per source (e.g. "Spin 3, Wedding 1")
    KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID: str = ""
    KWIKENGAGE_VENDOR_BULK_TEMPLATE_ID: str = ""
    KWIKENGAGE_TEMPLATE_LANGUAGE: str = "en"
    # How "to" is sent: digits = 919845012345, e164 = +919845012345
    KWIKENGAGE_PHONE_FORMAT: Literal["digits", "e164"] = "digits"
    KWIKENGAGE_TIMEOUT_SECONDS: float = Field(default=15, gt=0)
    # The background sender checks the queue this often; 0 = off
    WHATSAPP_WORKER_SECONDS: int = Field(default=15, ge=0)
    # Looks for leads newly assigned to vendors (automatic rules) and for store visits of shared leads
    # this often, and after each sheet sync; 0 = off: only the manual assignments and uploads alert
    # (app/services/vendor_alerts.py, shared_lead_alerts.py)
    VENDOR_ALERT_SCAN_SECONDS: int = Field(default=120, ge=0)
    # Seeds the vendor_lead / vendor_bulk templates on (with their ids) or off at the first start; then
    # they are switched in the app. Both off = no vendor "new lead assigned" alerts at all (vendor_alerts.py)
    VENDOR_ASSIGNMENT_ALERTS_ENABLED: bool = False
    # Secret part of the delivery webhook URL given to KwikEngage:
    #   https://<your domain>/api/v1/whatsapp-alerts/webhook/delivery?token=<this>
    # Empty = the webhook is off.
    KWIKENGAGE_WEBHOOK_TOKEN: str = ""

    @model_validator(mode="after")
    def _check_auth_settings(self):
        if "*" in self.CORS_ORIGINS:
            raise ValueError("CORS_ORIGINS must list explicit origins (credentials are allowed)")
        if self.REFRESH_COOKIE_SAMESITE == "none" and not self.REFRESH_COOKIE_SECURE:
            raise ValueError("REFRESH_COOKIE_SAMESITE=none requires REFRESH_COOKIE_SECURE=true")
        return self

    @property
    def kwik_blocking_statuses(self) -> frozenset[str]:
        return frozenset(s.strip().lower() for s in self.KWIK_BLOCKING_STATUSES.split(",") if s.strip())

    @property
    def sqlalchemy_url(self) -> str:
        if self.DATABASE_URL:
            return self.DATABASE_URL
        return mysql_url(self.DB_USER, self.DB_PASSWORD, self.DB_HOST, self.DB_PORT, self.DB_NAME)

    @property
    def read_db_enabled(self) -> bool:
        return bool(self.READ_DATABASE_URL or self.READ_DB_HOST)

    @property
    def read_sqlalchemy_url(self) -> str:
        if self.READ_DATABASE_URL:
            return self.READ_DATABASE_URL
        return postgres_url(
            self.READ_DB_USER, self.READ_DB_PASSWORD,
            self.READ_DB_HOST or "", self.READ_DB_PORT, self.READ_DB_NAME,
        )


settings = Settings()