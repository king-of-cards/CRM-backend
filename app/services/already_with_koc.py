""""Already with KOC": a new Vendor -> KOC or Dhruva -> KOC lead whose phone KOC already has is not saved.

Applies only to new uploads (preview and bulk save) and single adds; leads already saved are never
checked, changed or logged. Phones are compared by their last 10 digits. KOC "has" a phone when it is:
  kwik             a Kwik Engage contact (crm_kwik_contacts) with a send in KWIK_BLOCKING_STATUSES
                   (accepted, delivered, seen; failed sends never count), any date
  spin             a workflow spin_lead row of any date (listed or not), or a CRM spin lead (crm_spin_leads)
  whatsapp         an International (WhatsApp) lead (crm_whatsapp_leads)
  wedding          a wedding lead (crm_wedding_leads)
  wedding_planner  a wedding plan (crm_wedding_plans)
  dhruva           a Dhruva -> KOC lead (any of its phones; crm_dhruva_phones), archived too
  vendor_to_koc    a Vendor -> KOC lead of any vendor, the uploading vendor's own too
Sheet rows removed from their sheet and archived leads count. When the phone is in several places,
the one recorded is where it was first seen (the earliest date); on a tie, or with no date, the order
of MATCH_SOURCES (kwik, spin, whatsapp, wedding, wedding_planner, dhruva, vendor_to_koc).

Duplicates (not this check): only a row repeated earlier in the same file (same phone; a Dhruva lead
without a phone: the same name and first event date). A Dhruva lead without a phone has no phone to
check: one with the same name and first event date as a saved Dhruva lead without a phone is already
present (source dhruva, phone "": no_phone_matches()).

Kwik: the contacts last copied by the background sync (kwik_sync, every KWIK_SYNC_MINUTES); the
check never reads the sheet itself. Fail-open: if the workflow database can't be read, the check goes on
without it (a warning is logged) and the lead is saved when nothing else matches.

Uploaders never learn where the phone was found (preview: status / flag already_with_koc; bulk save:
a count; single add: 409 already_with_koc). Every refused lead is stored in crm_upload_already_known
(record()); admins and view-only logins read it (list_rows, stats, export: /api/v1/already-with-koc).
"""
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, col, select

from app.core.config import settings
from app.models.crm_spin_lead import CrmSpinLead
from app.models.dhruva import DhruvaLead, DhruvaPhone
from app.models.kwik_contact import KwikContact
from app.models.lead_origin import CRM_KEY_PREFIX
from app.models.upload_already_known import FLOW_DHRUVA, FLOW_VTK, MATCH_SOURCES, UploadAlreadyKnown
from app.models.vendor_to_koc import VendorToKocLead
from app.models.wedding_lead import WeddingLead
from app.models.wedding_plan import WeddingPlan
from app.models.whatsapp_lead import WhatsAppLead
from app.services import kwik_sync, periods

logger = logging.getLogger(__name__)

CHUNK = 500
STATUS = "already_with_koc"                    # preview status / flag, and the 409 code
MESSAGE = "This lead is already with KOC, so it was not added."
RANK = {s: i for i, s in enumerate(MATCH_SOURCES)}
NEVER = datetime.max.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Match:
    source: str                    # one of MATCH_SOURCES
    ref: str | None                # where: contact id, lead id / key, Plan ID
    first_seen_at: datetime | None  # aware UTC
    campaign: str | None = None    # kwik only
    phone: str = ""                # the matched number (last 10 digits)

    def sort_key(self) -> tuple:
        """Earliest first; on a tie (or no date) the MATCH_SOURCES order."""
        return self.first_seen_at or NEVER, RANK[self.source]


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _tail(value: Any) -> str | None:
    return kwik_sync.last10(value)


def _chunks(items: list[str]):
    for i in range(0, len(items), CHUNK):
        yield items[i:i + CHUNK]


