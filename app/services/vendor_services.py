"""Vendor-specific "Other wedding services" (spin): a vendor login sees only the services its own rules
match; admins, Dhruva and view-only logins see everything.

A vendor's services (its Terms), matched as the assignment matches them:
  - its service condition keywords (crm_vendor_service_conditions, an active row; while that table has
    no rows, SPIN_VENDOR_SERVICES), matched as whole words, any case (assignment_rules.terms_allow):
    "photography" covers "Photography & Videography";
  - the keywords of its partner rules, any dates (crm_partner_rules; while that table has no rows, the
    gifts setting), matched anywhere in the service, any case: "Wedding Gifts & Return Gifts".

What a vendor login sees of a lead's value (visible): only the services that match its Terms, plus
"Not Interested", which every vendor always sees. The lead's main service (details "service", e.g.
"Gift Hampers") counts too: when it matches, it is shown first (unless it is already one of them).
When none of the services match, main service included (assigned by hand, or a vendor with no
condition and no partner rule), the whole value is shown. The main Service column is never changed.

Where (spin only, vendor logins): the list and the lead panel (the list item's Other wedding services
value), the export (the same items), the filter options (other_services: the services of what its own
leads show), the Other services filter and the search (both match only what the vendor sees).
"""
from dataclasses import dataclass
from typing import Any

from sqlmodel import Session

NEVER_HIDDEN = ("not interested",)        # whole words, any case: every vendor sees it


@dataclass(frozen=True)
class Terms:
    condition: tuple[str, ...] | None     # whole words; None = no condition
    partners: tuple[str, ...]             # casefolded, anywhere in the service


@dataclass(frozen=True)
class View:
    """What one vendor login may see: the services matching its own Terms."""
    own: Terms


def restricted_vendor(viewer) -> int | None:
    """The vendor id whose view this viewer gets, or None (admins, Dhruva, view-only)."""
    from app.services.lead_crm import viewer_copy

    return viewer_copy(viewer)


def _terms(vendor, rules) -> Terms | None:
    """A vendor's services from the rules in force (assignment_rules.rules), or None: it names none."""
    from app.services import lead_crm

    if rules.conditions is None:
        condition = lead_crm.vendor_services(vendor.name)
    else:
        condition = rules.conditions.get(vendor.id)
    condition = tuple(k for k in (condition or ()) if k and k.strip()) if condition is not None else None
    name = vendor.name.strip().casefold()
    partners = tuple(dict.fromkeys(
        kw for kw, vid, vname, _start, _end in rules.partners
        if kw and (vid == vendor.id or (vid is None and (vname or "").strip().casefold() == name))))
    if not condition and not partners:
        return None
    return Terms(condition or None, partners)


def terms_for(db: Session, vendor_id: int | None) -> Terms | None:
    """One vendor's own services, or None (no vendor, or a vendor naming none)."""
    if vendor_id is None:
        return None
    from app.models.vendor import Vendor
    from app.services import assignment_rules

    vendor = db.get(Vendor, vendor_id)
    return _terms(vendor, assignment_rules.rules(db)) if vendor is not None else None


def view_for(db: Session, vendor_id: int | None) -> View | None:
    """The view of a vendor login, or None: no restriction (not a vendor, or a vendor naming no services)."""
    terms = terms_for(db, vendor_id)
    return View(terms) if terms is not None else None


def belongs(terms: Terms | None, service: str) -> bool:
    """Does this one service match a vendor with these terms?"""
    if terms is None:
        return False
    from app.services.assignment_rules import norm_keyword, terms_allow

    if terms.condition and terms_allow(terms.condition, service):
        return True
    text = norm_keyword(service)
    return any(kw in text for kw in terms.partners)


def _always(service: str) -> bool:
    from app.services.assignment_rules import terms_allow

    return terms_allow(NEVER_HIDDEN, service)


def shows(view: View | None, service: str) -> bool:
    """Is this one service kept for this vendor login (when at least one of the lead's services matches)?"""
    return view is None or _always(service) or belongs(view.own, service)


def visible(view: View | None, value: Any, main: Any = None) -> Any:
    """An Other wedding services value ("A, B") as this vendor login sees it: the main service when it is
    one of its own (first, unless already listed), then its own services and Not Interested; none of its
    own (or nothing changed): the value as it is."""
    if view is None:
        return value
    from app.api.v1.endpoints.spin_leads import split_services

    parts = split_services(value) if value is not None else []
    main_text = str(main).strip() if main is not None else ""
    main_own = bool(main_text) and belongs(view.own, main_text)
    if not main_own and not any(belongs(view.own, s) for s in parts):
        return value
    kept = [s for s in parts if shows(view, s)]
    if main_own and main_text.casefold() not in {s.casefold() for s in parts}:
        kept.insert(0, main_text)
    elif len(kept) == len(parts):
        return value
    return ", ".join(kept)


def matches(view: View | None, value: Any, term: str, main: Any = None) -> bool:
    """What the vendor sees of the value contains `term` (any case): the Other services filter and the search."""
    shown = visible(view, value, main)
    return bool(shown) and term.casefold() in str(shown).casefold()


def _row_values(row) -> tuple[Any, Any]:
    """(Other wedding services, main service) of a vendors._spin_rows row."""
    return (row[7] if len(row) > 7 else None), (row[9] if len(row) > 9 else None)


def keys_matching(db: Session, keys: set[str] | None, view: View | None, term: str) -> set[str]:
    """Spin lead keys (among `keys`, None = all) whose value, as the vendor sees it, contains `term`."""
    from app.api.v1.endpoints.vendors import _spin_rows

    out = set()
    for row in _spin_rows(db):
        key = str(row[0])
        value, main = _row_values(row)
        if (keys is None or key in keys) and matches(view, value, term, main):
            out.add(key)
    return out


def service_counts(db: Session, keys: set[str], view: View | None) -> dict[str, int]:
    """{service: leads} over these spin leads, as the vendor sees them (the filter options)."""
    from app.api.v1.endpoints.spin_leads import split_services
    from app.api.v1.endpoints.vendors import _spin_rows

    counts: dict[str, int] = {}
    for row in _spin_rows(db):
        if str(row[0]) in keys:
            for service in split_services(visible(view, *_row_values(row))):
                counts[service] = counts.get(service, 0) + 1
    return counts
