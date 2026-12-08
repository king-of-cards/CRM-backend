"""The "Did not pick call" Update (did_not_pick_call) in every flow, and the list caches added with it
(app/services/sync_scheduler.warm_tick, the vendor login lookup, the cached workflow matches).
In-memory SQLite and the fake workflow database only. Run:

    python -m unittest tests.test_did_not_pick_call -v
"""
import unittest
from datetime import timedelta
from unittest import mock

from pydantic import ValidationError
from sqlmodel import Session, select

from tests.test_crm_leads_api import API, NOW, SAMPLE, ApiTestBase
from tests.test_vendor_to_koc import BASE as VTK, VendorToKocTestCase

from app.api.v1.endpoints import koc_to_dhruva as k2d_ep
from app.api.v1.endpoints import lead_crm as lead_crm_ep
from app.api.v1.endpoints import spin_leads as spin_ep
from app.core import response_cache
from app.models.lead_meta import LeadMeta
from app.models.vendor_to_koc import CLOSED_STATUSES, STATUS_LABELS, VendorToKocLead
from app.models.vendor_user import VendorUser
from app.services import access, dhruva_import, kpis, lead_crm, lead_filters, periods, sync_scheduler
from app.services import lead_vendor_migration as migration
from app.services.crm_leads.fields import Invalid, parse_update

CODE, LABEL = "did_not_pick_call", "Did not pick call"


class ValuesTests(unittest.TestCase):
    def test_everywhere_the_values_are_listed(self):
        self.assertEqual(STATUS_LABELS[CODE], LABEL)
        self.assertNotIn(CODE, CLOSED_STATUSES)                       # follow-ups stay open
        self.assertIn(CODE, kpis.STATUSES)
        self.assertIn(CODE, kpis.KEYS)
        self.assertEqual(len(kpis.STATUSES), 9)                       # pending + 8 Update values
        self.assertIn(CODE, lead_filters.UPDATE_VALUES)
        self.assertIn(CODE, lead_crm.STATUS_RANK)
        self.assertEqual(lead_crm.best_status([CODE, "not_converted"]), CODE)
        self.assertEqual(lead_crm.best_status([CODE, "will_call_back"]), "will_call_back")
        self.assertEqual(lead_crm_ep.LeadCrmUpdate(update_status=CODE).update_status, CODE)
        self.assertEqual(k2d_ep.KocCrmUpdate(update_status=CODE).update_status, CODE)
        with self.assertRaises(ValidationError):
            k2d_ep.KocCrmUpdate(update_status="did_not_pick")

    def test_upload_spellings(self):
        for text in ("did_not_pick_call", "Did not pick call", "Didnt pickup call", "Didn't pickup call",
                     "Did not pick", "Not reachable", "Non reachable", "non-reachable", "Switched off",
                     "SWITCHED OFF", " Didn't pick "):
            self.assertEqual(parse_update(text), CODE, text)
        self.assertEqual(parse_update("Will call back"), "will_call_back")
        self.assertIsNone(parse_update("Pending"))
        with self.assertRaises(Invalid):
            parse_update("Maybe later")

    def test_dhruva_upload(self):
        lead = dhruva_import.clean_lead({"name": "Asha", "phones": "9845012345", "update_status": "Switched off"})
        self.assertTrue(lead.ok, lead.errors)
        self.assertEqual(lead.update_status, CODE)

    def test_vendor_sheet_migration_going_forward(self):
        for text in ("Didn't pickup call", "Non reachable", "Not reachable", "Switched off"):
            self.assertEqual(migration.map_update(text), (CODE, True), text)
        self.assertEqual(migration.map_update("Will get back"), ("will_call_back", True))


