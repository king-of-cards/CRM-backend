"""Spin service rule: Phodeo / OHP get spin leads automatically only for Photography / Videography, RJ
also for "Not Interested" (settings.SPIN_VENDOR_SERVICES); manual assignments are unaffected. Plus
"pending" in the shared KPIs.

Branches (tests/test_crm_leads_api.ApiTestBase, no fixed vendor, so the area rules pick it):
1 Chamrajpet -> RJ, 4 Jayanagar (Bangalore) -> Phodeo, 10 Mysore -> OHP (fallback).
"""
import unittest
from unittest import mock

from sqlmodel import Session

import tests.test_crm_leads_api as base
from tests.test_spin_history_upload import GIFT, SpinTestBase

from app.api.v1.endpoints import vendors as vendors_ep
from app.core import response_cache
from app.core.config import Settings, settings
from app.models.crm_spin_lead import CrmSpinLead
from app.services import crm_spin_leads, lead_crm

DEFAULT_SERVICES = Settings.model_fields["SPIN_VENDOR_SERVICES"].default
PV = "Photography & Videography"


def row(lead_id, services, branch_id=None, pincode=None):
    return {"id": lead_id, "name": f"Lead {lead_id}", "phone": f"98450{lead_id:05d}", "created_at": "2026-11-25T06:00:00",
            "branch_id": branch_id, "additional_details.pincode": pincode,
            "additional_details.occasionDate": "2026-12-20", "additional_details.estimatedBudgetPerCard": "10-20",
            "additional_details.otherWeddingServices": services}


ROWS = [
    row(501, PV, branch_id=4),                                   # Phodeo: photography
    row(502, "Not Interested", branch_id=4),                     # Phodeo: no
    row(503, GIFT, branch_id=4),                                 # Phodeo: no; Kraftyz (partner) still
    row(504, "Wedding Decor, Makeup Artists", branch_id=10),     # OHP: no
    row(505, f"Makeup Artists, {PV}", branch_id=10),             # OHP: yes (one of the services)
    row(506, "Not Interested", branch_id=1),                     # RJ: yes
    row(507, "Wedding Decor", branch_id=1),                      # RJ: no
    row(508, "Not Interested", pincode="560011"),                # area rules -> Phodeo: no, and no fall-through
]


