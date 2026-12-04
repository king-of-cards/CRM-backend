"""Sheet sync: submitted times the sheets write in unusual ways.

- Wedding: the form's timestamp column has an empty header (read as "Column 1"). With no
  "Timestamp" header that column gives the submitted time. The lead key does not change (it uses
  the "Timestamp" header's text), so existing leads keep their keys and CRM details.
- International: "24:39:25" means 39 minutes past midnight: 00:39:25 on the next day.
Existing rows get the time on the next sync.
"""
import unittest
from datetime import datetime, timezone
from unittest import mock

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.models.sheet_sync_run import SheetSyncRun
from app.models.wedding_lead import WeddingLead
from app.models.whatsapp_lead import WhatsAppLead
from app.services import sheet_sync


def utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def naive(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value is not None and value.tzinfo else value


class ParseTests(unittest.TestCase):
    def test_hour_24_is_midnight_of_the_next_day(self):
        # 18 Aug 00:39:25 IST = 17 Aug 19:09:25 UTC
        self.assertEqual(sheet_sync.parse_submitted("17/08/2026, 24:39:25 IST"), utc(2026, 8, 17, 19, 9, 25))
        self.assertEqual(sheet_sync.parse_submitted("31/12/2026, 24:05:00 IST"), utc(2026, 12, 31, 18, 35))  # new year
        self.assertEqual(sheet_sync.parse_submitted("17/08/2026, 00:39:25 IST"), utc(2026, 8, 16, 19, 9, 25))
        self.assertEqual(sheet_sync.parse_submitted("02/12/2026, 12:04:02 IST"), utc(2026, 12, 2, 6, 34, 2))
        self.assertEqual(sheet_sync.parse_form_timestamp("10/11/2026 24:00:00"), utc(2026, 10, 11, 18, 30))
        for bad in ("17/08/2026, 25:00:00 IST", "31/02/2026, 10:00:00 IST", "", "soon"):
            self.assertIsNone(sheet_sync.parse_submitted(bad), bad)


class SyncBase(unittest.TestCase):
    source: str

    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(self.engine)

    def tearDown(self):
        self.engine.dispose()

    def sync(self, columns, rows, sync):
        data = {"columns": columns,
                "rows": [{"_row": i + 2, **dict(zip(columns, values))} for i, values in enumerate(rows)]}
        with mock.patch.object(sheet_sync.google_sheets, "read_sheet", lambda *a, **k: data), \
                Session(self.engine) as s:
            run = SheetSyncRun(source=self.source, trigger="manual", started_at=utc(2026, 12, 4))
            sync(s, self.source, run)
            s.commit()
            return run


class WeddingTimestampTests(SyncBase):
    source = "wedding"
    HEADERS = ["Column 1", "Email Address", "Full Name", "Contact Number", "City / Event Location"]
    ROWS = [["10/11/2026 0:37:00", "a@example.com", "Asha", "9845000001", "Bangalore"],
            ["", "b@example.com", "Bina", "9845000002", "Mysore"]]          # no timestamp at all

    def leads(self):
        with Session(self.engine) as s:
            return {lead.name: lead for lead in s.exec(select(WeddingLead))}

    def test_untitled_first_column_gives_the_time_and_keeps_the_keys(self):
        # Before the fix: the same rows synced without a time (the key used no timestamp text either)
        with mock.patch.object(sheet_sync, "UNTITLED_FIRST_COLUMN", "(none)"):
            self.sync(self.HEADERS, self.ROWS, sheet_sync.sync_wedding)
        before = self.leads()
        self.assertEqual([before["Asha"].submitted_at, before["Bina"].submitted_at], [None, None])

        run = self.sync(self.HEADERS, self.ROWS, sheet_sync.sync_wedding)        # the next sync
        after = self.leads()
        self.assertEqual((run.inserted, run.updated, run.removed), (0, 1, 0))
        self.assertEqual({n: lead.sheet_key for n, lead in after.items()},
                         {n: lead.sheet_key for n, lead in before.items()})         # same keys
        self.assertEqual(naive(after["Asha"].submitted_at), naive(utc(2026, 10, 10, 19, 7)))  # 11 Oct 00:37 IST
        self.assertIsNone(after["Bina"].submitted_at)
        self.assertFalse(any(lead.is_deleted for lead in after.values()))

    def test_a_timestamp_header_wins(self):
        headers = ["Timestamp"] + self.HEADERS[1:] + ["Column 6"]
        rows = [["10/11/2026 0:37:00", "a@example.com", "Asha", "9845000001", "Bangalore", "1/1/2026 1:00:00"]]
        self.sync(headers, rows, sheet_sync.sync_wedding)
        self.assertEqual(naive(self.leads()["Asha"].submitted_at), naive(utc(2026, 10, 10, 19, 7)))

    def test_another_untitled_column_is_not_a_timestamp(self):
        headers = ["Full Name", "Column 2", "Contact Number"]
        self.sync(headers, [["Asha", "10/11/2026 0:37:00", "9845000001"]], sheet_sync.sync_wedding)
        self.assertIsNone(self.leads()["Asha"].submitted_at)


class WhatsAppHour24Tests(SyncBase):
    source = "whatsapp"
    HEADERS = ["Country", "Phone Number", "Event Date", "Submission Date & Time"]
    ROWS = [["UAE", "971500000001", "", "17/08/2026, 24:39:25 IST"],
            ["UAE", "971500000002", "", "17/08/2026, 13:00:00 IST"],
            ["UAE", "971500000003", "", ""]]

    def times(self):
        with Session(self.engine) as s:
            return {lead.phone: naive(lead.submitted_at) for lead in s.exec(select(WhatsAppLead))}

    def test_existing_rows_get_the_time_on_the_next_sync(self):
        # Before the fix: "24:39:25" was saved without a time
        parse = sheet_sync.parse_submitted
        with mock.patch.object(sheet_sync, "parse_submitted", lambda t: None if " 24:" in t else parse(t)):
            self.sync(self.HEADERS, self.ROWS, sheet_sync.sync_whatsapp)
        self.assertIsNone(self.times()["971500000001"])

        run = self.sync(self.HEADERS, self.ROWS, sheet_sync.sync_whatsapp)        # the next sync
        self.assertEqual((run.inserted, run.updated, run.unchanged, run.removed), (0, 1, 2, 0))
        times = self.times()
        self.assertEqual(times["971500000001"], naive(utc(2026, 8, 17, 19, 9, 25)))   # 18 Aug 00:39:25 IST
        self.assertEqual(times["971500000002"], naive(utc(2026, 8, 17, 7, 30)))
        self.assertIsNone(times["971500000003"])                                       # blank in the sheet

        run = self.sync(self.HEADERS, self.ROWS, sheet_sync.sync_whatsapp)        # nothing more to do
        self.assertEqual((run.updated, run.unchanged), (0, 3))


if __name__ == "__main__":
    unittest.main()
