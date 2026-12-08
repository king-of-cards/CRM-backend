"""WhatsApp alerts to vendors (app/services/vendor_alerts.py) and the contacts API: contacts (KOC and
vendor), vendor pauses, the change log, and the alerts when KOC -> Vendors leads are assigned: go-live
baseline, scans, manual assignments, uploads, the 7-day rule, never twice, no backlog.
In-memory SQLite; KwikEngage is never really called."""
import unittest
from datetime import timedelta
from unittest import mock

import httpx
from sqlmodel import Session, select

from tests.test_crm_leads_api import API, ApiTestBase

from app.core.config import settings
from app.models.user import User
from app.models.wedding_lead import WeddingLead
from app.models.whatsapp_alert import (
    AlertState, AlertType, MessageKind, RecipientType, VendorAlertBaseline, VendorLeadAlert, WhatsAppChangeLog,
    WhatsAppMessage,
)
from app.models.whatsapp_lead import WhatsAppLead
from app.services import kwikengage, vendor_alerts, whatsapp_alerts

WA = f"{API}/whatsapp-alerts"
SETTINGS = {
    "WHATSAPP_ALERTS_ENABLED": True, "KWIKENGAGE_API_KEY": "test-key",
    "KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID": "upload_tpl", "KWIKENGAGE_VISIT_TEMPLATE_ID": "visit_tpl",
    "KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID": "vendor_lead_tpl", "KWIKENGAGE_VENDOR_BULK_TEMPLATE_ID": "vendor_bulk_tpl",
    "KWIKENGAGE_TEMPLATE_LANGUAGE": "en", "KWIKENGAGE_PHONE_FORMAT": "digits",
    "VENDOR_ASSIGNMENT_ALERTS_ENABLED": True,      # off by default; these tests are about the feature
}


