"""Dhruva logins bulk-upload their own Dhruva -> KOC leads: GET /leads/template, POST /upload/preview and
POST /leads/bulk with the dhruva role (the lead fields only; KOC columns ignored in the preview, 403 in
the bulk save). View-only logins: template only; vendor logins: 403."""
import csv
import io
import unittest
from datetime import datetime, timezone

from openpyxl import load_workbook
from sqlmodel import Session, select

from app.models.dhruva import LEAD_FIELDS, DhruvaLead, DhruvaPhone
from app.models.lead_activity import LeadActivity
from app.models.user import User
from app.services import dhruva_import as parser
from tests.dhruva_fixtures import HEADERS, DhruvaTestBase, lead_row, sample_workbook

LEAD_HEADERS = [label for key, label in parser.HEADINGS if key in LEAD_FIELDS]
KOC_HEADERS = [h for h in HEADERS if h not in LEAD_HEADERS]


class DhruvaRoleUploadTests(DhruvaTestBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with Session(self.engine, expire_on_commit=False) as s:
            self.users["viewer"] = User(name="Viewer", email="viewer@example.com", hashed_password="x", role="viewer")
            s.add(self.users["viewer"])
            s.commit()
            s.refresh(self.users["viewer"])

    def test_template_has_the_lead_columns_only(self):
        resp = self.call("dhruva", "GET", "/leads/template")
        self.assertEqual(resp.status_code, 200, resp.text)
        wb = load_workbook(io.BytesIO(resp.content))
        self.assertEqual([c.value for c in wb["Leads"][1]], LEAD_HEADERS)
        self.assertEqual(LEAD_HEADERS, ["Name", "Phone numbers", "Event date", "Event type", "Venue"])
        instructions = " ".join(str(r[0].value) for r in wb["Instructions"].iter_rows())
        self.assertNotIn("Update:", instructions)
        self.assertNotIn("Amounts", instructions)
        csv_template = self.call("dhruva", "GET", "/leads/template", params={"format": "csv"})
        self.assertEqual(next(csv.reader(io.StringIO(csv_template.content.decode("utf-8-sig")))), LEAD_HEADERS)
        # The example row is still caught
        body = self.preview("dhruva", content=resp.content).json()
        self.assertIn(parser.EXAMPLE_ROW_ERROR, body["rows"][0]["errors"])
        # Admins and view-only logins: every column, as before; vendors: 403
        for who in ("admin", "viewer"):
            full = load_workbook(io.BytesIO(self.call(who, "GET", "/leads/template").content))
            self.assertEqual([c.value for c in full["Leads"][1]], HEADERS, who)
        self.assertEqual(self.call("phodeo", "GET", "/leads/template").status_code, 403)

    def test_preview_same_rules_koc_columns_ignored_and_named(self):
        resp = self.preview("dhruva")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        admin = self.preview("admin").json()
        # Same statuses, duplicates, errors and counts as an admin's preview of the same file
        self.assertEqual([(r["row"], r["status"], r["duplicate"], r["flags"]) for r in body["rows"]],
                         [(r["row"], r["status"], r["duplicate"], r["flags"]) for r in admin["rows"]])
        self.assertEqual(body["counts"], admin["counts"])
        # The KOC columns aren't read: named, and the values have the lead fields only
        self.assertEqual(list(body["columns"]), LEAD_HEADERS)
        self.assertEqual(body["admin_only_columns"], KOC_HEADERS)
        self.assertEqual(body["ignored_columns"], KOC_HEADERS)
        self.assertEqual(admin["admin_only_columns"], [])
        for row in body["rows"]:
            self.assertEqual(set(row["values"]), set(LEAD_FIELDS))
        # A KOC value that would be an error for admins isn't checked at all
        bad_koc = sample_workbook([lead_row("Koc Typo", "9845011111", update_status="Maybe", quoted_amount="lots")])
        self.assertEqual(self.preview("admin", content=bad_koc).json()["rows"][0]["status"], "error")
        self.assertEqual(self.preview("dhruva", content=bad_koc).json()["rows"][0]["status"], "ok")
        # A file with the lead columns only: nothing ignored
        only = sample_workbook([lead_row("Lead Only", "9845011112")[:5]], headers=LEAD_HEADERS)
        body = self.preview("dhruva", content=only).json()
        self.assertEqual((body["admin_only_columns"], body["rows"][0]["status"]), ([], "ok"))

    def test_bulk_save_created_by_the_dhruva_login_without_koc_values(self):
        out = self.upload_all("dhruva")
        self.assertEqual((out["added"], out["duplicates_skipped"], out["failed"]), (6, 2, 3))
        with Session(self.engine) as s:
            leads = {lead.name: lead for lead in s.exec(select(DhruvaLead))}
            numbers = [p.phone for p in s.exec(select(DhruvaPhone).where(DhruvaPhone.lead_id == leads["Ravi Kumarfake"].id))]
            acts = s.exec(select(LeadActivity).where(LeadActivity.source == "dhruva")).all()
        asha = leads["Asha Fake"]
        self.assertEqual({lead.created_by for lead in leads.values()}, {self.users["dhruva"].id})
        self.assertEqual({lead.source for lead in leads.values()}, {"bulk_upload"})
        self.assertEqual(asha.sent_at.replace(tzinfo=timezone.utc), datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc))
        self.assertEqual((asha.whatsapp_status, asha.update_status, asha.quoted_amount, asha.conversion_amount,
                          asha.follow_up_date, asha.status_updated_by), (None, None, None, None, None, None))
        self.assertFalse(leads["Ravi Kumarfake"].needs_intervention)
        self.assertEqual(sorted(numbers), ["9000000002", "9800000002"])
        self.assertEqual({(a.action, a.actor_user_id, a.actor_role) for a in acts},
                         {("created", self.users["dhruva"].id, "dhruva")})
        # Saved leads (any login's) are already present, as for admins; only in-file repeats are duplicates
        again = self.preview("dhruva2").json()["counts"]
        self.assertEqual((again["valid"], again["already_with_koc"], again["duplicates"]), (0, 6, 2))
        resend = self.call("dhruva2", "POST", "/leads/bulk", json={"leads": [{"name": "Asha Copy", "phones": "9800000001"}]})
        self.assertEqual((resend.json()["duplicates_skipped"], resend.json()["already_with_koc"]), (0, 1))

    def test_bulk_save_refuses_koc_fields(self):
        for koc in ({"update_status": "interested"}, {"quoted_amount": 5000}, {"needs_intervention": True},
                    {"needs_intervention": "Yes"}, {"follow_up_date": "2026-12-01"}, {"comments": "x"}):
            resp = self.call("dhruva", "POST", "/leads/bulk",
                             json={"leads": [{"name": "Fine", "phones": "9845022222"}, {"name": "Koc", **koc}]})
            self.assertEqual(resp.status_code, 403, koc)
            self.assertIn(next(iter(koc)), resp.json()["detail"])
        with Session(self.engine) as s:
            self.assertEqual(s.exec(select(DhruvaLead)).all(), [])                  # nothing saved
        # Empty / null / "No" KOC values (what a preview could send) are fine
        resp = self.call("dhruva", "POST", "/leads/bulk", json={"leads": [
            {"name": "Ok One", "phones": "9845022223", "update_status": None, "quoted_amount": "",
             "needs_intervention": "No"},
            {"name": "Ok Two", "needs_intervention": False}]})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["added"], 2)
        # Validation as for admins
        resp = self.call("dhruva", "POST", "/leads/bulk", json={"leads": [{"phones": "12345"}]}).json()
        self.assertEqual((resp["added"], resp["failed"]), (0, 1))
        self.assertEqual({e["field"] for e in resp["errors"]}, {"name", "phones"})

    def test_view_only_and_vendor_logins_stay_403(self):
        for who in ("viewer", "phodeo"):
            self.assertEqual(self.preview(who).status_code, 403, who)
            self.assertEqual(self.call(who, "POST", "/leads/bulk", json={"leads": []}).status_code, 403, who)
        self.assertEqual(self.call("viewer", "GET", "/leads/template").status_code, 200)


if __name__ == "__main__":
    unittest.main()
