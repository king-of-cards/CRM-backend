"""Already with KOC (admins and view-only logins): the Vendor -> KOC and Dhruva -> KOC leads that were
not saved because KOC already had the phone (app/services/already_with_koc.py), and the KPIs.

Paths (prefix /api/v1/already-with-koc): uploads (list), uploads/export, stats.
Filters (all three): date_from / date_to (upload day, India time), flow (vendor_to_koc | dhruva),
vendor_id (repeatable; Vendor -> KOC vendors). uploads and uploads/export also: matched_source
(repeatable: kwik, spin, whatsapp, wedding, wedding_planner, dhruva, vendor_to_koc). Vendor and Dhruva
logins: 403.
"""
import json
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.api.deps import DbSession, OptionalPeriod, PageSize, ReadAdmin
from app.models.upload_already_known import FLOW_DHRUVA, FLOW_VTK
from app.services import already_with_koc as service
from app.services import vendor_lead_export as files

router = APIRouter(prefix="/already-with-koc", tags=["already with KOC"])

Flow = Literal["vendor_to_koc", "dhruva"]
Source = Literal["kwik", "spin", "whatsapp", "wedding", "wedding_planner", "dhruva", "vendor_to_koc"]
FLOW_LABELS = {FLOW_VTK: "Vendor → KOC", FLOW_DHRUVA: "Dhruva → KOC"}
SOURCE_LABELS = {"kwik": "Kwik Engage", "spin": "Spin", "whatsapp": "International (WhatsApp)",
                 "wedding": "Wedding", "wedding_planner": "Wedding planner", "dhruva": "Dhruva → KOC",
                 "vendor_to_koc": "Vendors → KOC"}
EXPORT_COLUMNS = [
    files.Column("Sl. No", "int", 8), files.Column("Uploaded at", "datetime", 20),
    files.Column("Uploaded by", "text", 22), files.Column("Flow", "text", 16), files.Column("Vendor", "text", 20),
    files.Column("Entry", "text", 10), files.Column("Name", "text", 28), files.Column("Phone", "phone", 14),
    files.Column("Matched source", "text", 24), files.Column("Matched ref", "text", 22),
    files.Column("Matched vendor", "text", 20),
    files.Column("KOC first seen", "datetime", 20), files.Column("Campaign", "text", 30),
    files.Column("Uploaded values", "text", 60),
]


def filters(
    period: OptionalPeriod,
    flow: Flow | None = Query(None, description="vendor_to_koc or dhruva"),
    vendor_id: list[int] | None = Query(None, description="Vendor -> KOC vendors, repeatable"),
    matched_source: list[Source] | None = Query(None, description="Repeatable (list and export only)"),
) -> service.Filters:
    start, end = period.utc_bounds() if period is not None else (None, None)
    return service.Filters(start, end, flow, vendor_id or None, matched_source or None)


FiltersDep = Annotated[service.Filters, Depends(filters)]


@router.get("/uploads")
def list_uploads(db: DbSession, _user: ReadAdmin, f: FiltersDep, page: int = Query(1, ge=1),
                 page_size: PageSize = 25):
    """Newest first: {items: [{id, uploaded_at, uploaded_by, uploaded_by_name, flow, vendor_id,
    vendor_name ("Dhruva" for the Dhruva flow), entry (bulk | manual), name, phone ("" for a Dhruva lead
    without a phone), raw_values, matched_source (kwik, spin, whatsapp, wedding, wedding_planner, dhruva,
    vendor_to_koc), matched_ref, matched_vendor_id / matched_vendor_name (vendor_to_koc matches: whose
    lead it is), koc_first_seen_at, campaign}], total, page, page_size}."""
    return service.list_rows(db, f, page, page_size)


@router.get("/uploads/export", response_class=Response, responses={200: {
    "description": "The rows of GET /uploads for the same filters (no paging): "
                   + ", ".join(c.heading for c in EXPORT_COLUMNS) + ".",
    "content": {files.XLSX_MEDIA_TYPE: {}, "text/csv": {}}}})
def export_uploads(db: DbSession, _user: ReadAdmin, f: FiltersDep,
                   format: Literal["xlsx", "csv"] = Query("xlsx")):
    total = service.count(db, f)
    if total > files.EXPORT_MAX_ROWS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"The export has {total:,} rows; the limit is {files.EXPORT_MAX_ROWS:,}. "
                            "Narrow the filters, for example by date range.")
    from datetime import datetime

    def when(text):                       # India time, as the other exports show times
        return files.to_ist(datetime.fromisoformat(text)) if text else None

    rows = [[n, when(i["uploaded_at"]), i["uploaded_by_name"], FLOW_LABELS.get(i["flow"], i["flow"]),
             i["vendor_name"], i["entry"], i["name"], i["phone"],
             SOURCE_LABELS.get(i["matched_source"], i["matched_source"]), i["matched_ref"],
             i["matched_vendor_name"], when(i["koc_first_seen_at"]), i["campaign"], json.dumps(i["raw_values"], ensure_ascii=False)]
            for n, i in enumerate(service.export_items(db, f), start=1)]
    content = (files.to_xlsx(EXPORT_COLUMNS, rows, sheet_title="Already with KOC") if format == "xlsx"
               else files.to_csv(EXPORT_COLUMNS, rows))
    return Response(content, media_type=files.XLSX_MEDIA_TYPE if format == "xlsx" else files.CSV_MEDIA_TYPE,
                    headers={"Content-Disposition": f'attachment; filename="already_with_koc_'
                                                    f'{files.today_ist().isoformat()}.{format}"',
                             "Cache-Control": "no-store"})


@router.get("/stats")
def upload_stats(db: DbSession, _user: ReadAdmin, f: FiltersDep):
    """{uploaded_rows, new_saved, already_known, already_known_pct, by_source: [{source, count, pct}],
    checked_from, by_vendor: [{flow, vendor_id, vendor_name, uploaded_rows, new_saved, already_known,
    already_known_pct, by_source}], kwik_sync: {last_success_at, rows_read, contacts, stale,
    stale_after_minutes}}. uploaded_rows = new_saved + already_known; new_saved counts the leads saved
    from ALREADY_WITH_KOC_FROM on (bulk upload and single add). kwik_sync.stale: no successful Kwik sync,
    or older than KWIK_STALE_MINUTES (60). matched_source is ignored."""
    return service.stats(db, f)