class VendorAlertBase(ApiTestBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.settings_patches = [mock.patch.object(settings, k, v) for k, v in SETTINGS.items()]
        for p in self.settings_patches:
            p.start()
        with Session(self.engine) as s:
            viewer = User(name="Viewer", email="viewer@example.com", hashed_password="x", role="viewer")
            s.add(viewer)
            s.commit()
            s.refresh(viewer)
            self.users["viewer"] = viewer
        self.n = 0

    def tearDown(self):
        for p in self.settings_patches:
            p.stop()
        super().tearDown()

    # ── helpers ──
    def api(self, method, path, who="admin", **kw):
        with self.logged_in(who):
            return getattr(self.client, method)(f"{WA}{path}", **kw)

    def add_number(self, vendor, phone, name="Owner", active=True, **extra) -> dict:
        """A vendor's contact through the API (default toggles: all four)."""
        resp = self.api("post", "/contacts", json={"name": name, "phone": phone, "is_active": active,
                                                   "vendor_id": self.vendor_ids[vendor], **extra})
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    def add_koc(self, phone, name="KOC", **extra) -> dict:
        """A KOC contact through the API (default toggles: upload summary + store visit)."""
        resp = self.api("post", "/contacts", json={"name": name, "phone": phone, **extra})
        self.assertEqual(resp.status_code, 201, resp.text)
        return resp.json()

    def pause(self, vendor, paused=True):
        resp = self.api("put", f"/vendors/{self.vendor_ids[vendor]}/paused", json={"paused": paused})
        self.assertEqual(resp.status_code, 200, resp.text)

    def sheet_wedding(self, name, *, city="Bangalore", shared_with=None, age_days=0, seen_days=0) -> str:
        """A wedding lead as the sheet sync saves it (Bangalore -> Phodeo automatically)."""
        self.n += 1
        now = whatsapp_alerts.utcnow()
        key = f"wd{self.n:038d}"
        with Session(self.engine) as s:
            s.add(WeddingLead(sheet_key=key, origin="sheet", name=name, city=city, shared_with=shared_with,
                              phone=f"91984560{self.n:04d}", phone_e164=f"+91984560{self.n:04d}", row_hash="",
                              submitted_at=now - timedelta(days=age_days), first_seen_at=now - timedelta(days=seen_days),
                              updated_at=now))
            s.commit()
        return key

    def sheet_whatsapp(self, phone="971500000009") -> str:
        self.n += 1
        now = whatsapp_alerts.utcnow()
        key = f"wa{self.n:038d}"
        with Session(self.engine) as s:
            s.add(WhatsAppLead(sheet_key=key, origin="sheet", country="UAE", phone=phone, phone_e164="+" + phone,
                               row_hash="", submitted_at=now, first_seen_at=now, updated_at=now))
            s.commit()
        return key

    def scan(self) -> dict:
        with Session(self.engine) as s:
            return vendor_alerts.scan(s)

    def vendor_messages(self, vendor=None) -> list[WhatsAppMessage]:
        with Session(self.engine) as s:
            q = select(WhatsAppMessage).where(WhatsAppMessage.recipient_type == RecipientType.VENDOR,
                                              WhatsAppMessage.kind != MessageKind.TEST)
            if vendor:
                q = q.where(WhatsAppMessage.vendor_id == self.vendor_ids[vendor])
            return list(s.exec(q.order_by(WhatsAppMessage.id)).all())

    def ledger(self, key, vendor) -> VendorLeadAlert | None:
        with Session(self.engine) as s:
            return s.exec(select(VendorLeadAlert).where(VendorLeadAlert.lead_key == key,
                                                        VendorLeadAlert.vendor_id == self.vendor_ids[vendor])).first()

    def log(self) -> list[WhatsAppChangeLog]:
        with Session(self.engine) as s:
            return list(s.exec(select(WhatsAppChangeLog).order_by(WhatsAppChangeLog.id)).all())


class ContactsApiTests(VendorAlertBase):
    def test_add_edit_pause_remove_with_log(self):
        phodeo = self.vendor_ids["phodeo"]
        n = self.add_number("phodeo", "98450 12345", "Owner")
        self.assertEqual((n["phone"], n["vendor_id"], n["vendor_name"], n["is_active"], n["all_branches"], n["branch_ids"]),
                         ("+919845012345", phodeo, "Phodeo", True, True, []))
        self.assertEqual(n["alerts"], dict.fromkeys(AlertType.ALL, True))          # a vendor contact: all four
        # Same number, another format: 409 for this vendor; another vendor and KOC may have it
        self.assertEqual(self.api("post", "/contacts", json={"name": "Again", "phone": "+91 9845012345",
                                                             "vendor_id": phodeo}).status_code, 409)
        self.add_number("rj", "9845012345", "RJ owner")
        self.add_koc("9845012345", "KOC too")
        for body in ({"name": "Bad", "phone": "12", "vendor_id": phodeo},
                     {"name": "X", "phone": "9845012399", "vendor_id": 9999},                       # no such vendor
                     {"name": "X", "phone": "9845012399", "all_branches": False, "branch_ids": []},
                     {"name": "X", "phone": "9845012399", "all_branches": False, "branch_ids": ["999"]},
                     {"name": "X", "phone": "9845012399", "alerts": {"nope": True}}):
            self.assertEqual(self.api("post", "/contacts", json=body).status_code, 422, body)

        cid = n["id"]
        self.assertEqual(self.api("patch", f"/contacts/{cid}", json={"is_active": False}).json()["is_active"], False)
        out = self.api("patch", f"/contacts/{cid}", json={"name": "Owner 2", "phone": "9845012346"}).json()
        self.assertEqual((out["name"], out["phone"]), ("Owner 2", "+919845012346"))
        self.assertEqual(self.api("patch", f"/contacts/{cid}", json={"name": "Owner 2"}).status_code, 200)  # no change
        out = self.api("patch", f"/contacts/{cid}", json={"alerts": {"vendor_bulk": False}}).json()
        self.assertEqual(out["alerts"], {"upload_summary": True, "store_visit": True, "vendor_lead": True,
                                         "vendor_bulk": False})                        # only the toggle sent
        out = self.api("patch", f"/contacts/{cid}", json={"all_branches": False, "branch_ids": ["4", "4", "1"]}).json()
        self.assertEqual((out["all_branches"], out["branch_ids"]), (False, ["4", "1"]))
        self.assertEqual(self.api("get", "/contacts", params={"vendor_id": phodeo}).json()[0]["name"], "Owner 2")
        self.assertEqual(self.api("delete", f"/contacts/{cid}").status_code, 204)
        self.assertEqual(self.api("get", "/contacts", params={"vendor_id": phodeo}).json(), [])
        self.assertEqual(self.api("delete", f"/contacts/{cid}").status_code, 404)

        rows = [r for r in self.log() if r.vendor_id == phodeo]
        self.assertEqual([r.action for r in rows], ["added", "paused", "edited", "edited", "edited", "removed"])
        self.assertEqual({r.kind for r in rows}, {"contact"})
        self.assertIsNone(rows[0].before)
        self.assertEqual(rows[0].after["phone"], "+919845012345")
        self.assertEqual((rows[1].before["is_active"], rows[1].after["is_active"]), (True, False))
        self.assertEqual((rows[2].before["name"], rows[2].after["name"]), ("Owner", "Owner 2"))
        self.assertEqual((rows[3].before["alerts"]["vendor_bulk"], rows[3].after["alerts"]["vendor_bulk"]), (True, False))
        self.assertEqual((rows[4].before["branch_ids"], rows[4].after["branch_ids"]), ([], ["4", "1"]))
        self.assertEqual((rows[5].before["phone"], rows[5].after), ("+919845012346", None))
        self.assertEqual({r.actor_name for r in rows}, {"Admin"})

        resp = self.api("get", "/log", params={"kind": "contact", "vendor_id": phodeo})
        self.assertEqual([i["action"] for i in resp.json()["items"]],
                         ["removed", "edited", "edited", "edited", "paused", "added"])

    def test_koc_contacts_filters_and_moving_between_owners(self):
        k = self.add_koc("9900000001", "Boss", alerts={"vendor_lead": True})
        self.assertEqual(k["alerts"], {"upload_summary": True, "store_visit": True, "vendor_lead": True,
                                       "vendor_bulk": False})                             # KOC defaults + the one sent
        self.add_number("phodeo", "9845012345", "Phodeo owner", active=False)
        self.add_number("rj", "9900000001", "RJ owner")
        self.assertEqual([c["name"] for c in self.api("get", "/contacts").json()], ["Boss", "Phodeo owner", "RJ owner"])
        self.assertEqual([c["name"] for c in self.api("get", "/contacts", params={"koc": True}).json()], ["Boss"])
        self.assertEqual(len(self.api("get", "/contacts", params={"koc": False}).json()), 2)
        self.assertEqual([c["name"] for c in self.api("get", "/contacts", params={"active": False}).json()], ["Phodeo owner"])
        # KOC -> RJ: RJ already has the number (409, unchanged); -> Phodeo: moved, logged
        self.assertEqual(self.api("patch", f"/contacts/{k['id']}", json={"vendor_id": self.vendor_ids["rj"]}).status_code, 409)
        moved = self.api("patch", f"/contacts/{k['id']}", json={"vendor_id": self.vendor_ids["phodeo"]}).json()
        self.assertEqual((moved["vendor_id"], moved["vendor_name"]), (self.vendor_ids["phodeo"], "Phodeo"))
        back = self.api("patch", f"/contacts/{k['id']}", json={"vendor_id": None}).json()
        self.assertIsNone(back["vendor_id"])
        rows = [r for r in self.log() if r.number_id == k["id"]]
        self.assertEqual([(r.action, r.before and r.before["vendor_id"], r.after["vendor_id"]) for r in rows],
                         [("added", None, None), ("edited", None, self.vendor_ids["phodeo"]),
                          ("edited", self.vendor_ids["phodeo"], None)])

    def test_who_may_do_what(self):
        phodeo = self.vendor_ids["phodeo"]
        n = self.add_number("phodeo", "9845012345")
        for path in ("/vendors", "/contacts", "/templates", "/log", "/vendor-lead-alerts", "/status"):
            self.assertEqual(self.api("get", path, who="viewer").status_code, 200, path)
            self.assertEqual(self.api("get", path, who="phodeo").status_code, 403, path)
        self.assertEqual(self.api("post", "/contacts", who="viewer",
                                  json={"name": "X", "phone": "9845012399"}).status_code, 403)
        self.assertEqual(self.api("patch", f"/contacts/{n['id']}", who="phodeo", json={"is_active": False}).status_code, 403)
        self.assertEqual(self.api("delete", f"/contacts/{n['id']}", who="viewer").status_code, 403)
        self.assertEqual(self.api("put", f"/vendors/{phodeo}/paused", who="viewer", json={"paused": True}).status_code, 403)
        self.assertEqual(self.api("patch", "/templates/vendor_lead", who="viewer", json={"enabled": False}).status_code, 403)
        # The old paths are gone
        for method, path in (("get", "/recipients"), ("post", "/test"), ("get", f"/vendors/{phodeo}/numbers"),
                             ("put", f"/vendors/{phodeo}/alerts"), ("patch", f"/vendor-numbers/{n['id']}")):
            kw = {} if method == "get" else {"json": {}}
            self.assertIn(self.api(method, path, **kw).status_code, (404, 405), path)

    def test_vendor_pause_is_logged_once_per_change(self):
        phodeo = self.vendor_ids["phodeo"]
        self.add_number("phodeo", "9845012345")
        self.assertEqual(self.api("put", f"/vendors/{phodeo}/paused", json={"paused": True}).json()["paused"], True)
        self.api("put", f"/vendors/{phodeo}/paused", json={"paused": True})             # no change: not logged
        vendors = {v["vendor_id"]: v for v in self.api("get", "/vendors").json()}
        self.assertEqual((vendors[phodeo]["paused"], vendors[phodeo]["contacts"], vendors[phodeo]["active_contacts"]),
                         (True, 1, 1))
        self.assertEqual(self.api("get", "/status").json()["vendors_paused"], 1)
        self.api("put", f"/vendors/{phodeo}/paused", json={"paused": False})
        rows = [r for r in self.log() if r.kind == "vendor_paused"]
        self.assertEqual([(r.action, r.vendor_id, r.before, r.after) for r in rows],
                         [("paused", phodeo, {"paused": False}, {"paused": True}),
                          ("unpaused", phodeo, {"paused": True}, {"paused": False})])
        self.assertFalse({v["vendor_id"]: v for v in self.api("get", "/vendors").json()}[phodeo]["paused"])
        self.assertEqual(self.api("put", "/vendors/9999/paused", json={"paused": True}).status_code, 404)

    def test_test_send_is_logged(self):
        n = self.add_number("phodeo", "9845012345")
        with mock.patch.object(kwikengage.httpx, "post", return_value=httpx.Response(
                200, json={"status": "success", "message_id": "t-1"})) as post, \
                mock.patch.object(settings, "WHATSAPP_ALERTS_ENABLED", False):
            resp = self.api("post", f"/contacts/{n['id']}/test", json={"template": "vendor_bulk"})
        self.assertEqual(resp.status_code, 200, resp.text)
        out = resp.json()
        self.assertEqual((out["kind"], out["recipient_type"], out["status"], out["template_id"], out["vendor_id"]),
                         ("test", "vendor", "sent", "vendor_bulk_tpl", self.vendor_ids["phodeo"]))
        self.assertEqual(out["parameters"][1:], ["Phodeo", "4", "Spin 3, Wedding 1"])
        self.assertEqual(post.call_count, 1)
        test_log = [r for r in self.log() if r.action == "test"]
        self.assertEqual((test_log[0].kind, test_log[0].after["template"], test_log[0].after["status"]),
                         ("contact", "vendor_bulk", "accepted"))
        with mock.patch.object(settings, "KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID", ""):
            self.assertEqual(self.api("post", f"/contacts/{n['id']}/test", json={"template": "vendor_lead"}).status_code, 400)
        with mock.patch.object(settings, "KWIKENGAGE_API_KEY", ""):
            self.assertEqual(self.api("post", f"/contacts/{n['id']}/test", json={}).status_code, 400)
        # A KOC contact's test send is logged too; and through the template's test path
        k = self.add_koc("9900000001", "Owner")
        with mock.patch.object(kwikengage.httpx, "post", side_effect=httpx.ConnectError("down")):
            self.assertEqual(self.api("post", "/templates/store_visit/test", json={"contact_id": k["id"]}).json()["status"],
                             "failed")
        last = self.log()[-1]
        self.assertEqual((last.kind, last.action, last.number_id, last.after["template"], last.after["status"]),
                         ("contact", "test", k["id"], "store_visit", "failed"))
        self.assertEqual(self.api("post", "/templates/store_visit/test", json={"contact_id": 999}).status_code, 404)


class AlertTests(VendorAlertBase):
    def setUp(self):
        super().setUp()
        self.add_number("phodeo", "9845012345", "Phodeo owner")
        self.add_number("phodeo", "9845012346", "Phodeo manager")
        self.add_number("phodeo", "9845012347", "Paused", active=False)
        self.add_number("rj", "9845022222", "RJ owner")
        self.old = self.sheet_wedding("Existing")                       # exists at go-live
        self.assertEqual(self.scan()["wedding"], {"baseline": 1})       # first scan: go-live, nothing sent

    def test_existing_leads_never_alert_and_new_ones_do_once(self):
        self.assertEqual(self.vendor_messages(), [])
        self.assertEqual(self.ledger(self.old, "phodeo").state, AlertState.BASELINE)
        key = self.sheet_wedding("Asha")                                # a new sheet lead: Phodeo automatically
        self.scan()
        msgs = self.vendor_messages()
        self.assertEqual([m.recipient_name for m in msgs], ["Phodeo owner", "Phodeo manager"])   # active contacts only
        m = msgs[0]
        self.assertEqual((m.kind, m.template_id, m.source, m.lead_key, m.vendor_id),
                         ("vendor_assigned", "vendor_lead_tpl", "wedding", key, self.vendor_ids["phodeo"]))
        self.assertEqual(m.parameters[:5], ["Phodeo", "Asha", "919845600002", "Bangalore", "Wedding"])
        self.assertEqual(m.parameters[5], whatsapp_alerts.today_label())
        self.assertEqual(self.ledger(key, "phodeo").state, AlertState.ALERTED)
        self.scan()                                                     # never twice
        self.assertEqual(len(self.vendor_messages()), 2)
        # In the log, filtered by vendor
        items = self.api("get", "/messages", params={"recipient_type": "vendor",
                                                     "vendor_id": self.vendor_ids["phodeo"]}).json()["items"]
        self.assertEqual({(i["recipient_type"], i["lead_key"]) for i in items}, {("vendor", key)})
        self.assertEqual(self.api("get", "/messages", params={"recipient_type": "admin"}).json()["total"], 0)

    def test_several_new_leads_in_one_scan_send_one_summary_per_vendor(self):
        self.sheet_wedding("A")
        self.sheet_wedding("B")
        self.sheet_wedding("C", city="Mumbai", shared_with="RJ")       # sheet vendor RJ
        self.sheet_whatsapp()                                           # OHP: no contacts
        counts = self.scan()["new"]
        self.assertEqual((counts["alerted"], counts["no_numbers"], counts["messages"]), (3, 1, 3))
        phodeo = self.vendor_messages("phodeo")
        self.assertEqual([m.kind for m in phodeo], ["vendor_assigned_bulk"] * 2)
        self.assertEqual(phodeo[0].parameters[1:], ["Phodeo", "2", "Wedding 2"])
        self.assertEqual((phodeo[0].template_id, phodeo[0].lead_count, phodeo[0].lead_key), ("vendor_bulk_tpl", 2, None))
        rj = self.vendor_messages("rj")
        self.assertEqual([(m.kind, m.parameters[1]) for m in rj], [("vendor_assigned", "C")])

    def test_old_leads_do_not_alert_automatically(self):
        stale = self.sheet_wedding("Ten days", age_days=10)             # submitted 10 days ago
        before = self.sheet_wedding("Before go-live", seen_days=1)      # first seen before go-live, a new pair
        self.scan()
        self.assertEqual(self.vendor_messages(), [])
        self.assertEqual(self.ledger(stale, "phodeo").state, AlertState.OLD_LEAD)
        self.assertEqual(self.ledger(before, "phodeo").state, AlertState.OLD_LEAD)

    def test_manual_assignment_always_alerts_once(self):
        stale = self.sheet_wedding("Old one", age_days=30)
        self.scan()
        self.assertEqual(self.ledger(stale, "phodeo").state, AlertState.OLD_LEAD)
        rj = self.vendor_ids["rj"]
        with self.logged_in("admin"):
            self.assertEqual(self.client.post(f"{API}/leads/wedding/{stale}/vendors/{rj}").status_code, 200)
        msgs = self.vendor_messages("rj")
        self.assertEqual([(m.kind, m.lead_key, m.actor_user_id) for m in msgs],
                         [("vendor_assigned", stale, self.admin.id)])
        self.assertEqual(self.ledger(stale, "rj").trigger, "manual")
        # Phodeo was kept (pinned as manual), not newly assigned: nothing for Phodeo
        self.assertEqual(self.vendor_messages("phodeo"), [])
        # Removed and given back: not a second time
        with self.logged_in("admin"):
            self.client.delete(f"{API}/leads/wedding/{stale}/vendors/{rj}")
            self.client.put(f"{API}/leads/wedding/{stale}/crm", json={"vendor_ids": [rj]})
        self.scan()
        self.assertEqual(len(self.vendor_messages("rj")), 1)
        # A manual assignment of a lead whose pair was only recorded (old_lead) alerts now
        with self.logged_in("admin"):
            self.client.put(f"{API}/leads/wedding/{stale}/crm", json={"vendor_ids": [self.vendor_ids['phodeo']]})
        self.assertEqual([m.lead_key for m in self.vendor_messages("phodeo")], [stale] * 2)
        self.assertEqual(self.ledger(stale, "phodeo").state, AlertState.ALERTED)

    def test_disabled_and_paused_vendors_get_no_backlog(self):
        with mock.patch.object(settings, "WHATSAPP_ALERTS_ENABLED", False):
            off = self.sheet_wedding("While disabled")
            self.scan()
        self.assertEqual(self.ledger(off, "phodeo").state, AlertState.ALERTS_OFF)
        self.pause("phodeo")
        switched = self.sheet_wedding("While paused")
        self.scan()
        self.assertEqual(self.ledger(switched, "phodeo").state, AlertState.VENDOR_OFF)
        self.pause("phodeo", False)
        self.scan()
        self.assertEqual(self.vendor_messages(), [])                    # nothing sent later
        with mock.patch.object(settings, "KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID", ""):
            missing = self.sheet_wedding("No template")
            self.scan()
        self.assertEqual(self.ledger(missing, "phodeo").state, AlertState.NO_TEMPLATE)
        self.assertEqual(self.vendor_messages(), [])
        states = {i["state"] for i in self.api("get", "/vendor-lead-alerts",
                                               params={"vendor_id": self.vendor_ids["phodeo"]}).json()["items"]}
        self.assertEqual(states, {"baseline", "alerts_off", "vendor_off", "no_template"})

    def test_an_upload_sends_one_summary_per_vendor_at_once(self):
        rows = [{"row": 2, "values": {"phone": "9845011111", "name": "Up one", "city": "Bangalore",
                                      "submitted_at": "", "assigned_to": "Automatic"}},
                {"row": 3, "values": {"phone": "9845011112", "name": "Up two", "city": "Bangalore",
                                      "assigned_to": "Automatic"}},
                {"row": 4, "values": {"phone": "9845011113", "name": "Too old", "city": "Bangalore",
                                      "submitted_at": "01-10-2026 10:00", "assigned_to": "Automatic"}}]
        with self.logged_in("admin"):
            resp = self.client.post(f"{API}/crm-leads/wedding/import", json={"rows": rows})
        self.assertEqual(resp.json()["counts"]["imported"], 3, resp.text)
        msgs = self.vendor_messages("phodeo")                           # before any scan
        self.assertEqual([m.kind for m in msgs], ["vendor_assigned_bulk"] * 2)
        self.assertEqual(msgs[0].parameters[2:], ["2", "Wedding 2"])
        with Session(self.engine) as s:
            triggers = {(a.trigger, a.state) for a in s.exec(select(VendorLeadAlert).where(VendorLeadAlert.trigger == "import"))}
        self.assertEqual(triggers, {("import", "alerted"), ("import", "old_lead")})
        self.scan()
        self.assertEqual(len(self.vendor_messages()), 2)

    def test_a_single_add_alerts(self):
        with self.logged_in("admin"):
            resp = self.client.post(f"{API}/crm-leads/wedding", json={"values": {
                "phone": "9845011199", "name": "Added", "city": "Bangalore", "submitted_at": "01-10-2026 10:00"}})
        self.assertEqual(resp.status_code, 201, resp.text)
        msgs = self.vendor_messages("phodeo")
        self.assertEqual([(m.kind, m.parameters[1]) for m in msgs], [("vendor_assigned", "Added")] * 2)

    def test_the_same_pair_twice_is_recorded_once(self):
        key = self.sheet_wedding("Twice")
        with Session(self.engine) as s:
            for _ in range(2):
                vendor_alerts.on_assigned(s, "wedding", {key: [(self.vendor_ids["phodeo"], "suggested")]},
                                          manual=False, trigger="scan")
        self.assertEqual(len(self.vendor_messages()), 2)                # 2 contacts, once
        with Session(self.engine) as s:
            self.assertEqual(len(s.exec(select(VendorLeadAlert).where(VendorLeadAlert.lead_key == key)).all()), 1)

    def test_spin_workflow_lead(self):
        import tests.test_crm_leads_api as base

        def row(lead_id, created):
            return {"id": lead_id, "name": f"Spin {lead_id}", "phone": f"98450{lead_id:05d}",
                    "created_at": created.replace(tzinfo=None, microsecond=0).isoformat(), "branch_id": 4}

        now = whatsapp_alerts.utcnow()
        rows = base.WORKFLOW_ROWS + [row(777, now + timedelta(seconds=5)),        # after go-live
                                     row(778, now - timedelta(minutes=5))]        # before go-live (the workflow was down)
        with mock.patch.object(base, "WORKFLOW_ROWS", rows):
            self.scan()
        branch_vendor = next(name for name, vid in self.vendor_ids.items() if self.ledger("777", name))
        self.assertEqual(self.ledger("777", branch_vendor).how, "branch")
        self.assertEqual(self.ledger("778", branch_vendor).state, AlertState.OLD_LEAD)
        self.assertEqual({self.ledger("101", v).state for v in self.vendor_ids if self.ledger("101", v)},
                         {AlertState.BASELINE})                                      # there at go-live
        msgs = [m for m in self.vendor_messages() if m.lead_key == "777"]
        self.assertTrue(msgs)
        self.assertEqual(msgs[0].parameters[1:5], ["Spin 777", "9845000777", "Bangalore", "Spin"])

    def test_status(self):
        out = self.api("get", "/status").json()
        templates = {t["alert_type"]: t for t in out["templates"]}
        self.assertEqual((templates["vendor_lead"]["template_id"], templates["vendor_bulk"]["template_id"],
                          out["active_vendor_contacts"], out["active_koc_contacts"], out["vendors_paused"],
                          out["vendor_new_lead_days"], out["vendor_assignment_alerts_enabled"]),
                         ("vendor_lead_tpl", "vendor_bulk_tpl", 3, 0, 0, 7, True))
        self.assertEqual(set(out["vendor_alerts_started"]), {"spin", "whatsapp", "wedding", "wedding_planner"})



class AssignmentAlertsOffTests(VendorAlertBase):
    """Both vendor templates off (here: no template rows, and VENDOR_ASSIGNMENT_ALERTS_ENABLED=false, the
    default, so the .env fallback is off): nothing queued, recorded or scanned for vendor assignments, no
    template needed; store visits still checked; turned on, a source starts then."""

    def setUp(self):
        super().setUp()
        self.off = mock.patch.object(settings, "VENDOR_ASSIGNMENT_ALERTS_ENABLED", False)
        self.off.start()
        self.add_number("phodeo", "9845012345", "Phodeo owner")
        self.add_number("rj", "9845022222", "RJ owner")

    def tearDown(self):
        self.off.stop()
        super().tearDown()

    def ledger_rows(self) -> list[VendorLeadAlert]:
        with Session(self.engine) as s:
            return list(s.exec(select(VendorLeadAlert)).all())

    def baseline_sources(self) -> set[str]:
        with Session(self.engine) as s:
            return {b.source for b in s.exec(select(VendorAlertBaseline))}

    def test_the_default_is_off(self):
        from app.core.config import Settings

        self.assertFalse(Settings.model_fields["VENDOR_ASSIGNMENT_ALERTS_ENABLED"].default)

    def test_nothing_is_scanned_queued_or_recorded(self):
        self.sheet_wedding("Existing")
        with mock.patch.object(vendor_alerts, "current_entries",
                               side_effect=AssertionError("assignments read while off")):
            result = self.scan()
            key = self.sheet_wedding("New")
            self.scan()
        self.assertEqual(set(result), {"store_visit"})                  # only the store visit check ran
        self.assertEqual(self.baseline_sources(), {"store_visit"})      # no vendor source started
        rj = self.vendor_ids["rj"]
        with self.logged_in("admin"):                                    # manual assignment
            self.assertEqual(self.client.post(f"{API}/leads/wedding/{key}/vendors/{rj}").status_code, 200)
            resp = self.client.post(f"{API}/crm-leads/wedding", json={"values": {      # single add
                "phone": "9845011199", "name": "Added", "city": "Bangalore"}})
            self.assertEqual(resp.status_code, 201, resp.text)
            rows = [{"row": 2, "values": {"phone": "9845011111", "name": "Up one", "city": "Bangalore",
                                          "assigned_to": "Automatic"}}]
            self.assertEqual(self.client.post(f"{API}/crm-leads/wedding/import", json={"rows": rows})
                             .json()["counts"]["imported"], 1)                          # upload
        self.assertEqual(self.vendor_messages(), [])
        self.assertEqual(self.ledger_rows(), [])

    def test_status_reports_it_off_and_templates_not_needed(self):
        with mock.patch.object(settings, "KWIKENGAGE_VENDOR_LEAD_TEMPLATE_ID", ""),                 mock.patch.object(settings, "KWIKENGAGE_VENDOR_BULK_TEMPLATE_ID", ""):
            out = self.api("get", "/status").json()
        self.assertEqual((out["vendor_assignment_alerts_enabled"], out["vendor_templates_required"]), (False, False))
        self.assertIsNone({t["alert_type"]: t for t in out["templates"]}["vendor_lead"]["template_id"])
        with mock.patch.object(settings, "VENDOR_ASSIGNMENT_ALERTS_ENABLED", True):
            out = self.api("get", "/status").json()
        self.assertEqual((out["vendor_assignment_alerts_enabled"], out["vendor_templates_required"]), (True, True))

    def test_turned_on_a_source_starts_then(self):
        self.sheet_wedding("While off")
        self.scan()
        with mock.patch.object(settings, "VENDOR_ASSIGNMENT_ALERTS_ENABLED", True):
            self.assertEqual(self.scan()["wedding"], {"baseline": 1})   # go-live now: no backlog
            self.assertEqual(self.vendor_messages(), [])
            key = self.sheet_wedding("After")
            self.scan()
            self.assertEqual({m.lead_key for m in self.vendor_messages("phodeo")}, {key})

    def test_turned_on_in_the_app(self):
        self.sheet_wedding("While off")
        self.scan()
        resp = self.api("patch", "/templates/vendor_lead", json={"template_id": "app_lead_tpl", "enabled": True})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.scan()["wedding"], {"baseline": 1})       # go-live now: no backlog
        key = self.sheet_wedding("After")
        self.scan()
        self.assertEqual({(m.lead_key, m.template_id) for m in self.vendor_messages("phodeo")}, {(key, "app_lead_tpl")})

    def test_test_sends_still_work(self):
        contact = self.api("get", "/contacts", params={"vendor_id": self.vendor_ids['phodeo']}).json()[0]
        with mock.patch.object(kwikengage.httpx, "post", return_value=httpx.Response(
                200, json={"status": "success", "message_id": "t-1"})):
            resp = self.api("post", f"/contacts/{contact['id']}/test", json={"template": "vendor_lead"})
        self.assertEqual(resp.status_code, 200, resp.text)


if __name__ == "__main__":
    unittest.main()
