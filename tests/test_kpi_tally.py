"""KPIs that tally: every stats / KPI response returns a count for every Update value (pending,
interested, will_call_back, did_not_pick_call, not_interested, purchased_elsewhere, purchased_with_us, converted,
not_converted) and those counts add up to the total, in every block that has them.

Every source gets one lead per Update value (and Pending), shared with two vendors whose copies
differ, so the overall view (copies merged) and each vendor's own view are both checked.
"""
import unittest
from datetime import datetime, timedelta, timezone

from sqlmodel import Session

import tests.test_crm_leads_api as base

from app.core import response_cache
from app.models.crm_spin_lead import CrmSpinLead
from app.models.dhruva import DhruvaLead
from app.models.koc_dhruva_lead import KocDhruvaLead
from app.models.vendor_to_koc import VendorToKocLead
from app.models.wedding_lead import WeddingLead
from app.models.wedding_plan import WeddingPlan
from app.models.whatsapp_lead import WhatsAppLead
from app.services import kpis

API = base.API
UPDATES = ["interested", "will_call_back", "did_not_pick_call", "not_interested", "purchased_elsewhere", "purchased_with_us",
           "converted", "not_converted", None]                # None = Pending
NOW = datetime.now(timezone.utc) - timedelta(hours=1)         # inside every default period


class StatusCountsTests(unittest.TestCase):
    def test_every_key_and_unknown_values_are_pending(self):
        counts = kpis.status_counts(["converted", None, "", "Legacy value", "will_call_back"])
        self.assertEqual(list(counts), list(kpis.STATUSES))
        self.assertEqual(counts["pending"], 3)                   # None, "" and the unknown value
        self.assertEqual(sum(counts.values()), 5)

    def test_compute_adds_up(self):
        class R:
            def __init__(self, s):
                self.update_status, self.quoted_amount, self.conversion_amount = s, None, None
        numbers = kpis.compute([R(s) for s in UPDATES + ["Legacy"]] + [None])
        self.assertEqual(numbers["total"], 11)
        self.assertEqual(sum(numbers[k] for k in kpis.STATUSES), 11)
        self.assertEqual(numbers["pending"], 3)


