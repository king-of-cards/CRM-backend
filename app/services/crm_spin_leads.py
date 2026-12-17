"""Spin leads added or imported in the CRM (MySQL crm_spin_leads), merged into GET /spin-leads.

The workflow leads are filtered, sorted and paged in PostgreSQL. The CRM's own spin leads are
few, so they are loaded from MySQL and filtered and sorted here with the same rules, then
listed before the workflow leads:

    [ CRM spin leads, sorted ] + [ workflow spin leads, sorted ]

Paging runs over that combined list, so every lead appears exactly once across the pages
(and in an export that walks all pages), and "total" counts both.

Every CRM spin lead is listed in spin, whatever its date (the spin cut-off, SPIN_LIVE_FROM, only
hides workflow rows), so the history can be uploaded. A lead whose otherWeddingServices names
"Wedding Gifts & Return Gifts" is a gift lead: same list, other automatic vendor (lead_crm.lead_rules).
KOC -> Dhruva (koc_to_dhruva) never includes CRM spin leads: its own uploaded rows
(crm_koc_dhruva_leads, the same columns) are read with the same helpers (flow "koc_to_dhruva"),
and every one of them is listed (the budget / quantity rule is only shown).
"""
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Any

from sqlmodel import Session, select

from app.models.crm_spin_lead import CrmSpinLead
from app.models.koc_dhruva_lead import KocDhruvaLead

# Same names and rules as app/api/v1/endpoints/spin_leads.py
PINCODE_FIELD_NAMES = ("pincode", "pin", "zipcode", "postalcode")
BUDGET_FIELD_NAMES = ("estimatedbudgetpercard", "servicebudget", "budget")
RANGE_SORT_KEYS = {"estimatedBudgetPerCard", "serviceBudget"}
_COLUMNS = ("name", "email", "phone", "occasion", "source", "campaign_id", "customer_id", "branch_id", "consent_at", "created_at")
_SEARCH_COLUMNS = ("name", "email", "phone", "occasion", "source")   # text columns, as PostgreSQL searches
_RANGE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)")
JSON_PREFIX = "additional_details."


@lru_cache(maxsize=4096)
def _norm_name(name: str) -> str:
    return "".join(ch for ch in name.lower().split(".")[-1] if ch.isalnum())


def _details(lead: CrmSpinLead) -> dict[str, Any]:
    return lead.additional_details if isinstance(lead.additional_details, dict) else {}


