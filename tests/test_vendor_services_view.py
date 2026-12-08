"""Vendor-specific Other wedding services (app/services/vendor_services.py): a vendor login doesn't see the
services that belong to ANOTHER vendor (its service condition keywords or partner rule keywords), never
loses "Not Interested", and sees the original value when nothing would be left. Admins and view-only
logins see everything. List, panel (the list item), export, filter options, the Other services filter
and the search.

Whose services (service conditions: the defaults; partner: the gifts setting): Phodeo / OHP Photography,
Videography; RJ also Not Interested; Kraftyz Wedding Gifts & Return Gifts; Lucksh none. Wedding Decor
and Makeup Artists belong to nobody.

701 Jayanagar  PV, Decor, Gifts          -> Phodeo (branch) + Kraftyz (partner)
702 Chamrajpet Not Interested, Makeup     -> RJ
703 Mysore     Makeup, Photography       -> OHP and Lucksh (by hand)
704 Jayanagar  Photography, Decor        -> Phodeo
705 Mysore     PV                        -> OHP and Kraftyz (by hand)
706 Jayanagar  Not Interested, Gifts     -> Phodeo (by hand) + Kraftyz (partner)
"""
import csv
import io
import unittest
from unittest import mock

from sqlmodel import Session

import tests.test_crm_leads_api as base
from tests.test_spin_history_upload import GIFT
from tests.test_spin_service_rule import PV, ServiceRuleBase, row

from app.api.v1.endpoints import spin_leads as spin_ep
from app.core import response_cache
from app.models.assignment_rule import CrmPartnerRule, VendorServiceCondition
from app.models.user import User
from app.models.vendor import Vendor
from app.models.vendor_user import VendorUser
from app.services import assignment_rules as rules_service
from app.services import vendor_services

SERVICES = "additional_details.otherWeddingServices"
ROWS = [
    row(701, f"{PV}, Wedding Decor, {GIFT}", branch_id=4),
    row(702, "Not Interested, Makeup Artists", branch_id=1),
    row(703, "Makeup Artists, Photography", branch_id=10),
    row(704, "Photography, Wedding Decor", branch_id=4),
    row(705, PV, branch_id=10),
    row(706, f"Not Interested, {GIFT}", branch_id=4),
]
FULL = {str(r["id"]): r[SERVICES] for r in ROWS}


def fake_filter_options(ids=None, flow=spin_ep.SPIN):
    """spin_filter_options over the fake workflow rows: only the services counts matter here."""
    services: dict[str, int] = {}
    for r in base.WORKFLOW_ROWS:
        if ids is None or str(r["id"]) in ids:
            for s in spin_ep.split_services(r.get(SERVICES)):
                services[s] = services.get(s, 0) + 1
    return {"budgets": [], "pincodes": [], "has_branch": True, "has_pincode": False, "has_budget": False,
            "workflow_branches": {}, "workflow_total": len(base.WORKFLOW_ROWS), "workflow_other_services": services}


class ViewBase(ServiceRuleBase):
    def setUp(self):
        super().setUp()
        self.view = [mock.patch.object(base, "WORKFLOW_ROWS", ROWS),
                     mock.patch.object(spin_ep, "spin_filter_options", fake_filter_options)]
        for p in self.view:
            p.start()
        with Session(self.engine, expire_on_commit=False) as s:
            lucksh = Vendor(name="Lucksh by Madhu", priority=50, created_at=base.NOW, updated_at=base.NOW)
            s.add(lucksh)
            for who, role in (("lucksh", "vendor"), ("viewer", "viewer")):
                self.users[who] = User(name=who, email=f"{who}@example.com", hashed_password="x", role=role)
                s.add(self.users[who])
            s.commit()
            s.add(VendorUser(user_id=self.users["lucksh"].id, vendor_id=lucksh.id))
            s.commit()
            self.vendor_ids["lucksh"] = lucksh.id
        response_cache.clear()
        v = self.vendor_ids
        self.put("703", {"vendor_ids": [v["ohp"], v["lucksh"]]})
        self.put("705", {"vendor_ids": [v["ohp"], v["kraftyz"]]})
        self.put("706", {"vendor_ids": [v["phodeo"]]})

    def tearDown(self):
        for p in self.view:
            p.stop()
        super().tearDown()

    def services(self, who="admin", **params) -> dict[str, str | None]:
        return {k: i.get(SERVICES) for k, i in self.spin_items(who, **params).items()}

    def options(self, who) -> dict[str, int]:
        return {o["value"]: o["count"] for o in self.get("/spin-leads/filter-options", who)["other_services"]}

    def export_services(self, who) -> dict[str, str]:
        with self.logged_in(who):
            resp = self.client.get(f"{base.API}/crm-leads/spin/export", params={"format": "csv"})
        self.assertEqual(resp.status_code, 200, resp.text)
        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
        col, name = rows[0].index("Other wedding services"), rows[0].index("Lead")
        return {r[name].removeprefix("Lead "): r[col] for r in rows[1:]}