def _kwik(db: Session, tails: list[str]) -> list[Match]:
    blocking = settings.kwik_blocking_statuses
    out = []
    for chunk in _chunks(tails):
        for contact in db.exec(select(KwikContact).where(col(KwikContact.phone).in_(chunk))):
            sends = [(kwik_sync.parse_time(v.get("at")), v.get("campaign"))
                     for s, v in (contact.statuses or {}).items() if s in blocking and isinstance(v, dict)]
            if not sends:
                continue                                     # only failed (or other non-blocking) sends
            at, campaign = min(sends, key=lambda s: s[0] or NEVER)
            out.append(Match("kwik", str(contact.id), at, campaign, contact.phone))
    return out


def _table(db: Session, source: str, model, ref_col, *date_cols, tails: list[str]) -> list[Match]:
    """Rows of a CRM table whose phone_e164 ends with one of these 10 digits (every row, removed /
    archived too). The first filled date column is the date KOC first had it."""
    out = []
    tail = func.substr(model.phone_e164, -10)
    for chunk in _chunks(tails):
        for ref, e164, *dates in db.exec(select(ref_col, model.phone_e164, *date_cols).where(tail.in_(chunk))):
            seen = next((d for d in dates if d is not None), None)
            if source == "spin":
                ref = f"{CRM_KEY_PREFIX}{ref}"
            out.append(Match(source, str(ref), _utc(seen), None, _tail(e164) or ""))
    return out


def _workflow(tails: list[str]) -> list[Match]:
    """Workflow spin_lead rows of any date (listed or not). Fail-open."""
    from app.services.crm_leads import service

    try:
        found = service.workflow_phones({f"+91{t}" for t in tails}, by_last10=True)
    except service.WorkflowUnavailable:
        logger.warning("Already-with-KOC check: workflow database unavailable; spin workflow leads not checked")
        return []
    return [Match("spin", str(h.lead_id), _utc(h.created), None, tail)
            for tail, hits in found.items() for h in hits]


def _dhruva(db: Session, tails: list[str]) -> list[Match]:
    """Dhruva -> KOC leads with one of these phones (archived too); first seen: sent to KOC."""
    out = []
    for chunk in _chunks(tails):
        for phone, lead_id, sent_at, created_at in db.exec(
                select(DhruvaPhone.phone, DhruvaLead.id, DhruvaLead.sent_at, DhruvaLead.created_at)
                .join(DhruvaLead, DhruvaLead.id == DhruvaPhone.lead_id).where(col(DhruvaPhone.phone).in_(chunk))):
            out.append(Match("dhruva", str(lead_id), _utc(sent_at or created_at), None, phone))
    return out


def _vendor_to_koc(db: Session, tails: list[str]) -> list[Match]:
    """Vendor -> KOC leads of any vendor with one of these phones; first seen: added."""
    out = []
    for chunk in _chunks(tails):
        for lead_id, phone, created_at in db.exec(
                select(VendorToKocLead.id, VendorToKocLead.phone, VendorToKocLead.created_at)
                .where(col(VendorToKocLead.phone).in_(chunk))):
            out.append(Match("vendor_to_koc", str(lead_id), _utc(created_at), None, phone))
    return out


def no_phone_matches(db: Session, keys: Iterable[tuple[str, Any]]) -> dict[tuple[str, Any], Match]:
    """Dhruva leads without a phone: {(normalised name, first event date): the Match} for the saved
    Dhruva leads without a phone with that name and first event date (the earliest one sent)."""
    from app.crud import dhruva as dhruva_crud

    wanted = {k for k in keys if k[0]}
    names = sorted({name for name, _ in wanted})
    out: dict[tuple[str, Any], Match] = {}
    for chunk in _chunks(names):
        for row in db.exec(select(DhruvaLead).where(col(DhruvaLead.id).not_in(select(DhruvaPhone.lead_id)),
                                                    func.lower(func.trim(DhruvaLead.name)).in_(chunk))):
            key = (dhruva_crud._norm_name(row.name), row.event_date)
            if key in wanted:
                m = Match("dhruva", str(row.id), _utc(row.sent_at or row.created_at), None, "")
                if key not in out or m.sort_key() < out[key].sort_key():
                    out[key] = m
    return out


