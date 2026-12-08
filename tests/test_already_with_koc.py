"""Already with KOC: the Kwik Engage contacts sync, the check on Vendor -> KOC and Dhruva -> KOC uploads
and single adds, the record of refused leads, and the admin / view-only API. In-memory SQLite, a fake
sheet and the fake workflow database (one row, phone 9845099999) only."""
import csv
import io
import re
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from tests.dhruva_fixtures import DhruvaTestBase, lead_row, sample_workbook

import unittest  # noqa: E402

from openpyxl import load_workbook  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlmodel import Session, SQLModel, create_engine, select  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.models.dhruva import DhruvaLead  # noqa: E402
from app.models.kwik_contact import KwikContact  # noqa: E402
from app.models.sheet_sync_run import SheetSyncRun  # noqa: E402
from app.models.upload_already_known import UploadAlreadyKnown  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.vendor_to_koc import VendorToKocLead  # noqa: E402
from app.models.whatsapp_lead import WhatsAppLead  # noqa: E402
from app.services import already_with_koc, kwik_sync  # noqa: E402
from app.services.crm_leads import service  # noqa: E402

API = "/api/v1"
HEAD = ["Name", "Ph no", "Status", "Sent At", "Delivered At", "Seen At", "Campaign", "Source", "Campaign type",
        "Campaign date"]
KWIK_SEEN, KWIK_FAILED, WHATSAPP, WORKFLOW, FRESH, FRESH2 = (
    "9811111111", "9822222222", "9833333333", "9845099999", "9700000001", "9700000002")
SOURCE_WORDS = ("kwik", "spin", "whatsapp", "wedding", "campaign")


def sheet(*rows) -> list[list[str]]:
    return [HEAD, *[list(r) for r in rows]]


SHEET = sheet(
    ["Asha", "91 98111 11111", "failed", "2026-05-01T10:00:00.000Z", "---", "---", "Camp A", "KE Online campaign", "x", "y"],
    ["Asha R", "+919811111111", "seen", "2026-05-15T07:06:15.255Z", "2026-05-15T07:06:20Z", "2026-05-16T01:00:00Z",
     "Camp B", "KE Online campaign", "", ""],
    ["Asha", "9811111111", "delivered", "2026-06-01T00:00:00Z", "2026-06-01T00:01:00Z", "---", "Camp C",
     "Nitro campaign", "", ""],
    ["Only Failed", "9822222222", "failed", "2026-05-02T00:00:00Z", "---", "---", "Camp A", "Nitro campaign", "", ""],
    ["", "12345", "seen", "2026-05-02T00:00:00Z", "---", "---", "Camp A", "", "", ""],      # no usable phone
    [""] * 10,                                                                              # empty row
)


class ContactsFromValuesTests(unittest.TestCase):
    def test_one_contact_per_phone_with_latest_values_and_earliest_send_per_status(self):
        contacts, rows = kwik_sync.contacts_from_values(SHEET)
        self.assertEqual(rows, 5)                                  # the empty row isn't counted
        self.assertEqual(set(contacts), {KWIK_SEEN, KWIK_FAILED})
        c = contacts[KWIK_SEEN]
        self.assertEqual((c["name"], c["status"], c["campaign"], c["source"], c["sheet_rows"]),
                         ("Asha", "delivered", "Camp C", "Nitro campaign", 3))
        self.assertEqual(c["first_seen_at"], datetime(2026, 5, 1, 10, tzinfo=timezone.utc))
        self.assertEqual(c["last_seen_at"], datetime(2026, 6, 1, 0, 1, tzinfo=timezone.utc))
        self.assertEqual(set(c["statuses"]), {"failed", "seen", "delivered"})
        self.assertEqual(c["statuses"]["seen"]["campaign"], "Camp B")
        self.assertNotIn("Campaign type", str(c))

    def test_missing_phone_column_is_an_error(self):
        with self.assertRaises(kwik_sync.KwikSyncError):
            kwik_sync.contacts_from_values([["Name", "Status"], ["A", "seen"]])

    def test_parse_time(self):
        self.assertEqual(kwik_sync.parse_time("2026-05-15T07:06:15.255Z").tzinfo, timezone.utc)
        self.assertIsNone(kwik_sync.parse_time("---"))
        self.assertIsNone(kwik_sync.parse_time("not a date"))


class KwikSyncDbTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(self.engine)

    def tearDown(self):
        self.engine.dispose()

    def contacts(self) -> dict[str, KwikContact]:
        with Session(self.engine) as s:
            return {c.phone: c for c in s.exec(select(KwikContact))}

    def test_sync_inserts_updates_and_keeps_phones_that_left_the_sheet(self):
        with Session(self.engine) as s:
            run = kwik_sync.run_sync(s, "manual", values=SHEET)
        self.assertEqual((run.status, run.source, run.rows_read, run.inserted, run.updated), ("success", "kwik", 5, 2, 0))
        with Session(self.engine) as s:
            run = kwik_sync.run_sync(s, "manual", values=SHEET)
        self.assertEqual((run.inserted, run.updated, run.unchanged), (0, 0, 2))
        changed = sheet(SHEET[1], ["Asha", "9811111111", "accepted", "2026-07-01T00:00:00Z", "---", "---", "Camp D", "", "", ""])
        with Session(self.engine) as s:
            run = kwik_sync.run_sync(s, "manual", values=changed)
        self.assertEqual((run.inserted, run.updated, run.unchanged), (0, 1, 0))
        contacts = self.contacts()
        self.assertEqual(set(contacts), {KWIK_SEEN, KWIK_FAILED})              # 9822222222 kept
        self.assertEqual((contacts[KWIK_SEEN].status, contacts[KWIK_SEEN].campaign), ("accepted", "Camp D"))

    def test_failed_sync_is_logged_and_keeps_the_contacts(self):
        with Session(self.engine) as s:
            kwik_sync.run_sync(s, "manual", values=SHEET)
            with mock.patch.object(kwik_sync, "fetch_values", side_effect=RuntimeError("quota")):
                run = kwik_sync.run_sync(s, "schedule")
        self.assertEqual((run.status, run.error), ("failed", "quota"))
        self.assertEqual(len(self.contacts()), 2)

    def test_only_new_and_changed_phones_are_written(self):
        with Session(self.engine) as s:
            kwik_sync.run_sync(s, "manual", values=SHEET)
        before = {p: c.synced_at for p, c in self.contacts().items()}
        changed = sheet(*SHEET[1:], ["Asha", "9811111111", "accepted", "2026-07-01T00:00:00Z", "---", "---", "D", "",
                                     "", ""], ["New", "9744444444", "seen", "2026-07-02T00:00:00Z", "---", "---", "E",
                                               "", "", ""])
        written = []
        real = kwik_sync._upsert
        with mock.patch.object(kwik_sync, "_upsert", lambda db, rows: (written.extend(r["phone"] for r in rows),
                                                                       real(db, rows))), Session(self.engine) as s:
            run = kwik_sync.run_sync(s, "manual", values=changed)
        self.assertEqual((run.inserted, run.updated, run.unchanged), (1, 1, 1))
        self.assertEqual(sorted(written), sorted([KWIK_SEEN, "9744444444"]))
        after = self.contacts()
        self.assertEqual(after[KWIK_FAILED].synced_at, before[KWIK_FAILED])      # unchanged: not written
        self.assertEqual(after[KWIK_SEEN].campaign, "D")

    def test_a_sync_running_elsewhere_is_never_joined(self):
        @contextmanager
        def held_elsewhere(db):
            yield False
        with mock.patch.object(kwik_sync, "_db_lock", held_elsewhere), Session(self.engine) as s, \
                self.assertRaises(kwik_sync.SyncAlreadyRunning):
            kwik_sync.run_sync(s, "schedule", values=SHEET)
        self.assertEqual(self.contacts(), {})
        with kwik_sync._lock, Session(self.engine) as s, self.assertRaises(kwik_sync.SyncAlreadyRunning):
            kwik_sync.run_sync(s, "schedule", values=SHEET)                        # this process is syncing

    def test_mysql_lock_is_get_lock_on_its_own_connection(self):
        for got, allowed in ((1, True), (0, False)):
            conn = mock.MagicMock()
            conn.execute.return_value.scalar.return_value = got
            engine = mock.MagicMock()
            engine.dialect.name = "mysql"
            engine.engine = engine
            engine.connect.return_value.__enter__.return_value = conn
            db = mock.Mock()
            db.get_bind.return_value = engine
            with kwik_sync._db_lock(db) as ok:
                self.assertIs(ok, allowed)
            sql = [str(c.args[0]) for c in conn.execute.call_args_list]
            self.assertEqual(sql[0], "SELECT GET_LOCK(:name, 0)")
            self.assertEqual(any("RELEASE_LOCK" in q for q in sql), allowed)     # released only when taken

    def test_scheduled_run_skips_when_another_process_synced_recently(self):
        fetch = mock.Mock(return_value=SHEET)
        with mock.patch.object(kwik_sync, "fetch_values", fetch), Session(self.engine) as s:
            self.assertIsNotNone(kwik_sync.run_sync(s, "schedule", skip_if_synced_within=timedelta(minutes=9)))
            self.assertIsNone(kwik_sync.run_sync(s, "schedule", skip_if_synced_within=timedelta(minutes=9)))
            run = s.exec(select(SheetSyncRun)).one()
            run.finished_at = datetime.now(timezone.utc) - timedelta(minutes=10)
            s.add(run)
            s.commit()
            self.assertIsNotNone(kwik_sync.run_sync(s, "schedule", skip_if_synced_within=timedelta(minutes=9)))
        self.assertEqual(fetch.call_count, 2)

    def test_status_and_stale_flag(self):
        with Session(self.engine) as s:
            self.assertEqual(kwik_sync.status(s)["stale"], True)                   # never synced
            kwik_sync.run_sync(s, "manual", values=SHEET)
            st = kwik_sync.status(s)
            self.assertEqual((st["stale"], st["rows_read"], st["contacts"], st["stale_after_minutes"]), (False, 5, 2, 60))
            run = s.exec(select(SheetSyncRun)).one()
            run.finished_at = datetime.now(timezone.utc) - timedelta(minutes=61)
            s.add(run)
            s.commit()
            self.assertTrue(kwik_sync.status(s)["stale"])