class ListAndExportTests(ViewBase):
    def test_admins_and_view_only_see_everything(self):
        self.assertEqual(self.services("admin"), FULL)
        self.assertEqual(self.services("viewer"), FULL)

    def test_each_vendor_loses_only_the_other_vendors_services(self):
        self.assertEqual(self.services("phodeo"), {
            "701": f"{PV}, Wedding Decor",                   # Kraftyz's gifts hidden; decor is nobody's
            "704": "Photography, Wedding Decor",             # nothing hidden
            "706": "Not Interested",                         # never hidden; gifts hidden
        })
        self.assertEqual(self.services("kraftyz"), {
            "701": f"Wedding Decor, {GIFT}",                 # Phodeo's photography hidden
            "705": PV,                                       # nothing left: the original value
            "706": f"Not Interested, {GIFT}",                # Not Interested also belongs to RJ: still shown
        })
        self.assertEqual(self.services("rj"), {"702": "Not Interested, Makeup Artists"})
        self.assertEqual(self.services("ohp"), {"703": "Makeup Artists, Photography", "705": PV})
        # No services of its own: everything another vendor names is hidden
        self.assertEqual(self.services("lucksh"), {"703": "Makeup Artists"})

    def test_the_export_is_the_same(self):
        self.assertEqual(self.export_services("phodeo"), {"701": f"{PV}, Wedding Decor",
                                                          "704": "Photography, Wedding Decor",
                                                          "706": "Not Interested"})
        self.assertEqual(self.export_services("kraftyz")["705"], PV)
        self.assertEqual(self.export_services("admin")["701"], FULL["701"])

    def test_the_rules_tables_decide(self):
        with Session(self.engine) as s:
            s.add(VendorServiceCondition(vendor_id=self.vendor_ids["phodeo"], keywords=["photography"],
                                         is_active=True, created_at=base.NOW, updated_at=base.NOW))
            s.add(CrmPartnerRule(keyword="Makeup Artists", vendor_id=self.vendor_ids["kraftyz"],
                                 active_from=base.NOW, created_at=base.NOW, updated_at=base.NOW))
            s.commit()
        rules_service._changed()
        response_cache.clear()
        # crm_partner_rules has rows now: Kraftyz has Makeup Artists (the gifts setting no longer applies);
        # crm_vendor_service_conditions too: only Phodeo has a condition
        self.assertEqual(vendor_services.terms_for(Session(self.engine), self.vendor_ids["kraftyz"]).partners,
                         ("makeup artists",))
        self.assertEqual(self.services("rj"), {"702": "Not Interested"})                  # Kraftyz's makeup
        self.assertEqual(self.services("phodeo")["701"], FULL["701"])                     # gifts: nobody's now