def check(db: Session, phones: Iterable[Any]) -> dict[str, Match]:
    """{last 10 digits: the Match recorded} for the phones KOC already has. Reads crm_kwik_contacts as
    it is (the background sync keeps it up to date; uploads never wait for the sheet)."""
    tails = sorted({t for t in (_tail(p) for p in phones) if t})
    if not tails:
        return {}
    matches = (_kwik(db, tails) + _workflow(tails)
               + _table(db, "spin", CrmSpinLead, CrmSpinLead.id, CrmSpinLead.created_at, tails=tails)
               + _table(db, "whatsapp", WhatsAppLead, WhatsAppLead.sheet_key, WhatsAppLead.submitted_at,
                        WhatsAppLead.first_seen_at, tails=tails)
               + _table(db, "wedding", WeddingLead, WeddingLead.sheet_key, WeddingLead.submitted_at,
                        WeddingLead.first_seen_at, tails=tails)
               + _table(db, "wedding_planner", WeddingPlan, WeddingPlan.plan_id, WeddingPlan.first_seen_at,
                        tails=tails)
               + _dhruva(db, tails) + _vendor_to_koc(db, tails))
    best: dict[str, Match] = {}
    for m in matches:
        if m.phone in tails and (m.phone not in best or m.sort_key() < best[m.phone].sort_key()):
            best[m.phone] = m
    return best


def match_for(found: dict[str, Match], phones: Iterable[Any]) -> Match | None:
    """The Match recorded for a lead with these phones (Dhruva leads have several), or None."""
    hits = [found[t] for t in {_tail(p) for p in phones} if t in found]
    return min(hits, key=Match.sort_key) if hits else None


def record(db: Session, *, user_id: int, flow: str, vendor_id: int | None, entry: str,
           items: list[tuple[str | None, dict, Match]]) -> None:
    """Store refused leads: items = [(name, raw values as sent, match)]. Commits."""
    if not items:
        return
    now = datetime.now(timezone.utc)
    db.add_all([UploadAlreadyKnown(
        uploaded_by=user_id, flow=flow, vendor_id=vendor_id if flow == FLOW_VTK else None, entry=entry,
        uploaded_at=now, name=(name or None) and str(name)[:200], phone=m.phone, raw_values=raw,
        matched_source=m.source, matched_ref=(m.ref or None) and m.ref[:100], koc_first_seen_at=m.first_seen_at,
        campaign=(m.campaign or None) and m.campaign[:300]) for name, raw, m in items])
    db.commit()


# ── Reading (admins and view-only logins) ──────────────────────────────
@dataclass
class Filters:
    uploaded_from: datetime | None = None      # [from, to) UTC
    uploaded_to: datetime | None = None
    flow: str | None = None                    # vendor_to_koc | dhruva
    vendor_ids: list[int] | None = None        # Vendor -> KOC vendors (with flow dhruva: nothing)
    sources: list[str] | None = None           # matched sources

    def conditions(self) -> list:
        out = []
        if self.uploaded_from is not None:
            out.append(UploadAlreadyKnown.uploaded_at >= self.uploaded_from)
        if self.uploaded_to is not None:
            out.append(UploadAlreadyKnown.uploaded_at < self.uploaded_to)
        out += self._who()
        if self.sources:
            out.append(col(UploadAlreadyKnown.matched_source).in_(self.sources))
        return out

    def _who(self) -> list:
        """flow and vendor_id: vendor_id alone = those vendors' rows; with flow=dhruva nothing matches."""
        if self.vendor_ids:
            if self.flow == FLOW_DHRUVA:
                return [col(UploadAlreadyKnown.id).is_(None)]
            return [UploadAlreadyKnown.flow == FLOW_VTK, col(UploadAlreadyKnown.vendor_id).in_(self.vendor_ids)]
        return [UploadAlreadyKnown.flow == self.flow] if self.flow else []