def _text(value: Any) -> str:
    """A value as PostgreSQL's ->> / CAST(... AS TEXT) would give it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _named_value(lead: CrmSpinLead, wanted_names: tuple[str, ...]) -> str | None:
    """First column / additional_details key with one of these names (column wins), as text."""
    details = _details(lead)
    for wanted in wanted_names:
        for col in _COLUMNS:
            if _norm_name(col) == wanted:
                value = getattr(lead, col)
                return None if value is None else _text(value)
        for key, value in details.items():
            if _norm_name(key) == wanted:
                return None if value is None else _text(value)
    return None


def is_gift(lead: CrmSpinLead) -> bool:
    """A gift lead (see the module docstring)."""
    from app.api.v1.endpoints.spin_leads import is_gift_details

    return is_gift_details(_details(lead))


def services_of(lead: CrmSpinLead) -> str | None:
    """The lead's Other wedding services (otherWeddingServices, "A, B"), as text: the service rule
    (lead_crm.services_allow)."""
    from app.api.v1.endpoints.spin_leads import GIFT_KEY

    value = _details(lead).get(GIFT_KEY)
    return None if value is None else _text(value)


def main_service_of(lead: CrmSpinLead) -> str | None:
    """The lead's main service (details "service", e.g. "Return Gifts"), as text: matched by the service
    rule together with the Other wedding services (lead_crm.rule_services)."""
    from app.api.v1.endpoints.spin_leads import MAIN_SERVICE_KEY

    value = _details(lead).get(MAIN_SERVICE_KEY)
    return None if value is None else _text(value)


def koc_reason(lead: CrmSpinLead) -> str | None:
    """"budget", "quantity" or None: why the lead is (or isn't) a KOC -> Dhruva lead."""
    from app.api.v1.endpoints.spin_leads import koc_reason as reason_of

    return reason_of(_details(lead))


def _model(flow: str | None):
    """spin (or None): crm_spin_leads; koc_to_dhruva: its uploaded rows (crm_koc_dhruva_leads)."""
    return KocDhruvaLead if flow == "koc_to_dhruva" else CrmSpinLead


def _in_flow(lead, flow: str | None) -> bool:
    """Every row of the flow's table is listed (archived ones are left out by the callers)."""
    return True


def _like(term: str, text: str) -> bool:
    return term.casefold() in text.casefold()


def _key_set(keys) -> frozenset[str]:
    """The keys as text (matching() converts them once, not once per lead)."""
    return keys if isinstance(keys, frozenset) else frozenset(str(i) for i in keys)


def _matches(lead: CrmSpinLead, search: str, branch: str | None, flt: dict) -> bool:
    if search:                                # as spin_leads._search_condition
        from app.services.lead_filters import phone_matches

        skip = "otherWeddingServices" if flt.get("search_skip_services") else None   # vendors: own services only
        texts = [_text(getattr(lead, c, None)) for c in _SEARCH_COLUMNS] + [
            _text(v) for k, v in _details(lead).items() if k != skip]
        if not (any(_like(search, t) for t in texts) or phone_matches(getattr(lead, "phone", None), search)
                or str(getattr(lead, "branch_id", None)) in (flt.get("search_branch_ids") or ())
                or lead.lead_key in (flt.get("search_service_keys") or ())):
            return False
    if branch not in (None, "") and str(lead.branch_id) != str(branch):
        return False
    if flt.get("pincode"):
        pin = _named_value(lead, PINCODE_FIELD_NAMES) or ""
        if not pin.casefold().startswith(str(flt["pincode"]).casefold()):
            return False
    if flt.get("budget") and _named_value(lead, BUDGET_FIELD_NAMES) != str(flt["budget"]):
        return False
    if flt.get("ids_in") is not None and lead.lead_key not in _key_set(flt["ids_in"]):
        return False
    if flt.get("ids_not_in") and lead.lead_key in _key_set(flt["ids_not_in"]):
        return False
    if flt.get("created_from") is not None:          # arrival in a period (naive UTC bounds)
        created = lead.created_at.replace(tzinfo=None) if lead.created_at else None
        if created is None or not (flt["created_from"] <= created < flt["created_to"]):
            return False
    if flt.get("origins") and lead.origin not in flt["origins"]:
        return False
    if flt.get("other_services") and not _like(flt["other_services"], _text(_details(lead).get("otherWeddingServices"))):
        return False
    if flt.get("occasion") and not _like(flt["occasion"], _text(_details(lead).get("occasionType"))):
        return False
    if flt.get("quantity_min") is not None or flt.get("quantity_max") is not None:
        from app.api.v1.endpoints.spin_leads import first_number
        quantity = first_number(_details(lead).get("quantityRequired"))
        if quantity is None:
            return False
        if flt.get("quantity_min") is not None and quantity < flt["quantity_min"]:
            return False
        if flt.get("quantity_max") is not None and quantity > flt["quantity_max"]:
            return False
    if flt.get("reason") and koc_reason(lead) != flt["reason"]:
        return False
    if flt.get("event_from") is not None or flt.get("event_to") is not None:
        event = str(_details(lead).get("occasionDate") or "")[:10]       # YYYY-MM-DD
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", event):
            return False
        if flt.get("event_from") is not None and event < flt["event_from"]:
            return False
        if flt.get("event_to") is not None and event > flt["event_to"]:
            return False
    return True


def _sort_value(lead: CrmSpinLead, sort: str) -> Any:
    """Comparable value, or None (always listed last, like NULLS LAST)."""
    if sort.startswith(JSON_PREFIX):
        key = sort[len(JSON_PREFIX):]
        value = _details(lead).get(key)
        if key in RANGE_SORT_KEYS:
            m = _RANGE_RE.match(_text(value))
            return (0, float(m.group(1))) if m else None
    elif sort == "id":
        return (0, lead.id or 0)
    else:
        value = getattr(lead, sort, None)
    return comparable(value)


def comparable(value: Any) -> Any:
    """A sort value as a comparable tuple, or None (always listed last, like NULLS LAST): numbers,
    then dates and times (UTC), then text (any case). Used for CRM leads and for the workflow rows'
    sort values, so spin_leads.merged_page can sort both together."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return (0, int(value))
    if isinstance(value, (int, float, Decimal)):
        return (0, float(value))
    if isinstance(value, datetime):
        if value.tzinfo:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return (1, value.isoformat())
    if isinstance(value, date):
        return (1, value.isoformat())
    return (2, _text(value).casefold())


def matching(
    session: Session,
    search: str | None,
    sort: str | None,
    order: str,
    branch: str | None,
    flt: dict | None,
    flow: str | None = "spin",
) -> list[CrmSpinLead]:
    """CRM leads of the view that pass the list's filters, in the list's sort order (spin: CRM spin
    leads; koc_to_dhruva: its uploaded rows)."""
    term = (search or "").strip()
    model = _model(flow)
    flt = dict(flt or {})
    for name in ("ids_in", "ids_not_in"):            # thousands of keys: one set, not one per lead
        if flt.get(name) is not None:
            flt[name] = _key_set(flt[name])
    leads = [lead for lead in active(session, flow) if _matches(lead, term, branch, flt)]   # same rows, same order
    desc = order == "desc"
    leads.sort(key=lambda lead: lead.id or 0, reverse=desc)         # tie-break, as the primary key
    if sort:
        with_value = [lead for lead in leads if _sort_value(lead, sort) is not None]
        without = [lead for lead in leads if _sort_value(lead, sort) is None]
        with_value.sort(key=lambda lead: _sort_value(lead, sort), reverse=desc)   # stable: keeps id order
        leads = with_value + without
    return leads


def active(session: Session, flow: str | None = "spin") -> list[CrmSpinLead]:
    """CRM rows of the view that count (archived ones are hidden from lists, counts and exports).
    flow koc_to_dhruva: its uploaded rows."""
    from app.core import request_memo

    model = _model(flow)

    def load(s: Session) -> list:
        return [lead for lead in s.exec(select(model).where(model.is_deleted == False))  # noqa: E712
                if _in_flow(lead, flow)]

    if not request_memo.active():
        return load(session)                  # writes, scripts: straight from the database
    return list(request_memo.get(("crm_spin_leads.active", flow, session), lambda: _kept(session, model, flow, load)))


def _kept(session: Session, model, flow: str | None, load) -> list:
    """GET requests: the rows kept until the table changes (data_version), loaded in a session of
    their own (detached_rows), so they are shared read-only and never touch the request's session."""
    from app.core import data_version, response_cache

    table = model.__tablename__
    return response_cache.get_versioned(
        ("access", "crm_spin_leads.active", table, flow), lambda: data_version.version(session, (table,)),
        lambda: detached_rows(session, load))


def detached_rows(session: Session, load) -> list:
    """load(s) in the request's loader session (one per GET request and database, closed when the
    request ends), then detach the rows (every column already loaded): they belong to no session
    and are only read, so they can be shared."""
    from app.core import request_memo

    bind = session.get_bind()

    def open_loader() -> Session:
        own = Session(bind)
        request_memo.on_end(own.close)
        return own

    own = request_memo.get(("loader_session", bind), open_loader) if request_memo.active() else None
    if own is None:                           # (not used outside requests)
        with Session(bind) as temporary:
            rows = list(load(temporary))
        return rows
    rows = list(load(own))
    own.expunge_all()
    return rows


def pincode_of(lead: CrmSpinLead) -> str | None:
    return _named_value(lead, PINCODE_FIELD_NAMES)


def _out_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def to_item(lead: CrmSpinLead, columns: list[dict]) -> dict:
    """The lead in the same shape as a workflow row: one key per entry in `columns`."""
    details = _details(lead)
    item: dict[str, Any] = {}
    for meta in columns:
        name = meta["name"]
        if meta.get("json_field"):
            value = details.get(meta["key"])
            item[name] = json.dumps(value, separators=(",", ":"), ensure_ascii=False) if isinstance(value, (dict, list)) else value
        elif name == "id":
            item[name] = lead.lead_key
        else:
            item[name] = _out_value(getattr(lead, name, None)) if name in _COLUMNS else None
    item["origin"] = lead.origin
    return item