class FilterAndSearchTests(ViewBase):
    def test_filter_options_count_what_their_leads_show(self):
        self.assertEqual(self.options("phodeo"), {PV: 1, "Wedding Decor": 2, "Photography": 1, "Not Interested": 1})
        self.assertEqual(self.options("kraftyz"), {GIFT: 2, "Wedding Decor": 1, PV: 1, "Not Interested": 1})
        self.assertEqual(self.options("rj"), {"Not Interested": 1, "Makeup Artists": 1})
        self.assertEqual(self.options("lucksh"), {"Makeup Artists": 1})
        admin = self.options("admin")
        self.assertEqual((admin[GIFT], admin["Wedding Decor"], admin["Makeup Artists"]), (2, 2, 2))

    def test_the_other_services_filter_matches_what_they_see(self):
        self.assertEqual(set(self.services("admin", other_services="gifts")), {"701", "706"})
        self.assertEqual(self.services("phodeo", other_services="gifts"), {})
        self.assertEqual(set(self.services("phodeo", other_services="decor")), {"701", "704"})
        self.assertEqual(set(self.services("phodeo", other_services="not interested")), {"706"})
        self.assertEqual(set(self.services("kraftyz", other_services="photo")), {"705"})     # 701: hidden there
        self.assertEqual(set(self.services("lucksh", other_services="makeup")), {"703"})
        self.assertEqual(self.services("lucksh", other_services="photo"), {})
        stats = self.get("/spin-leads/stats", "phodeo", other_services="gifts")
        self.assertEqual(stats["total"], 0)

    def test_the_search_reads_what_they_see(self):
        self.assertEqual(set(self.services("admin", search="gifts")), {"701", "706"})
        self.assertEqual(self.services("phodeo", search="gifts"), {})
        self.assertEqual(set(self.services("phodeo", search="decor")), {"701", "704"})
        self.assertEqual(set(self.services("phodeo", search="Lead 70")), {"701", "704", "706"})   # other fields
        self.assertEqual(set(self.services("kraftyz", search="videography")), {"705"})
        self.assertEqual(self.services("lucksh", search="photography"), {})

    def test_uploaded_spin_leads_too(self):
        result = self.import_spin({**base.SAMPLE["spin"], "otherWeddingServices": f"Photography, Mehendi Artists, {GIFT}",
                                   "assigned_to": "Phodeo"})
        key = result["lead_key"]
        response_cache.clear()
        self.assertEqual(self.services("phodeo")[key], "Photography, Mehendi Artists")
        self.assertEqual(self.services("admin")[key], f"Photography, Mehendi Artists, {GIFT}")
        self.assertNotIn(key, self.services("phodeo", search="gifts"))
        self.assertNotIn(key, self.services("phodeo", other_services="gifts"))
        self.assertIn(key, self.services("phodeo", other_services="mehendi"))
        self.assertIn(key, self.services("admin", search="gifts"))
        self.assertEqual(self.options("phodeo")["Mehendi Artists"], 1)


class HelperTests(unittest.TestCase):
    def test_visible(self):
        phodeo = vendor_services.Terms(("photography", "videography"), ())
        rj = vendor_services.Terms(("photography", "videography", "not interested"), ())
        kraftyz = vendor_services.Terms(None, ("wedding gifts & return gifts",))
        as_phodeo = vendor_services.View(phodeo, (rj, kraftyz))
        as_kraftyz = vendor_services.View(kraftyz, (phodeo, rj))
        self.assertEqual(vendor_services.visible(as_phodeo, f"{PV}, Decor, {GIFT}, Not Interested"),
                         f"{PV}, Decor, Not Interested")
        self.assertEqual(vendor_services.visible(as_kraftyz, f"{PV}, Decor, {GIFT}"), f"Decor, {GIFT}")
        self.assertEqual(vendor_services.visible(as_kraftyz, PV), PV)                       # nothing left
        self.assertEqual(vendor_services.visible(as_kraftyz, "Photography,Videography"), "Photography,Videography")
        self.assertEqual(vendor_services.visible(as_phodeo, "Decor,  Makeup"), "Decor,  Makeup")   # untouched
        self.assertIsNone(vendor_services.visible(as_phodeo, None))
        self.assertEqual(vendor_services.visible(None, GIFT), GIFT)                         # no restriction
        self.assertTrue(vendor_services.shows(as_kraftyz, "NOT INTERESTED"))               # never hidden
        self.assertTrue(vendor_services.shows(as_kraftyz, "Photographyx"))                 # whole words: nobody's
        self.assertTrue(vendor_services.matches(as_kraftyz, f"{PV}, Decor", "decor"))
        self.assertFalse(vendor_services.matches(as_kraftyz, f"{PV}, Decor", "video"))


if __name__ == "__main__":
    unittest.main()
