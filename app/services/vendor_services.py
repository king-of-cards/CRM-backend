"""Vendor-specific "Other wedding services" (spin): a vendor login doesn't see the services that belong to
ANOTHER vendor; admins and view-only logins see everything.

A vendor's services (its Terms):
  - its service condition keywords (crm_vendor_service_conditions, an active row; while that table has
    no rows, SPIN_VENDOR_SERVICES), matched as whole words, any case (assignment_rules.terms_allow):
    "photography" covers "Photography & Videography";
  - the keywords of its partner rules, any dates (crm_partner_rules; while that table has no rows, the
    gifts setting), matched anywhere in the service, any case: "Wedding Gifts & Return Gifts".

What a vendor login sees of a lead's value (visible): each service, unless it belongs to another
(active) vendor and not to this one. "Not Interested" is never hidden. A service no vendor names (e.g.
Wedding Decor) stays. When that would leave nothing, the original value is shown instead.

Where (spin only, vendor logins): the list and the lead panel (the list item's Other wedding services
value), the export (the same items), the filter options (other_services: the services of what its own
leads show), the Other services filter and the search (both match only what the vendor sees).
"""
from dataclasses import dataclass
from typing import Any

from sqlmodel import Session

NEVER_HIDDEN = ("not interested",)        # whole words, any case


@dataclass(frozen=True)
class Terms:
    condition: tuple[str, ...] | None     # whole words; None = no condition
    partners: tuple[str, ...]             # casefolded, anywhere in the service


@dataclass(frozen=True)
class View:
    """What one vendor login may see: its own Terms (None: it has none) and the other vendors' Terms."""
    own: Terms | None
    others: tuple[Terms, ...]


def restricted_vendor(viewer) -> int | None:
    """The vendor id whose view this viewer gets, or None (admins, view-only)."""
    from app.services.lead_crm import viewer_copy

    return viewer_copy(viewer)


def _terms(vendor, rules) -> Terms | None:
    """A vendor's services from the rules in force (assignment_rules.rules), or None: it names none."""
    from app.services import lead_crm

    if rules.conditions is None:
        condition = lead_crm.vendor_services(vendor.name)
    else:
        condition = rules.conditions.get(vendor.id)
    name = vendor.name.strip().casefold()
    partners = tuple(dict.fromkeys(
        kw for kw, vid, vname, _start, _end in rules.partners
        if kw and (vid == vendor.id or (vid is None and (vname or "").strip().casefold() == name))))
    if condition is None and not partners:
        return None
    return Terms(tuple(condition) if condition is not None else None, partners)


def terms_for(db: Session, vendor_id: int | None) -> Terms | None:
    """One vendor's own services, or None (no vendor, or a vendor naming none)."""
    if vendor_id is None:
        return None
    from app.models.vendor import Vendor
    from app.services import assignment_rules

    vendor = db.get(Vendor, vendor_id)
    return _terms(vendor, assignment_rules.rules(db)) if vendor is not None else None


def view_for(db: Session, vendor_id: int | None) -> View | None:
    """The view of a vendor login, or None: no restriction (not a vendor, or no other vendor names a service)."""
    if vendor_id is None:
        return None
    from app.services import assignment_rules, lead_crm

    rules = assignment_rules.rules(db)
    active, by_id = lead_crm.vendor_snapshot(db)
    others = tuple(t for v in active if v.id != vendor_id for t in [_terms(v, rules)] if t is not None)
    if not others:
        return None
    vendor = by_id.get(vendor_id)
    return View(_terms(vendor, rules) if vendor is not None else None, others)


def belongs(terms: Terms | None, service: str) -> bool:
    """Does this one service belong to a vendor with these terms?"""
    if terms is None:
        return False
    from app.services.assignment_rules import norm_keyword, terms_allow

    if terms.condition and terms_allow(terms.condition, service):
        return True
    text = norm_keyword(service)
    return any(kw in text for kw in terms.partners)


def shows(view: View | None, service: str) -> bool:
    """May this vendor login see this one service (before the "nothing left" rule)?"""
    if view is None:
        return True
    from app.services.assignment_rules import terms_allow

    if terms_allow(NEVER_HIDDEN, service) or belongs(view.own, service):
        return True
    return not any(belongs(other, service) for other in view.others)


def visible(view: View | None, value: Any) -> Any:
    """An Other wedding services value ("A, B") as this vendor login sees it: without the other vendors'
    services; nothing left (or nothing hidden): the value as it is."""
    if view is None or value is None:
        return value
    from app.api.v1.endpoints.spin_leads import split_services

    parts = split_services(value)
    kept = [s for s in parts if shows(view, s)]
    if not kept or len(kept) == len(parts):
        return value
    return ", ".join(kept)


def matches(view: View | None, value: Any, term: str) -> bool:
    """What the vendor sees of the value contains `term` (any case): the Other services filter and the search."""
    shown = visible(view, value)
    return bool(shown) and term.casefold() in str(shown).casefold()


def keys_matching(db: Session, keys: set[str] | None, view: View | None, term: str) -> set[str]:
    """Spin lead keys (among `keys`, None = all) whose value, as the vendor sees it, contains `term`."""
    from app.api.v1.endpoints.vendors import _spin_rows

    out = set()
    for row in _spin_rows(db):
        key = str(row[0])
        if (keys is None or key in keys) and matches(view, row[7] if len(row) > 7 else None, term):
            out.add(key)
    return out


def service_counts(db: Session, keys: set[str], view: View | None) -> dict[str, int]:
    """{service: leads} over these spin leads, as the vendor sees them (the filter options)."""
    from app.api.v1.endpoints.spin_leads import split_services
    from app.api.v1.endpoints.vendors import _spin_rows

    counts: dict[str, int] = {}
    for row in _spin_rows(db):
        if str(row[0]) in keys:
            for service in split_services(visible(view, row[7] if len(row) > 7 else None)):
                counts[service] = counts.get(service, 0) + 1
    return counts