def _names(db: Session) -> tuple[dict[int, str], dict[int, str]]:
    from app.models.user import User
    from app.models.vendor import Vendor

    return ({i: n for i, n in db.exec(select(Vendor.id, Vendor.name))},
            {i: n for i, n in db.exec(select(User.id, User.name))})


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat() if value else None


def _matched_vendors(db: Session, rows) -> dict[str, int]:
    """{Vendor -> KOC lead id: its vendor} for the rows matched in vendor_to_koc (worked out when reading:
    a Vendor -> KOC lead's vendor never changes)."""
    ids = sorted({int(r.matched_ref) for r in rows if r.matched_source == "vendor_to_koc"
                  and (r.matched_ref or "").isdigit()})
    out: dict[str, int] = {}
    for chunk in _chunks(ids):
        for lead_id, vendor_id in db.exec(select(VendorToKocLead.id, VendorToKocLead.vendor_id)
                                          .where(col(VendorToKocLead.id).in_(chunk))):
            out[str(lead_id)] = vendor_id
    return out


def _item(row: UploadAlreadyKnown, vendors: dict[int, str], users: dict[int, str],
          matched: dict[str, int] | None = None) -> dict:
    matched_vendor_id = (matched or {}).get(row.matched_ref) if row.matched_source == "vendor_to_koc" else None
    return {
        "id": row.id, "uploaded_at": _iso(row.uploaded_at), "uploaded_by": row.uploaded_by,
        "uploaded_by_name": users.get(row.uploaded_by, "Deleted user"), "flow": row.flow,
        "vendor_id": row.vendor_id,
        "vendor_name": "Dhruva" if row.flow == FLOW_DHRUVA else vendors.get(row.vendor_id),
        "entry": row.entry, "name": row.name, "phone": row.phone, "raw_values": row.raw_values or {},
        "matched_source": row.matched_source, "matched_ref": row.matched_ref,
        "matched_vendor_id": matched_vendor_id,
        "matched_vendor_name": vendors.get(matched_vendor_id) if matched_vendor_id is not None else None,
        "koc_first_seen_at": _iso(row.koc_first_seen_at), "campaign": row.campaign,
    }


def _query(f: Filters):
    return (select(UploadAlreadyKnown).where(*f.conditions())
            .order_by(col(UploadAlreadyKnown.uploaded_at).desc(), col(UploadAlreadyKnown.id).desc()))


def count(db: Session, f: Filters) -> int:
    return db.exec(select(func.count()).select_from(UploadAlreadyKnown).where(*f.conditions())).one()


def list_rows(db: Session, f: Filters, page: int, page_size: int) -> dict:
    total = count(db, f)
    rows = db.exec(_query(f).offset((page - 1) * page_size).limit(page_size)).all()
    vendors, users = _names(db)
    matched = _matched_vendors(db, rows)
    return {"items": [_item(r, vendors, users, matched) for r in rows], "total": total, "page": page,
            "page_size": page_size}


def export_items(db: Session, f: Filters) -> list[dict]:
    vendors, users = _names(db)
    rows = db.exec(_query(f)).all()
    matched = _matched_vendors(db, rows)
    return [_item(r, vendors, users, matched) for r in rows]


def checked_from_utc() -> datetime:
    """00:00 India time on ALREADY_WITH_KOC_FROM, in UTC: leads saved before it were never checked."""
    return datetime.combine(settings.ALREADY_WITH_KOC_FROM, time(), tzinfo=periods.IST).astimezone(timezone.utc)


def _pct(part: int, whole: int) -> float:
    return round(part * 100 / whole, 1) if whole else 0.0


