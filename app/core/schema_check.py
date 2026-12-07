"""Do the database tables match the models?

create_all() (at startup) creates missing tables but never changes an existing one, so a table made by
an older version of the code, or a column a migration adds, can be missing until its migration SQL is
run. Then every query of that model fails with "Unknown column" (a bare 500).

- log_problems(engine), at startup: one ERROR line per table whose columns are missing, with the
  migration that fixes it.
- require(db, table): in endpoints, a 503 naming the migration instead of the 500. A table found
  complete is not checked again by this process (so the check costs nothing once migrated).
"""
import logging
import threading

from fastapi import HTTPException
from sqlalchemy import inspect
from sqlmodel import Session, SQLModel

logger = logging.getLogger(__name__)

# The migration that brings a table to the models' shape
MIGRATIONS = {
    "crm_whatsapp_messages": "migrations/2026-12-04_vendor_whatsapp.sql",
    "crm_vendor_lead_alerts": "migrations/2026-12-07_vendor_lead_alerts_fix.sql",
    "crm_whatsapp_contacts": "migrations/2026-12-08_whatsapp_contacts_templates.sql",
    "crm_whatsapp_templates": "migrations/2026-12-08_whatsapp_contacts_templates.sql",
    "crm_whatsapp_owner_settings": "migrations/2026-12-09_whatsapp_dhruva_owner.sql",
}

_complete: set[tuple[int, str]] = set()     # (engine, table) found complete
_guard = threading.Lock()


def _model_table(name: str):
    import app.models  # noqa: F401  (registers every table)

    return SQLModel.metadata.tables[name]


def missing_columns(bind, name: str) -> list[str] | None:
    """The model's columns the database table lacks ([] = complete); None when the table doesn't exist."""
    inspector = inspect(bind)
    if not inspector.has_table(name):
        return None
    have = {c["name"] for c in inspector.get_columns(name)}
    return [c.name for c in _model_table(name).columns if c.name not in have]


def problems(bind) -> dict[str, list[str]]:
    """{table: its missing columns} over every model table that exists with columns missing."""
    import app.models  # noqa: F401

    out = {}
    for name in sorted(SQLModel.metadata.tables):
        missing = missing_columns(bind, name)
        if missing:
            out[name] = missing
    return out


def hint(name: str) -> str:
    return f"run {MIGRATIONS[name]}" if name in MIGRATIONS else "run its migration SQL (see migrations/)"


def log_problems(bind) -> dict[str, list[str]]:
    try:
        found = problems(bind)
    except Exception:  # noqa: BLE001
        logger.warning("Schema check skipped", exc_info=True)
        return {}
    for name, missing in found.items():
        logger.error("Schema check: table %s lacks columns %s (made by an older version); %s",
                     name, ", ".join(missing), hint(name))
    return found


def require(db: Session, *names: str) -> None:
    """503 (with the migration to run) when one of these tables lacks columns of its model."""
    bind = db.get_bind()
    engine_id = id(getattr(bind, "engine", bind))
    for name in names:
        with _guard:
            if (engine_id, name) in _complete:
                continue
        missing = missing_columns(bind, name)
        if missing:
            raise HTTPException(503, f"The database table {name} is out of date (missing {', '.join(missing)}): "
                                     f"{hint(name)}.")
        if missing is not None:
            with _guard:
                _complete.add((engine_id, name))


def forget() -> None:
    """Tests: check every table again."""
    with _guard:
        _complete.clear()