class ServiceRuleBase(SpinTestBase):
    def setUp(self):
        super().setUp()
        self.rule = [mock.patch.object(base, "WORKFLOW_ROWS", ROWS),
                     mock.patch.object(settings, "SPIN_VENDOR_SERVICES", DEFAULT_SERVICES)]
        for p in self.rule:
            p.start()
        response_cache.clear()

    def tearDown(self):
        for p in self.rule:
            p.stop()
        super().tearDown()

    def assigned(self, who="admin") -> dict[str, list[tuple[str, str]]]:
        return {k: self.vendors_of(i) for k, i in self.spin_items(who).items()}

    def put(self, key, body):
        with self.logged_in("admin"):
            resp = self.client.put(f"{base.API}/leads/spin/{key}/crm", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        response_cache.clear()
        return resp.json()


class ServicesAllowTests(unittest.TestCase):
    def test_matching(self):
        with mock.patch.object(settings, "SPIN_VENDOR_SERVICES", DEFAULT_SERVICES):
            for vendor in ("Phodeo", "OHP", "RJ", "phodeo", " ohp "):
                self.assertTrue(lead_crm.services_allow(vendor, PV))
                self.assertTrue(lead_crm.services_allow(vendor, f"{GIFT}, Photography"))
                self.assertTrue(lead_crm.services_allow(vendor, "videography"))
                for other in (GIFT, "Wedding Decor", "Makeup Artists", "Bridal Makeup & Beauty", "", None, "Na"):
                    self.assertFalse(lead_crm.services_allow(vendor, other), (vendor, other))
            self.assertTrue(lead_crm.services_allow("RJ", "Not Interested"))
            self.assertTrue(lead_crm.services_allow("RJ", "not interested"))
            self.assertFalse(lead_crm.services_allow("Phodeo", "Not Interested"))
            self.assertFalse(lead_crm.services_allow("OHP", "Not Interested"))
            self.assertFalse(lead_crm.services_allow("RJ", "Interested"))          # whole words only
            self.assertTrue(lead_crm.services_allow("Kraftyz", GIFT))              # no condition
            self.assertTrue(lead_crm.services_allow("Kraftyz", None))
        with mock.patch.object(settings, "SPIN_VENDOR_SERVICES", {"Phodeo": []}):
            self.assertFalse(lead_crm.services_allow("Phodeo", PV))                # empty list: never
            self.assertTrue(lead_crm.services_allow("OHP", "Wedding Decor"))       # not named: no condition


class AutomaticAssignmentTests(ServiceRuleBase):
    def test_only_the_vendors_services_are_assigned_automatically(self):
        self.assertEqual(self.assigned(), {
            "501": [("Phodeo", "branch")],
            "502": [],
            "503": [("Kraftyz", "partner")],                     # the gifts partner rule is untouched
            "504": [],
            "505": [("OHP", "branch")],
            "506": [("RJ", "branch")],
            "507": [],
            "508": [],                                           # no fall-through to another rule
        })

    def test_visibility_stats_and_single_lead_agree(self):
        self.assertEqual(set(self.spin_items("phodeo")), {"501"})
        self.assertEqual(set(self.spin_items("ohp")), {"505"})
        self.assertEqual(set(self.spin_items("rj")), {"506"})
        self.assertEqual(self.get("/leads/spin/502/crm")["vendors"], [])
        self.get("/leads/spin/502/crm", "phodeo", status=404)
        with mock.patch.object(vendors_ep, "engine", self.engine):          # vendor statistics: own session
            stats = {s["vendor"]["name"]: s for s in self.get("/vendors/stats")["vendors"]}
        self.assertEqual({n: (s["by_source"].get("spin", 0), s["pending"]) for n, s in stats.items()},
                         {"RJ": (1, 1), "Phodeo": (1, 1), "OHP": (1, 1), "Kraftyz": (1, 1)})

    def test_manual_assignments_are_unchanged(self):
        crm = self.put("502", {"vendor_ids": [self.vendor_ids["phodeo"]]})       # Not Interested, by hand
        self.assertEqual([(e["vendor"]["name"], e["vendor_source"]) for e in crm["vendors"]], [("Phodeo", "manual")])
        self.assertEqual(set(self.spin_items("phodeo")), {"501", "502"})
        self.put("502", {"vendor_ids": []})                                      # back to automatic: none
        self.assertEqual(self.assigned()["502"], [])

    def test_the_setting_decides(self):
        with mock.patch.object(settings, "SPIN_VENDOR_SERVICES", {"OHP": ["wedding decor"]}):
            response_cache.clear()
            got = self.assigned()
        self.assertEqual(got["504"], [("OHP", "branch")])
        self.assertEqual(got["505"], [])
        self.assertEqual(got["502"], [("Phodeo", "branch")])                     # Phodeo not named: no condition
        with mock.patch.object(settings, "SPIN_VENDOR_SERVICES", {}):            # rule off: as before
            response_cache.clear()
            self.assertEqual(self.assigned()["508"], [("Phodeo", "suggested")])

    def test_crm_added_spin_leads_follow_the_rule(self):
        def lead(services):
            return CrmSpinLead(id=1, lead_key="crm-1", additional_details={"otherWeddingServices": services})

        self.assertEqual(crm_spin_leads.services_of(lead(PV)), PV)
        self.assertIsNone(crm_spin_leads.services_of(CrmSpinLead(id=2, lead_key="crm-2", additional_details={})))
        with Session(self.engine) as s:
            # (key, location, pincode, sheet vendor, branch vendor, gift, received, services)
            rows = [("crm-1", "Bangalore", "560011", None, None, False, None, "Not Interested"),
                    ("crm-2", "Bangalore", "560011", None, None, False, None, PV),
                    ("crm-3", "Chamrajpet", "560018", None, None, False, None, "Not Interested")]
            sets = lead_crm.vendor_sets(s, "spin", rows)
            self.assertEqual({k: [(v.name, how) for v, how in vs] for k, vs in sets.items()},
                             {"crm-1": [], "crm-2": [("Phodeo", "suggested")], "crm-3": [("RJ", "suggested")]})
            # Other sources: no service rule
            self.assertEqual([v.name for v, _ in lead_crm.vendor_sets(s, "wedding", rows[:1])["crm-1"]], ["Phodeo"])


class PendingKpiTests(ServiceRuleBase):
    def test_pending_in_spin_stats(self):
        kpis = self.get("/spin-leads/stats")["kpis"]
        self.assertEqual((kpis["total"], kpis["pending"]), (8, 8))
        self.put("501", {"update_status": "will_call_back"})
        self.put("506", {"update_status": "interested"})
        kpis = self.get("/spin-leads/stats")["kpis"]
        self.assertEqual((kpis["total"], kpis["pending"], kpis["interested"]), (8, 6, 1))
        self.assertEqual(self.get("/spin-leads/stats", "phodeo")["kpis"]["pending"], 0)   # its own copy
        self.assertIn("pending", self.get("/analytics/overview")["kpis"])


if __name__ == "__main__":
    unittest.main()