def _new_saved(db: Session, f: Filters) -> dict[tuple[str, int | None], int]:
    """{(flow, vendor_id): leads saved} in the period, from ALREADY_WITH_KOC_FROM on (every entry: bulk
    upload and single add; Dhruva: archived leads too)."""
    from app.models.dhruva import DhruvaLead
    from app.models.vendor_to_koc import VendorToKocLead

    start = max(checked_from_utc(), f.uploaded_from) if f.uploaded_from else checked_from_utc()
    out: dict[tuple[str, int | None], int] = {}
    if f.flow in (None, FLOW_VTK):
        cond = [VendorToKocLead.created_at >= start]
        if f.uploaded_to is not None:
            cond.append(VendorToKocLead.created_at < f.uploaded_to)
        if f.vendor_ids:
            cond.append(col(VendorToKocLead.vendor_id).in_(f.vendor_ids))
        for vendor_id, n in db.exec(select(VendorToKocLead.vendor_id, func.count())
                                    .where(*cond).group_by(VendorToKocLead.vendor_id)):
            out[(FLOW_VTK, vendor_id)] = n
    if f.flow in (None, FLOW_DHRUVA) and not f.vendor_ids:
        cond = [DhruvaLead.created_at >= start]
        if f.uploaded_to is not None:
            cond.append(DhruvaLead.created_at < f.uploaded_to)
        n = db.exec(select(func.count()).select_from(DhruvaLead).where(*cond)).one()
        if n:
            out[(FLOW_DHRUVA, None)] = n
    return out


def _block(new_saved: int, by_source: dict[str, int]) -> dict:
    known = sum(by_source.values())
    uploaded = new_saved + known
    return {
        "uploaded_rows": uploaded, "new_saved": new_saved, "already_known": known,
        "already_known_pct": _pct(known, uploaded),
        "by_source": [{"source": s, "count": by_source.get(s, 0), "pct": _pct(by_source.get(s, 0), uploaded)}
                      for s in MATCH_SOURCES],
    }


def stats(db: Session, f: Filters) -> dict:
    """KPIs: uploaded rows (= new saved + already known), new saved, already known (total, by source,
    % of uploaded rows); the same per vendor, Dhruva as its own row; kwik_sync (kwik_sync.status).
    Rows repeated in the same file (duplicates) are neither. matched_source filters don't apply."""
    f = Filters(f.uploaded_from, f.uploaded_to, f.flow, f.vendor_ids, None)
    known: dict[tuple[str, int | None], dict[str, int]] = {}
    for flow, vendor_id, source, n in db.exec(
            select(UploadAlreadyKnown.flow, UploadAlreadyKnown.vendor_id, UploadAlreadyKnown.matched_source,
                   func.count()).where(*f.conditions())
            .group_by(UploadAlreadyKnown.flow, UploadAlreadyKnown.vendor_id, UploadAlreadyKnown.matched_source)):
        known.setdefault((flow, vendor_id), {})[source] = n
    saved = _new_saved(db, f)
    vendors, _ = _names(db)
    per = []
    for flow, vendor_id in sorted(set(known) | set(saved), key=lambda k: (k[0] == FLOW_DHRUVA, k[1] or 0)):
        block = _block(saved.get((flow, vendor_id), 0), known.get((flow, vendor_id), {}))
        per.append({"flow": flow, "vendor_id": vendor_id,
                    "vendor_name": "Dhruva" if flow == FLOW_DHRUVA else vendors.get(vendor_id), **block})
    per.sort(key=lambda r: (-r["uploaded_rows"], r["vendor_name"] or ""))
    totals: dict[str, int] = {}
    for by_source in known.values():
        for s, n in by_source.items():
            totals[s] = totals.get(s, 0) + n
    return {**_block(sum(saved.values()), totals), "checked_from": settings.ALREADY_WITH_KOC_FROM.isoformat(),
            "by_vendor": per, "kwik_sync": kwik_sync.status(db)}