def csv_file(rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Name", "Date", "Phone", "City"])
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


class AlreadyWithKocTestBase(DhruvaTestBase):
    def setUp(self):
        super().setUp()
        self.from_patch = mock.patch.object(settings, "ALREADY_WITH_KOC_FROM", date(2000, 1, 1))
        self.from_patch.start()
        with Session(self.engine) as s:
            kwik_sync.run_sync(s, "manual", values=SHEET)
            now = datetime(2026, 3, 1, tzinfo=timezone.utc)
            s.add(WhatsAppLead(sheet_key="wa-1", phone="919833333333", phone_e164=f"+91{WHATSAPP}", origin="sheet",
                               row_hash="x", first_seen_at=now, updated_at=now, submitted_at=now, is_deleted=True))
            s.add(User(name="Viewer", email="viewer@example.com", hashed_password="x", role="viewer"))
            s.commit()
            self.users["viewer"] = s.exec(select(User).where(User.email == "viewer@example.com")).one()
        self.phodeo_id = self.vendor_ids["phodeo"]

    def tearDown(self):
        self.from_patch.stop()
        super().tearDown()

    def as_user(self, who, method, url, **kw):
        with self.logged_in(who):
            return getattr(self.client, method)(f"{API}{url}", **kw)

    def records(self) -> list[UploadAlreadyKnown]:
        with Session(self.engine) as s:
            return list(s.exec(select(UploadAlreadyKnown).order_by(UploadAlreadyKnown.id)))

    def assert_nothing_revealed(self, body):
        """No source name in the answer (lead names, values and column names aside)."""
        if isinstance(body, dict):
            body = {k: v for k, v in body.items() if k not in ("admin_only_columns", "columns", "ignored_columns")}
        text = re.sub(r"'(name|values|phones)': ('[^']*'|\{[^}]*\})", "", str(body)).lower()
        for word in SOURCE_WORDS:
            self.assertNotIn(word, text)


class VendorToKocCheckTests(AlreadyWithKocTestBase, unittest.TestCase):
    ROWS = [["Kwik Seen", "", KWIK_SEEN, "Mysuru"], ["Kwik Failed", "", KWIK_FAILED, ""],
            ["WhatsApp", "", WHATSAPP, ""], ["Workflow", "", WORKFLOW, ""], ["Fresh", "", FRESH, ""],
            ["Bad", "", "123", ""]]

    def test_preview_flags_already_with_koc_without_saying_where(self):
        resp = self.as_user("phodeo", "post", "/vendor-to-koc/upload/preview",
                            files={"file": ("leads.csv", csv_file(self.ROWS))})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual([r["already_with_koc"] for r in body["rows"]], [True, False, True, True, False, False])
        self.assertEqual((body["valid_count"], body["invalid_count"], body["duplicate_count"],
                          body["already_with_koc_count"]), (2, 1, 0, 3))
        self.assert_nothing_revealed(body)
        self.assertEqual(self.records(), [])                   # the preview records nothing

    def test_bulk_skips_and_records_them(self):
        leads = [{"name": n, "phone": p, "city": c or None} for n, _, p, c in self.ROWS[:5]]
        resp = self.as_user("phodeo", "post", "/vendor-to-koc/leads/bulk", json={"leads": leads})
        body = resp.json()
        self.assertEqual((body["added"], body["already_with_koc"], body["duplicates_skipped"], body["failed"]),
                         (2, 3, 0, 0), body)
        self.assert_nothing_revealed(body)
        self.assertEqual(sorted(l.phone for l in self.leads_of(self.phodeo_id)), sorted([KWIK_FAILED, FRESH]))
        recs = {r.phone: r for r in self.records()}
        self.assertEqual({p: r.matched_source for p, r in recs.items()},
                         {KWIK_SEEN: "kwik", WHATSAPP: "whatsapp", WORKFLOW: "spin"})
        kwik = recs[KWIK_SEEN]
        self.assertEqual((kwik.flow, kwik.vendor_id, kwik.entry, kwik.uploaded_by, kwik.name),
                         ("vendor_to_koc", self.phodeo_id, "bulk", self.users["phodeo"].id, "Kwik Seen"))
        self.assertEqual(kwik.campaign, "Camp B")             # the earliest accepted / delivered / seen send
        self.assertEqual(kwik.koc_first_seen_at.replace(tzinfo=None), datetime(2026, 5, 15, 7, 6, 15, 255000))
        self.assertEqual(kwik.raw_values, {"name": "Kwik Seen", "phone": KWIK_SEEN, "city": "Mysuru"})
        self.assertEqual(recs[WORKFLOW].matched_ref, "101")
        self.assertEqual(recs[WHATSAPP].matched_ref, "wa-1")   # a removed sheet row counts

    def test_single_add_409_and_recorded(self):
        resp = self.as_user("phodeo", "post", "/vendor-to-koc/leads",
                            json={"name": "Seen", "phone": KWIK_SEEN, "city": "Goa"})
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertEqual(resp.json()["detail"]["code"], "already_with_koc")
        self.assert_nothing_revealed(resp.json())
        self.assertEqual([(r.entry, r.raw_values) for r in self.records()],
                         [("manual", {"name": "Seen", "phone": KWIK_SEEN, "city": "Goa"})])
        self.assertEqual(self.leads_of(self.phodeo_id), [])
        ok = self.as_user("phodeo", "post", "/vendor-to-koc/leads", json={"name": "Fresh", "phone": FRESH})
        self.assertEqual(ok.status_code, 201, ok.text)

    def test_own_saved_lead_is_already_present_and_untouched(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)          # before its Kwik send (2026-05-15)
        with Session(self.engine) as s:
            s.add(VendorToKocLead(vendor_id=self.phodeo_id, name="Old", phone=KWIK_SEEN, source="manual",
                                  created_by=self.users["phodeo"].id, created_at=now, updated_at=now))
            s.commit()
        before = [l.model_dump() for l in self.leads_of(self.phodeo_id)]
        preview = self.as_user("phodeo", "post", "/vendor-to-koc/upload/preview",
                               files={"file": ("leads.csv", csv_file([["Old", "", KWIK_SEEN, ""]]))}).json()
        self.assertEqual((preview["rows"][0]["duplicate"], preview["rows"][0]["already_with_koc"]), (False, True))
        bulk = self.as_user("phodeo", "post", "/vendor-to-koc/leads/bulk",
                            json={"leads": [{"name": "Old", "phone": KWIK_SEEN}]}).json()
        self.assertEqual((bulk["duplicates_skipped"], bulk["already_with_koc"], bulk["added"]), (0, 1, 0))
        single = self.as_user("phodeo", "post", "/vendor-to-koc/leads", json={"name": "Old", "phone": KWIK_SEEN})
        self.assertEqual((single.status_code, single.json()["detail"]["code"]), (409, "already_with_koc"))
        self.assert_nothing_revealed(single.json())
        self.assertEqual([l.model_dump() for l in self.leads_of(self.phodeo_id)], before)
        # Recorded where it was first seen: the vendor's own lead (2026-01-01), not Kwik (2026-05-15)
        self.assertEqual([(r.entry, r.matched_source) for r in self.records()],
                         [("bulk", "vendor_to_koc"), ("manual", "vendor_to_koc")])

    def test_uploads_never_read_the_kwik_sheet(self):
        fetch = mock.Mock(side_effect=AssertionError("the sheet was read"))
        with mock.patch.object(kwik_sync, "fetch_values", fetch), \
                mock.patch.object(kwik_sync, "enabled", return_value=True):
            preview = self.as_user("phodeo", "post", "/vendor-to-koc/upload/preview",
                                   files={"file": ("leads.csv", csv_file(self.ROWS))})
            single = self.as_user("phodeo", "post", "/vendor-to-koc/leads", json={"name": "Seen", "phone": KWIK_SEEN})
        self.assertEqual((preview.status_code, preview.json()["already_with_koc_count"]), (200, 3))
        self.assertEqual(single.status_code, 409)
        fetch.assert_not_called()

    def test_workflow_down_is_fail_open(self):
        with mock.patch.object(service, "workflow_phones", side_effect=service.WorkflowUnavailable("down")), \
                self.assertLogs(already_with_koc.logger, "WARNING"):
            resp = self.as_user("phodeo", "post", "/vendor-to-koc/leads", json={"name": "Workflow", "phone": WORKFLOW})
        self.assertEqual(resp.status_code, 201, resp.text)

    def test_blocking_statuses_setting(self):
        with Session(self.engine) as s:
            with mock.patch.object(settings, "KWIK_BLOCKING_STATUSES", "failed"):
                found = already_with_koc.check(s, [KWIK_FAILED, KWIK_SEEN])
            self.assertEqual({p: m.source for p, m in found.items()}, {KWIK_FAILED: "kwik", KWIK_SEEN: "kwik"})
            self.assertEqual(already_with_koc.check(s, [KWIK_FAILED]), {})

    # ── helpers ──
    def leads_of(self, vendor_id) -> list[VendorToKocLead]:
        with Session(self.engine) as s:
            return list(s.exec(select(VendorToKocLead).where(VendorToKocLead.vendor_id == vendor_id)))


class DhruvaCheckTests(AlreadyWithKocTestBase, unittest.TestCase):
    def dhruva_leads(self) -> list[DhruvaLead]:
        with Session(self.engine) as s:
            return list(s.exec(select(DhruvaLead)))

    def test_preview_bulk_and_single(self):
        rows = [lead_row("Any Phone Known", f"{FRESH2}, {KWIK_SEEN}", "2026-12-04"),
                lead_row("Fresh", FRESH, "2026-12-04"), lead_row("No Phone", None, "2026-12-05"),
                lead_row("Failed Only", KWIK_FAILED)]
        resp = self.as_user("dhruva", "post", "/dhruva/upload/preview",
                            files={"file": ("leads.xlsx", sample_workbook(rows))})
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual([r["status"] for r in body["rows"]], ["already_with_koc", "ok", "ok", "ok"])
        self.assertEqual((body["counts"]["valid"], body["counts"]["already_with_koc"]), (3, 1))
        self.assert_nothing_revealed(body)
        bulk = self.as_user("dhruva", "post", "/dhruva/leads/bulk",
                            json={"leads": [r["values"] for r in body["rows"]]}).json()
        self.assertEqual((bulk["added"], bulk["already_with_koc"]), (3, 1), bulk)
        rec = self.records()[0]
        self.assertEqual((rec.flow, rec.vendor_id, rec.entry, rec.phone, rec.matched_source, rec.name),
                         ("dhruva", None, "bulk", KWIK_SEEN, "kwik", "Any Phone Known"))
        self.assertEqual(rec.raw_values["phones"], f"{FRESH2}, {KWIK_SEEN}")
        single = self.as_user("dhruva", "post", "/dhruva/leads",
                              json={"name": "Spin Lead", "phones": WORKFLOW, "allow_duplicate": True})
        self.assertEqual((single.status_code, single.json()["detail"]["code"]), (409, "already_with_koc"))
        self.assertEqual([(r.entry, r.matched_source) for r in self.records()][1:], [("manual", "spin")])
        self.assertEqual(len(self.dhruva_leads()), 3)

    def test_admin_dhruva_upload_is_checked_too(self):
        resp = self.as_user("admin", "post", "/dhruva/leads", json={"name": "Known", "phones": WHATSAPP})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(self.records()[0].uploaded_by, self.users["admin"].id)


class NewSourcesTests(AlreadyWithKocTestBase, unittest.TestCase):
    """Since 2026-12-08: Dhruva -> KOC and Vendor -> KOC leads (any vendor, the uploader's own too) are
    sources; a duplicate is only a repeat within the same file; the source recorded is where the phone
    was first seen."""

    def vtk_lead(self, vendor, phone, created, name="Saved") -> int:
        with Session(self.engine) as s:
            row = VendorToKocLead(vendor_id=self.vendor_ids[vendor], name=name, phone=phone, source="manual",
                                  created_by=self.users[vendor].id, created_at=created, updated_at=created)
            s.add(row)
            s.commit()
            return row.id

    def test_vendor_upload_against_own_and_other_vendors_leads(self):
        own = self.vtk_lead("phodeo", FRESH, datetime(2026, 1, 1, tzinfo=timezone.utc))
        other = self.vtk_lead("rj", FRESH2, datetime(2026, 1, 2, tzinfo=timezone.utc))
        rows = [["Own", "", FRESH, ""], ["RJ's", "", FRESH2, ""], ["Own again", "", FRESH, ""], ["New", "", "9700000009", ""]]
        preview = self.as_user("phodeo", "post", "/vendor-to-koc/upload/preview",
                               files={"file": ("leads.csv", csv_file(rows))}).json()
        self.assertEqual([(r["duplicate"], r["already_with_koc"]) for r in preview["rows"]],
                         [(False, True), (False, True), (True, False), (False, False)])
        self.assertEqual((preview["valid_count"], preview["duplicate_count"], preview["already_with_koc_count"]),
                         (1, 1, 2))
        self.assert_nothing_revealed(preview)
        self.assertNotIn("vendor_to_koc", str(preview))
        self.assertNotIn("RJ", str({k: v for k, v in preview.items() if k != "rows"}))
        bulk = self.as_user("phodeo", "post", "/vendor-to-koc/leads/bulk", json={"leads": [
            {"name": n, "phone": ph} for n, _, ph, _ in rows]}).json()
        self.assertEqual((bulk["added"], bulk["duplicates_skipped"], bulk["already_with_koc"]), (1, 1, 2))
        self.assertNotIn("vendor_to_koc", str(bulk))
        self.assertEqual([(r.phone, r.matched_source, r.matched_ref) for r in self.records()],
                         [(FRESH, "vendor_to_koc", str(own)), (FRESH2, "vendor_to_koc", str(other))])
        # Admins see whose lead it was; the export too
        items = {i["phone"]: i for i in self.as_user("admin", "get", "/already-with-koc/uploads").json()["items"]}
        self.assertEqual((items[FRESH]["matched_vendor_id"], items[FRESH]["matched_vendor_name"]),
                         (self.phodeo_id, "Phodeo"))
        self.assertEqual(items[FRESH2]["matched_vendor_name"], "RJ")
        export = self.as_user("admin", "get", "/already-with-koc/uploads/export", params={"format": "csv"}).text
        self.assertIn("Matched vendor", export.splitlines()[0])
        self.assertIn("Vendors → KOC", export)
        filtered = self.as_user("admin", "get", "/already-with-koc/uploads",
                                params={"matched_source": "vendor_to_koc"}).json()
        self.assertEqual(filtered["total"], 2)
        stats = self.as_user("admin", "get", "/already-with-koc/stats").json()
        self.assertEqual({s["source"]: s["count"] for s in stats["by_source"]}["vendor_to_koc"], 2)

    def test_dhruva_and_vendor_leads_match_each_other(self):
        added = self.as_user("dhruva", "post", "/dhruva/leads", json={"name": "Archived", "phones": FRESH})
        self.assertEqual(added.status_code, 201, added.text)
        self.as_user("admin", "post", f"/dhruva/leads/{added.json()['id']}/archive")
        vtk = self.as_user("phodeo", "post", "/vendor-to-koc/leads", json={"name": "Same", "phone": FRESH})
        self.assertEqual((vtk.status_code, vtk.json()["detail"]["code"]), (409, "already_with_koc"))
        self.assertNotIn("dhruva", str(vtk.json()).lower())
        self.vtk_lead("rj", FRESH2, datetime(2026, 1, 1, tzinfo=timezone.utc))
        dh = self.as_user("dhruva", "post", "/dhruva/leads/bulk", json={"leads": [
            {"name": "Vendor's", "phones": f"9700000008, {FRESH2}"}]}).json()
        self.assertEqual((dh["added"], dh["already_with_koc"]), (0, 1))
        self.assertEqual([(r.flow, r.matched_source) for r in self.records()],
                         [("vendor_to_koc", "dhruva"), ("dhruva", "vendor_to_koc")])

    def test_dhruva_reupload_of_its_own_file(self):
        rows = [lead_row("With Phone", FRESH, "2026-12-04"), lead_row("No Phone", None, "2026-12-05")]
        first = self.as_user("dhruva", "post", "/dhruva/upload/preview",
                             files={"file": ("leads.xlsx", sample_workbook(rows))}).json()
        saved = self.as_user("dhruva", "post", "/dhruva/leads/bulk",
                             json={"leads": [r["values"] for r in first["rows"]]}).json()
        self.assertEqual(saved["added"], 2)
        again_rows = rows + [lead_row("Phone Again", f"{FRESH2}, {FRESH}"), lead_row("no  PHONE", None, "2026-12-05"),
                             lead_row("No Phone", None, "2026-12-06")]            # another first event date: new
        again = self.as_user("dhruva", "post", "/dhruva/upload/preview",
                             files={"file": ("leads.xlsx", sample_workbook(again_rows))}).json()
        self.assertEqual([r["status"] for r in again["rows"]],
                         ["already_with_koc", "already_with_koc", "duplicate", "duplicate", "ok"])
        self.assertEqual(again["counts"]["duplicates_by_reason"], {"in_file": 2, "existing": 0})
        self.assert_nothing_revealed(again)
        bulk = self.as_user("dhruva", "post", "/dhruva/leads/bulk",
                            json={"leads": [r["values"] for r in again["rows"]]}).json()
        self.assertEqual((bulk["added"], bulk["already_with_koc"], bulk["duplicates_skipped"]), (1, 2, 2))
        recs = self.records()
        self.assertEqual([(r.phone, r.matched_source, r.name) for r in recs],
                         [(FRESH, "dhruva", "With Phone"), ("", "dhruva", "No Phone")])
        # Single add of the no-phone lead again: already present (allow_duplicate changes nothing)
        single = self.as_user("dhruva", "post", "/dhruva/leads",
                              json={"name": "No phone", "event_dates": ["2026-12-05"], "allow_duplicate": True})
        self.assertEqual((single.status_code, single.json()["detail"]["code"]), (409, "already_with_koc"))

    def test_the_source_recorded_is_where_the_phone_was_first_seen(self):
        with Session(self.engine) as s:          # KWIK_SEEN: Kwik since 2026-05-15 (the sheet)
            self.assertEqual(already_with_koc.check(s, [KWIK_SEEN])[KWIK_SEEN].source, "kwik")
        self.vtk_lead("rj", KWIK_SEEN, datetime(2026, 4, 1, tzinfo=timezone.utc))      # earlier
        with Session(self.engine) as s:
            m = already_with_koc.check(s, [KWIK_SEEN])[KWIK_SEEN]
            self.assertEqual((m.source, m.first_seen_at), ("vendor_to_koc", datetime(2026, 4, 1, tzinfo=timezone.utc)))
        # A tie: International (2026-03-01, the base data) and a vendor lead the same moment: whatsapp first
        self.vtk_lead("phodeo", WHATSAPP, datetime(2026, 3, 1, tzinfo=timezone.utc))
        with Session(self.engine) as s:
            self.assertEqual(already_with_koc.check(s, [WHATSAPP])[WHATSAPP].source, "whatsapp")
        self.vtk_lead("phodeo", WORKFLOW, datetime(2000, 1, 1, tzinfo=timezone.utc))   # before the workflow row
        with Session(self.engine) as s:
            self.assertEqual(already_with_koc.check(s, [WORKFLOW])[WORKFLOW].source, "vendor_to_koc")


class AdminApiTests(AlreadyWithKocTestBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.as_user("phodeo", "post", "/vendor-to-koc/leads/bulk", json={"leads": [
            {"name": "A", "phone": KWIK_SEEN}, {"name": "B", "phone": WORKFLOW}, {"name": "C", "phone": FRESH}]})
        self.as_user("dhruva", "post", "/dhruva/leads/bulk", json={"leads": [
            {"name": "D", "phones": WHATSAPP}, {"name": "E", "phones": FRESH2}, {"name": "F", "phones": "9700000003"}]})

    def test_list_filters_and_pagination(self):
        get = lambda **p: self.as_user("admin", "get", "/already-with-koc/uploads", params=p)  # noqa: E731
        body = get().json()
        self.assertEqual(body["total"], 3)
        self.assertEqual({i["vendor_name"] for i in body["items"]}, {"Phodeo", "Dhruva"})
        item = next(i for i in body["items"] if i["phone"] == KWIK_SEEN)
        self.assertEqual((item["matched_source"], item["campaign"], item["uploaded_by_name"], item["entry"]),
                         ("kwik", "Camp B", "phodeo", "bulk"))
        self.assertEqual(get(flow="dhruva").json()["total"], 1)
        self.assertEqual(get(vendor_id=self.phodeo_id).json()["total"], 2)
        self.assertEqual(get(vendor_id=self.phodeo_id, flow="dhruva").json()["total"], 0)
        self.assertEqual(get(matched_source=["spin", "whatsapp"]).json()["total"], 2)
        self.assertEqual(get(date_from="2000-01-01", date_to="2000-01-02").json()["total"], 0)
        page = get(page=2, page_size=10).json()
        self.assertEqual((page["items"], page["total"]), ([], 3))
        self.assertEqual(get(matched_source="nowhere").status_code, 422)

    def test_stats(self):
        body = self.as_user("admin", "get", "/already-with-koc/stats").json()
        self.assertEqual((body["uploaded_rows"], body["new_saved"], body["already_known"], body["already_known_pct"]),
                         (6, 3, 3, 50.0))
        self.assertEqual({s["source"]: s["count"] for s in body["by_source"]},
                         {"kwik": 1, "spin": 1, "whatsapp": 1, "wedding": 0, "wedding_planner": 0, "dhruva": 0,
                          "vendor_to_koc": 0})
        per = {r["vendor_name"]: r for r in body["by_vendor"]}
        self.assertEqual((per["Phodeo"]["uploaded_rows"], per["Phodeo"]["new_saved"], per["Phodeo"]["already_known"],
                          per["Phodeo"]["already_known_pct"]), (3, 1, 2, 66.7))
        self.assertEqual((per["Dhruva"]["new_saved"], per["Dhruva"]["already_known"], per["Dhruva"]["flow"]),
                         (2, 1, "dhruva"))
        only = self.as_user("admin", "get", "/already-with-koc/stats", params={"flow": "vendor_to_koc"}).json()
        self.assertEqual([r["vendor_name"] for r in only["by_vendor"]], ["Phodeo"])
        with mock.patch.object(settings, "ALREADY_WITH_KOC_FROM", date(2999, 1, 1)):
            later = self.as_user("admin", "get", "/already-with-koc/stats").json()
        self.assertEqual(later["new_saved"], 0)               # leads saved before the check went live
        kwik = body["kwik_sync"]
        self.assertEqual((kwik["rows_read"], kwik["contacts"], kwik["stale"]), (5, 2, False))
        self.assertIsNotNone(kwik["last_success_at"])

    def test_export(self):
        resp = self.as_user("admin", "get", "/already-with-koc/uploads/export", params={"format": "xlsx"})
        self.assertEqual(resp.status_code, 200, resp.text)
        rows = list(load_workbook(io.BytesIO(resp.content)).active.values)
        self.assertEqual(rows[0][:3], ("Sl. No", "Uploaded at", "Uploaded by"))
        self.assertEqual(len(rows), 4)
        self.assertIn("Kwik Engage", [r[8] for r in rows[1:]])
        text = self.as_user("admin", "get", "/already-with-koc/uploads/export",
                            params={"format": "csv", "flow": "dhruva"}).content.decode("utf-8-sig")
        lines = list(csv.reader(io.StringIO(text)))
        self.assertEqual((len(lines), lines[1][4], lines[1][8]), (2, "Dhruva", "International (WhatsApp)"))

    def test_access(self):
        for who in ("admin", "viewer"):
            for url in ("/already-with-koc/uploads", "/already-with-koc/stats", "/already-with-koc/uploads/export"):
                self.assertEqual(self.as_user(who, "get", url).status_code, 200, (who, url))
        for who in ("phodeo", "dhruva"):
            for url in ("/already-with-koc/uploads", "/already-with-koc/stats", "/already-with-koc/uploads/export"):
                self.assertEqual(self.as_user(who, "get", url).status_code, 403, (who, url))


if __name__ == "__main__":
    unittest.main()