class KpiTallyTests(base.ApiTestBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        rj, phodeo = self.vendor_ids["rj"], self.vendor_ids["phodeo"]
        with Session(self.engine) as s:
            for n, status in enumerate(UPDATES):
                at = NOW - timedelta(minutes=n)
                s.add(CrmSpinLead(origin="added", name=f"Spin {n}", phone=f"98111000{n:02d}",
                                  phone_e164=f"+9198111000{n:02d}", created_at=at, updated_at=at))
                s.add(WhatsAppLead(sheet_key=f"wa{n}", row_hash="x", phone=f"9198222000{n:02d}", country="India",
                                   submitted_at=at, first_seen_at=at, updated_at=at))
                s.add(WeddingLead(sheet_key=f"wd{n}", row_hash="x", name=f"Wedding {n}", phone=f"9198333000{n:02d}",
                                  submitted_at=at, first_seen_at=at, updated_at=at))
                s.add(WeddingPlan(plan_id=f"KOC-{n}", row_hash="x", name=f"Plan {n}", phone=f"9198444000{n:02d}",
                                  updated_in_sheet_at=at, first_seen_at=at, updated_at=at))
                s.add(VendorToKocLead(vendor_id=rj if n % 2 else phodeo, name=f"Vendor lead {n}",
                                      phone=f"98555000{n:02d}", city="Bangalore", source="manual",
                                      update_status=status, created_by=self.admin.id, created_at=at, updated_at=at))
                s.add(DhruvaLead(name=f"Dhruva {n}", venue="Palace", source="manual", update_status=status,
                                 created_by=self.admin.id, created_at=at, updated_at=at))
                s.add(KocDhruvaLead(origin="imported", name=f"Koc {n}", phone=f"98666000{n:02d}",
                                    phone_e164=f"+9198666000{n:02d}", created_at=at, updated_at=at))
            # A value outside the 8 (old data): counted as pending, so the totals still add up
            s.add(VendorToKocLead(vendor_id=rj, name="Legacy", phone="9855500099", city="Bangalore", source="manual",
                                  update_status="Legacy value", created_by=self.admin.id, created_at=NOW,
                                  updated_at=NOW))
            s.commit()
            crm_ids = [lead.id for lead in s.exec(base.select(CrmSpinLead))]
            kd_ids = [lead.id for lead in s.exec(base.select(KocDhruvaLead))]
        keys = {"spin": [f"crm-{i}" for i in crm_ids], "whatsapp": [f"wa{n}" for n in range(len(UPDATES))],
                "wedding": [f"wd{n}" for n in range(len(UPDATES))],
                "wedding_planner": [f"KOC-{n}" for n in range(len(UPDATES))]}
        for source, source_keys in keys.items():
            for n, key in enumerate(source_keys):
                self.put(f"/leads/{source}/{key}/crm", {"vendor_ids": [rj, phodeo]})
                with self.logged_in("rj"):                     # the two copies differ
                    self.put(f"/leads/{source}/{key}/crm", {"update_status": UPDATES[n]})
                with self.logged_in("phodeo"):
                    self.put(f"/leads/{source}/{key}/crm", {"update_status": UPDATES[(n + 3) % len(UPDATES)]})
        for n, kd in enumerate(kd_ids):
            self.put(f"/koc-to-dhruva/leads/kd-{kd}/crm", {"update_status": UPDATES[n % len(UPDATES)]})
        response_cache.clear()
        vendor_stats_engine = base.mock.patch.object(base.vendors_ep, "engine", self.engine)  # its own session
        vendor_stats_engine.start()
        self.addCleanup(vendor_stats_engine.stop)

    def put(self, path, body):
        resp = self.client.put(f"{API}{path}", json=body)
        self.assertEqual(resp.status_code, 200, (path, body, resp.text))

    def get(self, path, **params):
        resp = self.client.get(f"{API}{path}", params=params)
        self.assertEqual(resp.status_code, 200, (path, resp.text))
        return resp.json()

    def check(self, label, data) -> int:
        """Every block with "total" and status counts: all 8 present, adding up to total; every
        by_status: adds up to its block's total (or received). Returns how many blocks were checked."""
        checked = 0

        def walk(node, path):
            nonlocal checked
            if isinstance(node, list):
                for i, item in enumerate(node):
                    walk(item, f"{path}[{i}]")
                return
            if not isinstance(node, dict):
                return
            if "total" in node and ("pending" in node or "interested" in node):
                missing = [k for k in kpis.STATUSES if k not in node]
                self.assertEqual(missing, [], (label, path))
                self.assertEqual(sum(node[k] for k in kpis.STATUSES), node["total"], (label, path, node))
                checked += 1
            if isinstance(node.get("by_status"), dict):
                total = node.get("total", node.get("received"))
                self.assertEqual(sorted(node["by_status"]), sorted(kpis.STATUSES), (label, path))
                self.assertEqual(sum(node["by_status"].values()), total, (label, path, node["by_status"]))
                checked += 1
            for key, value in node.items():
                walk(value, f"{path}.{key}")

        walk(data, "")
        self.assertGreater(checked, 0, label)
        return checked

    def test_every_stats_endpoint_adds_up(self):
        lists = ["/spin-leads/stats", "/whatsapp-leads/stats", "/wedding-leads/stats", "/wedding-plans/stats",
                 "/vendor-to-koc/leads/stats"]
        dashboards = [("/analytics/overview", {"period": "all"}), ("/analytics/vendor-to-koc", {"period": "all"})]
        admin_only = [("/dhruva/leads/stats", {}), ("/koc-to-dhruva/leads/stats", {}), ("/analytics/dhruva", {}),
                      ("/analytics/koc-to-dhruva", {"period": "all"}), ("/vendors/stats", {})]
        for who in ("admin", "rj", "phodeo"):
            with self.logged_in(who):
                for path in lists:
                    data = self.get(path)
                    self.check(f"{who} {path}", data)
                    if who == "rj" and path != "/vendor-to-koc/leads/stats":
                        # every Update value is there, not only zeros: RJ's copy of the 8 leads (spin: plus
                        # the workflow leads RJ gets by its area, Pending)
                        self.assertTrue(all(data["kpis"][k] >= 1 for k in kpis.STATUSES), (path, data["kpis"]))
                for path, params in dashboards:
                    self.check(f"{who} {path}", self.get(path, **params))
        for path, params in admin_only:
            self.check(f"admin {path}", self.get(path, **params))
        for path in ("/vendor-to-koc/leads/stats", "/dhruva/leads/stats"):          # one lead per Update value
            self.assertTrue(all(self.get(path)["kpis"][k] for k in kpis.STATUSES), path)

    def test_the_blocks_are_all_checked(self):
        vtk = self.get("/analytics/vendor-to-koc", period="all")
        # kpis, by_status, the Dhruva summary and one row per vendor
        self.assertGreaterEqual(self.check("vtk", vtk), 3 + len(vtk["per_vendor"]))
        self.assertEqual(vtk["kpis"]["pending"], 2)                  # Pending + the unknown value
        overview = self.get("/analytics/overview", period="all")
        self.assertGreaterEqual(self.check("overview", overview), 5)  # kpis, all + the sources
        vendors = self.get("/vendors/stats")
        self.assertEqual(self.check("vendors", vendors), len(vendors["vendors"]))
        with self.logged_in("rj"):
            own = self.get("/spin-leads/stats")
        self.assertEqual([own["kpis"][k] for k in kpis.STATUSES if k != "pending"], [1] * 8)   # RJ's copy
        self.assertEqual(sum(own["kpis"][k] for k in kpis.STATUSES), own["kpis"]["total"])


if __name__ == "__main__":
    unittest.main()
