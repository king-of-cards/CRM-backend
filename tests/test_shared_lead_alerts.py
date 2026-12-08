"""WhatsApp alerts about leads shared with KOC (app/services/shared_lead_alerts.py): the upload summary
of Vendor -> KOC and Dhruva -> KOC uploads and single adds (who gets it, its counts) and the store
visit alerts found by the scan (go-live, matching, once per visit / vendor / phone, branch, activity,
no backlog). In-memory SQLite; the workflow database and KwikEngage are fakes."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from sqlmodel import Session, select

from tests.test_crm_leads_api import API
from tests.test_vendor_alerts import VendorAlertBase
from tests.whatsapp_helpers import add_contacts, contact

from app.core.config import settings
from app.models.dhruva import DhruvaLead
from app.models.lead_activity import LeadActivity
from app.models.user import User
from app.models.vendor_to_koc import VendorToKocLead
from app.models.whatsapp_alert import (
    MessageKind, RecipientType, StoreVisitAlert, VendorAlertBaseline, VisitState, WhatsAppContact, WhatsAppMessage,
)
from app.services import shared_lead_alerts as sla
from app.services import vendor_alerts, whatsapp_alerts

VTK = f"{API}/vendor-to-koc"
DHRUVA = f"{API}/dhruva"
LEAD = {"name": "Asha Rao", "date": "2026-11-20", "phone": "9845012345", "city": "Bengaluru"}


class SharedLeadAlertBase(VendorAlertBase):
    def setUp(self):
        super().setUp()
        self.visits: list[sla.Visit] = []
        self.visit_patch = mock.patch.object(sla, "_workflow_visits", lambda since: [v for v in self.visits if v.at > since])
        self.visit_patch.start()
        with Session(self.engine) as s:
            dhruva = User(name="Dhruva One", email="dhruva1@example.com", hashed_password="x", role="dhruva")
            s.add(dhruva)
            s.commit()
            s.refresh(dhruva)
            self.users["dhruva"] = dhruva
        self.koc_id, = add_contacts(self.engine, contact("Owner", "+919900000001"))     # a KOC contact

    def tearDown(self):
        self.visit_patch.stop()
        super().tearDown()

    def messages(self, kind=None) -> list[WhatsAppMessage]:
        with Session(self.engine) as s:
            q = select(WhatsAppMessage).where(WhatsAppMessage.kind != MessageKind.TEST)
            if kind:
                q = q.where(WhatsAppMessage.kind == kind)
            return list(s.exec(q.order_by(WhatsAppMessage.id)).all())

    def vtk_add(self, lead=LEAD, who="phodeo"):
        with self.logged_in(who):
            return self.client.post(f"{VTK}/leads", json=lead)

    def dhruva_add(self, who="dhruva", **values):
        with self.logged_in(who):
            return self.client.post(f"{DHRUVA}/leads", json=values)


class UploadSummaryTests(SharedLeadAlertBase):
    def test_vendor_upload_goes_to_the_vendor_and_the_admins(self):
        self.add_number("phodeo", "9845000001", "Phodeo owner")
        self.add_number("phodeo", "9845000002", "Paused", active=False)
        self.add_number("rj", "9845000003", "RJ owner")
        self.assertEqual(self.vtk_add().status_code, 201)
        rows = self.messages()
        self.assertEqual([(r.recipient_type, r.to_phone) for r in rows],
                         [(RecipientType.VENDOR, "+919845000001"), (RecipientType.ADMIN, "+919900000001")])
        self.assertEqual({(r.kind, r.template_id, r.vendor_id, tuple(r.parameters)) for r in rows},
                         {(MessageKind.UPLOAD_SUMMARY, "upload_tpl", self.vendor_ids["phodeo"], ("Phodeo", "1", "0", "1"))})

    def test_vendor_paused_only_the_admins(self):
        self.add_number("phodeo", "9845000001")
        self.pause("phodeo")
        self.assertEqual(self.vtk_add().status_code, 201)
        self.assertEqual([r.recipient_type for r in self.messages()], [RecipientType.ADMIN])

    def test_toggles_and_template_switch(self):
        self.add_number("phodeo", "9845000001", alerts={"upload_summary": False})
        self.add_koc("9845000009", "KOC no summaries", alerts={"upload_summary": False})
        self.assertEqual(self.vtk_add().status_code, 201)
        self.assertEqual([r.to_phone for r in self.messages()], ["+919900000001"])      # toggles off: not them
        resp = self.api("patch", "/templates/upload_summary", json={"enabled": False})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.vtk_add(dict(LEAD, phone="9845012399")).status_code, 201)
        self.assertEqual(len(self.messages()), 1)                                        # template off: nothing
        self.api("patch", "/templates/upload_summary", json={"enabled": True, "template_id": "new_tpl", "language": "en_GB"})
        self.assertEqual(self.vtk_add(dict(LEAD, phone="9845012398")).status_code, 201)
        self.assertEqual([(r.template_id, r.language) for r in self.messages()[1:]], [("new_tpl", "en_GB")])

    def test_dhruva_single_and_bulk_go_to_the_admins_only(self):
        self.add_number("phodeo", "9845000001")
        resp = self.dhruva_add(name="Wedding A", phones=["9845011001"])
        self.assertEqual(resp.status_code, 201, resp.text)
        with self.logged_in("dhruva"):
            bulk = self.client.post(f"{DHRUVA}/leads/bulk", json={"leads": [
                {"name": "B", "phones": ["9845011002"]}, {"name": "Again A", "phones": ["9845011001"]},
                {"name": "Bad", "phones": ["12"]}]})
        self.assertEqual(bulk.status_code, 200, bulk.text)
        rows = self.messages()
        self.assertEqual([(r.recipient_type, r.source, r.vendor_id) for r in rows],
                         [(RecipientType.ADMIN, "dhruva", None)] * 2)
        # "Again A" is a saved Dhruva lead's phone: already present ({{3}})
        self.assertEqual([r.parameters for r in rows], [["Dhruva", "1", "0", "1"], ["Dhruva", "3", "1", "1"]])

    def test_dhruva_already_present_sends_errors_do_not(self):
        self.sheet_whatsapp(phone="919845022222")                       # KOC already has it: an International lead
        self.assertEqual(self.dhruva_add(name="Known", phones=["9845022222"]).status_code, 409)
        self.assertEqual([r.parameters for r in self.messages()], [["Dhruva", "1", "1", "0"]])
        self.assertEqual(self.dhruva_add(name="New", phones=["9845022223"]).status_code, 201)
        self.assertEqual(self.dhruva_add(name="New again", phones=["9845022223"]).status_code, 409)   # a Dhruva lead's
        self.assertEqual(self.dhruva_add(name="Bad", phones=["12"]).status_code, 422)
        self.assertEqual([r.parameters for r in self.messages()],
                         [["Dhruva", "1", "1", "0"], ["Dhruva", "1", "0", "1"], ["Dhruva", "1", "1", "0"]])

    def test_no_parameter_is_ever_empty(self):
        self.assertEqual(sla.upload_parameters("", 0, 0, 0), ["-", "0", "0", "0"])
        params = sla.visit_parameters("Phodeo", "  ", "9845012345", None, datetime(2026, 12, 4, 20, 0))
        self.assertEqual(params, ["Phodeo", "9845012345", "our store", "5 Dec 2026"])   # 20:00 UTC = next day in India


class StoreVisitTests(SharedLeadAlertBase):
    def start(self) -> datetime:
        """The first scan: go-live = now. Returns go-live (naive UTC)."""
        self.scan()
        with Session(self.engine) as s:
            return vendor_alerts._naive(s.get(VendorAlertBaseline, sla.VISIT_SOURCE).started_at)

    def visit(self, vid, phone, at, branch="4"):
        self.visits.append(sla.Visit(str(vid), phone, at, branch))

    def ledger(self) -> list[StoreVisitAlert]:
        with Session(self.engine) as s:
            return list(s.exec(select(StoreVisitAlert).order_by(StoreVisitAlert.id)).all())

    def activity(self, source, lead_id) -> list[str]:
        with Session(self.engine) as s:
            return [a.new_value for a in s.exec(select(LeadActivity).where(
                LeadActivity.source == source, LeadActivity.lead_key == str(lead_id),
                LeadActivity.action == "store_visit"))]

    def share_at(self, phone, when: datetime) -> None:
        with Session(self.engine) as s:
            for lead in s.exec(select(VendorToKocLead).where(VendorToKocLead.phone == phone)):
                lead.created_at = when
                s.add(lead)
            s.commit()

    def vtk_lead_id(self, phone) -> int:
        with Session(self.engine) as s:
            return s.exec(select(VendorToKocLead.id).where(VendorToKocLead.phone == phone)).first()

    def test_vendor_lead_visit_alerts_vendor_and_admins_once(self):
        self.add_number("phodeo", "9845000001")
        self.assertEqual(self.vtk_add().status_code, 201)
        go_live = self.start()
        self.visit(500, "9845012345", go_live - timedelta(minutes=1))             # before go-live: never
        self.visit(501, "9845012345", go_live + timedelta(minutes=1))
        self.visit(502, "9845099999", go_live + timedelta(minutes=1))             # nobody shared it
        result = self.scan()
        self.assertEqual(result["store_visit"], {VisitState.ALERTED: 1, "messages": 2})
        rows = self.messages(MessageKind.STORE_VISIT)
        self.assertEqual([r.recipient_type for r in rows], [RecipientType.VENDOR, RecipientType.ADMIN])
        self.assertEqual(rows[0].parameters, ["Phodeo", "Asha Rao, 9845012345", "Jayanagar",
                                              sla.date_label(go_live + timedelta(minutes=1))])
        self.assertEqual((rows[0].template_id, rows[0].lead_key, rows[0].source), ("visit_tpl", "501", "vendor_to_koc"))
        self.assertEqual(self.activity("vendor_to_koc", self.vtk_lead_id("9845012345")),
                         [f"Visited Jayanagar on {sla.date_label(go_live + timedelta(minutes=1))}"])
        self.assertEqual(self.scan().get("store_visit"), None)                       # never twice
        self.assertEqual(len(self.messages(MessageKind.STORE_VISIT)), 2)
        with self.logged_in("phodeo"):                                               # the vendor sees it too
            items = self.client.get(f"{VTK}/leads/{self.vtk_lead_id('9845012345')}/activity").json()["items"]
        self.assertIn("store_visit", [i["field"] for i in items])

    def test_dhruva_visit_matches_any_phone_and_goes_to_admins(self):
        self.add_number("phodeo", "9845000001")
        self.assertEqual(self.dhruva_add(name="Two phones", phones=["9845033301", "9845033302"]).status_code, 201)
        go_live = self.start()
        self.visit(600, "9845033302", go_live + timedelta(minutes=2), branch="99")     # unknown branch
        self.scan()
        rows = self.messages(MessageKind.STORE_VISIT)
        self.assertEqual([(r.recipient_type, r.vendor_id) for r in rows], [(RecipientType.ADMIN, None)])
        self.assertEqual(rows[0].parameters[:3], ["Dhruva", "Two phones, 9845033302", "our store"])
        with Session(self.engine) as s:
            lead_id = s.exec(select(DhruvaLead.id)).one()
        self.assertEqual(len(self.activity("dhruva", lead_id)), 1)

    def test_once_per_visit_vendor_and_phone_with_activity_on_each_lead(self):
        self.assertEqual(self.vtk_add().status_code, 201)
        with Session(self.engine) as s:          # the same phone twice for Phodeo and once for RJ: saved before
            now = whatsapp_alerts.utcnow()      # the 2026-12-08 upload rules (an upload now refuses them)
            for vendor, name in (("phodeo", "Asha again"), ("rj", "RJ's Asha")):
                s.add(VendorToKocLead(vendor_id=self.vendor_ids[vendor], name=name, phone="9845012345",
                                      city="Bengaluru", source="manual", created_by=self.users[vendor].id,
                                      created_at=now, updated_at=now))
            s.commit()
        go_live = self.start()
        self.visit(700, "9845012345", go_live + timedelta(minutes=1))
        self.scan()
        ledger = self.ledger()
        self.assertEqual(sorted((r.owner_key, len(r.lead_ids)) for r in ledger),
                         sorted([(f"vendor:{self.vendor_ids['phodeo']}", 2), (f"vendor:{self.vendor_ids['rj']}", 1)]))
        admin = [r.parameters[0] for r in self.messages(MessageKind.STORE_VISIT)]
        self.assertEqual(sorted(admin), ["Phodeo", "RJ"])                           # one message per vendor (admins)
        with Session(self.engine) as s:
            ids = s.exec(select(VendorToKocLead.id)).all()
        self.assertTrue(all(len(self.activity("vendor_to_koc", i)) == 1 for i in ids))

    def test_visit_before_the_share_date_does_not_count(self):
        go_live = self.start()
        self.visit(800, "9845012345", go_live + timedelta(minutes=1))
        self.scan()                                                                 # nobody had shared it yet
        self.assertEqual(self.vtk_add().status_code, 201)
        self.share_at("9845012345", (go_live + timedelta(minutes=5)).replace(tzinfo=timezone.utc))   # after the visit
        self.scan()
        self.assertEqual((self.ledger(), self.messages(MessageKind.STORE_VISIT)), ([], []))

    def test_no_backlog_while_disabled_or_without_template(self):
        self.assertEqual(self.vtk_add().status_code, 201)
        go_live = self.start()
        self.visit(900, "9845012345", go_live + timedelta(minutes=1))
        with mock.patch.object(settings, "WHATSAPP_ALERTS_ENABLED", False):
            self.scan()
        self.visit(901, "9845012345", go_live + timedelta(minutes=2))
        with mock.patch.object(settings, "KWIKENGAGE_VISIT_TEMPLATE_ID", ""):
            self.scan()
        self.scan()                                                                 # back on: nothing old is sent
        self.assertEqual([r.state for r in self.ledger()], [VisitState.ALERTS_OFF, VisitState.NO_TEMPLATE])
        self.assertEqual(self.messages(MessageKind.STORE_VISIT), [])
        self.assertEqual(len(self.activity("vendor_to_koc", self.vtk_lead_id("9845012345"))), 2)   # still logged

    def test_vendor_off_and_nobody_to_send_to(self):
        self.add_number("phodeo", "9845000001")
        self.assertEqual(self.vtk_add().status_code, 201)
        self.pause("phodeo")
        go_live = self.start()
        self.visit(950, "9845012345", go_live + timedelta(minutes=1))
        self.scan()
        self.assertEqual([r.recipient_type for r in self.messages(MessageKind.STORE_VISIT)], [RecipientType.ADMIN])
        with Session(self.engine) as s:
            for r in s.exec(select(WhatsAppContact).where(WhatsAppContact.vendor_id == None)):  # noqa: E711
                r.is_active = False
                s.add(r)
            s.commit()
        self.visit(951, "9845012345", go_live + timedelta(minutes=2))
        self.scan()
        self.assertEqual([r.state for r in self.ledger()], [VisitState.ALERTED, VisitState.VENDOR_OFF])
        self.pause("phodeo", False)                                                    # not paused: no one active
        with Session(self.engine) as s:
            for r in s.exec(select(WhatsAppContact)):
                r.is_active = False
                s.add(r)
            s.commit()
        self.visit(952, "9845012345", go_live + timedelta(minutes=3))
        self.scan()
        self.assertEqual(self.ledger()[-1].state, VisitState.NO_NUMBERS)

    def test_branches_decide_who_hears_of_a_visit(self):
        self.add_number("phodeo", "9845000001", "Jayanagar only", all_branches=False, branch_ids=["4"])
        self.add_number("phodeo", "9845000002", "Chamrajpet only", all_branches=False, branch_ids=["1"])
        self.assertEqual(self.vtk_add().status_code, 201)
        go_live = self.start()
        self.visit(960, "9845012345", go_live + timedelta(minutes=1), branch="4")
        self.visit(961, "9845012345", go_live + timedelta(minutes=2), branch="1")
        self.scan()
        rows = self.messages(MessageKind.STORE_VISIT)
        self.assertEqual(sorted((r.lead_key, r.recipient_name) for r in rows),
                         [("960", "Jayanagar only"), ("960", "Owner"), ("961", "Chamrajpet only"), ("961", "Owner")])
    def test_dhruva_contacts_get_dhruvas_alerts_only(self):
        d = self.api("post", "/contacts", json={"name": "Dhruva desk", "phone": "9845000007", "owner": "dhruva",
                                                "all_branches": False, "branch_ids": ["1"]}).json()
        self.add_number("phodeo", "9845000001")
        # Upload summaries: Dhruva's go to the Dhruva contact (no branch) + KOC; Phodeo's not to Dhruva's
        self.assertEqual(self.dhruva_add(name="Two phones", phones=["9845033301", "9845033302"]).status_code, 201)
        self.assertEqual(self.vtk_add().status_code, 201)
        self.assertEqual([(r.source, r.recipient_type, r.recipient_name) for r in self.messages(MessageKind.UPLOAD_SUMMARY)],
                         [("dhruva", "dhruva", "Dhruva desk"), ("dhruva", "admin", "Owner"),
                          ("vendor_to_koc", "vendor", "Owner"), ("vendor_to_koc", "admin", "Owner")])
        # Store visits: the Dhruva contact's branch list applies (Chamrajpet only)
        go_live = self.start()
        self.visit(610, "9845033302", go_live + timedelta(minutes=1), branch="4")
        self.visit(611, "9845033301", go_live + timedelta(minutes=2), branch="1")
        self.visit(612, "9845012345", go_live + timedelta(minutes=3), branch="1")     # Phodeo's lead
        self.scan()
        self.assertEqual(sorted((r.lead_key, r.recipient_type) for r in self.messages(MessageKind.STORE_VISIT)),
                         [("610", "admin"), ("611", "admin"), ("611", "dhruva"), ("612", "admin"), ("612", "vendor")])
        # Paused, and no KOC contact: recorded as vendor_off (the owner paused), nothing sent later
        self.api("put", "/dhruva/paused", json={"paused": True})
        self.api("patch", f"/contacts/{self.koc_id}", json={"is_active": False})
        self.visit(613, "9845033301", go_live + timedelta(minutes=4), branch="1")
        self.scan()
        self.assertEqual(self.ledger()[-1].state, VisitState.VENDOR_OFF)
        self.api("put", "/dhruva/paused", json={"paused": False})
        self.scan()
        self.assertEqual(len([r for r in self.messages(MessageKind.STORE_VISIT) if r.lead_key == "613"]), 0)
        self.assertEqual(self.api("get", "/messages", params={"recipient_type": "dhruva"}).json()["total"], 2)
        self.assertEqual(d["owner"], "dhruva")

    def test_old_visits_are_not_read(self):
        self.assertEqual(self.vtk_add().status_code, 201)
        self.share_at("9845012345", datetime(2026, 2, 1, tzinfo=timezone.utc))
        with Session(self.engine) as s:                         # alerts started long ago, the server was down
            s.add(VendorAlertBaseline(source=sla.VISIT_SOURCE, started_at=datetime(2026, 1, 1, tzinfo=timezone.utc), pairs=0))
            s.commit()
        now = vendor_alerts._naive(whatsapp_alerts.utcnow())
        self.visit(990, "9845012345", now - timedelta(days=sla.VISIT_DAYS + 1))
        self.visit(991, "9845012345", now - timedelta(days=1))
        self.scan()
        self.assertEqual([r.visit_id for r in self.ledger()], ["991"])

    def test_api_ledger_status_and_test_send(self):
        self.assertEqual(self.vtk_add().status_code, 201)
        go_live = self.start()
        self.visit(1000, "9845012345", go_live + timedelta(minutes=1))
        self.scan()
        body = self.api("get", "/store-visit-alerts", who="viewer").json()
        self.assertEqual((body["total"], body["items"][0]["visit_id"], body["items"][0]["branch"]), (1, "1000", "Jayanagar"))
        self.assertEqual(self.api("get", "/store-visit-alerts", params={"flow": "dhruva"}).json()["total"], 0)
        self.assertEqual(self.api("get", "/store-visit-alerts", who="phodeo").status_code, 403)
        status_ = self.api("get", "/status").json()
        templates = {t["alert_type"]: t["template_id"] for t in status_["templates"]}
        self.assertEqual((templates["upload_summary"], templates["store_visit"]), ("upload_tpl", "visit_tpl"))
        self.assertIsNotNone(status_["store_visit_alerts_started"])
        self.assertNotIn(sla.VISIT_SOURCE, status_["vendor_alerts_started"])
        self.assertEqual(self.api("get", "/messages", params={"kind": "store_visit"}).json()["total"], 1)
        n = self.add_number("phodeo", "9845000001")
        sent = []
        with mock.patch.object(whatsapp_alerts, "send_message", lambda db, m, **kw: sent.append(m) or m):
            resp = self.api("post", f"/contacts/{n['id']}/test", json={"template": "store_visit"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual((sent[0].template_id, sent[0].parameters[0]), ("visit_tpl", "Phodeo"))


if __name__ == "__main__":
    unittest.main()