class SourcesTests(ApiTestBase, unittest.TestCase):
    """KOC -> Vendors sources: set, filter, KPIs, export label, follow-up reminders."""

    def lead(self, phone: str, status: str | None, follow_up=None) -> str:
        key = self.add_ok("wedding", {**SAMPLE["wedding"], "phone": phone})["lead_key"]
        body = {"vendor_id": self.vendor_ids["phodeo"]}
        if status:
            body["update_status"] = status
        if follow_up:
            body["follow_up_date"] = follow_up.isoformat()
        resp = self.put_crm("admin", "wedding", key, body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return key

    def test_set_filter_count_and_export(self):
        a = self.lead("09845070001", CODE)
        self.lead("09845070002", "will_call_back")
        self.lead("09845070003", None)
        with self.logged_in("phodeo"):
            self.assertEqual([i["crm"]["lead_key"] for i in self.list_items("wedding", update_status=CODE)], [a])
            stats = self.client.get(f"{API}/wedding-leads/stats").json()
        numbers = stats["kpis"]
        self.assertEqual((numbers[CODE], numbers["will_call_back"], numbers["pending"]), (1, 1, 1))
        self.assertEqual(sum(numbers[k] for k in kpis.STATUSES), numbers["total"])
        with self.logged_in("admin"):
            rows = self.export_rows("wedding", update_status=CODE)
        self.assertEqual(len(rows), 2)                                  # heading + the lead
        self.assertIn(LABEL, rows[1])

    def test_follow_ups_stay_open(self):
        today = periods.today_ist()
        open_key = self.lead("09845070011", CODE, today)
        closed_key = self.lead("09845070012", "not_interested", today)
        with self.logged_in("admin"):
            resp = self.client.get(f"{API}/reminders/follow-ups", params={"days": 7, "sources": "wedding"})
        self.assertEqual(resp.status_code, 200, resp.text)
        keys = [i["lead_key"] for i in resp.json()["items"]]
        self.assertIn(open_key, keys)
        self.assertNotIn(closed_key, keys)

    def test_spin_workflow_lead(self):
        self.assertEqual(self.put_crm("admin", "spin", "101", {"update_status": CODE}).status_code, 200)
        self.assertEqual([i["crm"]["lead_key"] for i in self.list_items("spin", update_status=CODE)], ["101"])
        stats = self.client.get(f"{API}/spin-leads/stats", params={"update_status": CODE}).json()
        self.assertEqual((stats["total"], stats["kpis"][CODE]), (1, 1))


class VendorToKocTests(VendorToKocTestCase):
    def test_set_filter_and_count(self):
        with Session(self.engine) as s:
            lead = VendorToKocLead(vendor_id=self.phodeo_id, phone="9000000021", city="Pune", source="manual",
                                   created_by=self.ids["admin"], created_at=NOW, updated_at=NOW)
            s.add(lead)
            s.commit()
            lead_id = lead.id
        resp = self.client.patch(f"{VTK}/leads/{lead_id}", json={"update_status": CODE}, headers=self.admin)
        self.assertEqual(resp.status_code, 200, resp.text)
        listed = self.client.get(f"{VTK}/leads", params={"update_status": CODE}, headers=self.phodeo).json()
        self.assertEqual([i["id"] for i in listed["items"]], [lead_id])
        stats = self.client.get(f"{VTK}/leads/stats", headers=self.phodeo).json()
        self.assertEqual(stats["kpis"][CODE], 1)
        self.assertEqual(self.client.get(f"{VTK}/leads", params={"update_status": "did_not_pick"},
                                         headers=self.admin).status_code, 422)


class CacheTests(ApiTestBase, unittest.TestCase):
    """The caches behind the faster filtered lists give the same answers as before."""

    def test_a_vendors_copies_follow_every_change(self):
        self.assertEqual(self.put_crm("admin", "spin", "101", {"update_status": "interested"}).status_code, 200)
        with self.logged_in("rj"):
            self.assertEqual(len(self.list_items("spin", update_status="interested")), 1)   # RJ's copy
        self.assertEqual(self.put_crm("rj", "spin", "101", {"update_status": CODE}).status_code, 200)
        with self.logged_in("rj"):
            self.assertEqual(self.list_items("spin", update_status="interested"), [])
            self.assertEqual([i["crm"]["lead_key"] for i in self.list_items("spin", update_status=CODE)], ["101"])
            stats = self.client.get(f"{API}/spin-leads/stats", params={"update_status": CODE}).json()
            self.assertEqual(stats["total"], 1)
        self.assertEqual(self.put_crm("rj", "spin", "101", {"update_status": None}).status_code, 200)
        with self.logged_in("rj"):
            self.assertEqual(self.list_items("spin", update_status=CODE), [])
            self.assertEqual(self.client.get(f"{API}/spin-leads/stats",
                                             params={"update_status": CODE}).json()["total"], 0)

    def test_stats_and_the_first_page_share_one_workflow_query(self):
        calls = []
        real = spin_ep.list_spin_leads

        def counted(*args, **kwargs):
            calls.append(kwargs)
            return real(*args, **kwargs)

        with mock.patch.object(spin_ep, "list_spin_leads", counted), self.logged_in("rj"):
            page = self.client.get(f"{API}/spin-leads", params={"update_status": "pending"}).json()
            stats = self.client.get(f"{API}/spin-leads/stats", params={"update_status": "pending"}).json()
            again = self.client.get(f"{API}/spin-leads", params={"update_status": "pending"}).json()
        self.assertEqual(page["total"], stats["total"])
        self.assertEqual(again["total"], page["total"])
        matching = [c for c in calls if c.get("sort_values") or c.get("keys_only")]
        self.assertEqual(len(matching), 1)                       # the match list, read once and reused
        pages = [c for c in calls if not (c.get("sort_values") or c.get("keys_only") or c.get("ranked"))]
        self.assertTrue(pages and all(c.get("count") is False for c in pages))   # no second count(*)

    def test_vendor_login_lookup(self):
        with self.logged_in("phodeo"):
            self.assertEqual(self.client.get(f"{API}/spin-leads").status_code, 200)
            with Session(self.engine) as s:            # removed behind the app's back: kept up to 30 s
                s.delete(s.get(VendorUser, self.users["phodeo"].id))
                s.commit()
            self.assertEqual(self.client.get(f"{API}/spin-leads").status_code, 200)
            access.forget_links()                     # what the app's own link changes call
            self.assertEqual(self.client.get(f"{API}/spin-leads").status_code, 403)
        with Session(self.engine) as s:
            s.add(VendorUser(user_id=self.users["phodeo"].id, vendor_id=self.vendor_ids["phodeo"]))
            s.commit()
        key = ("login", self.users["phodeo"].id)
        built, value = response_cache._entries[key]
        response_cache._entries[key] = (built - access.LINK_SECONDS - 1, value)      # LINK_SECONDS later
        with self.logged_in("phodeo"):
            self.assertEqual(self.client.get(f"{API}/spin-leads").status_code, 200)

    def test_warm_up_only_after_a_change(self):
        sync_scheduler._Warm.version = None
        with mock.patch.object(sync_scheduler, "engine", self.engine), \
                mock.patch.object(sync_scheduler, "_warm_caches") as warm:
            self.assertEqual(sync_scheduler.warm_tick(), "warmed")
            self.assertEqual(sync_scheduler.warm_tick(), "unchanged")
            with Session(self.engine) as s:
                s.add(LeadMeta(source="spin", lead_key="101", update_status=CODE, updated_at=NOW))
                s.commit()
            self.assertEqual(sync_scheduler.warm_tick(), "warmed")
            self.assertEqual(sync_scheduler.warm_tick(), "unchanged")
        self.assertEqual(warm.call_count, 2)
        sync_scheduler._Warm.version = None

    def test_warm_up_builds_what_a_request_would(self):
        with Session(self.engine) as db:
            sync_scheduler._warm_caches(db)            # runs on the test data without errors
        with self.logged_in("phodeo"):
            self.assertEqual(self.client.get(f"{API}/spin-leads").status_code, 200)

    def test_the_loop_waits_at_least_30_seconds(self):
        self.assertEqual(sync_scheduler.MIN_WARM_SECONDS, 30)


if __name__ == "__main__":
    unittest.main()
