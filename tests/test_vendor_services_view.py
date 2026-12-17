"""Vendor-specific Other wedding services (app/services/vendor_services.py): a vendor login sees only the
services its own rules match (its service condition keywords or partner rule keywords, matched as the
assignment matches them), always sees "Not Interested", and sees the whole value when none of the services
match. Admins, Dhruva and view-only logins see everything. List, panel (the list item), export, filter
options, the Other services filter and the search.

Whose services (service conditions: the defaults; partner: the gifts setting): Phodeo / OHP Photography,
Videography; RJ also Not Interested; Kraftyz Wedding Gifts & Return Gifts; Lucksh none. Wedding Decor
and Makeup Artists belong to nobody.

701 Jayanagar  PV, Decor, Gifts           -> Phodeo (branch) + Kraftyz (partner)
702 Chamrajpet Not Interested, Makeup      -> RJ
703 Mysore     Makeup, Photography        -> OHP and Lucksh (by hand)
704 Jayanagar  Photography, Decor         -> Phodeo
705 Mysore     PV                         -> OHP and Kraftyz (by hand)
706 Jayanagar  Not Interested, Gifts      -> Phodeo (by hand) + Kraftyz (partner)
707 Jayanagar  PV, Gifts, Makeup          -> Phodeo (branch) + Kraftyz (partner)
708 Jayanagar  Not Interested, PV, Decor  -> Phodeo (branch)
"""
import csv
import io
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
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
    row(707, f"{PV}, {GIFT}, Makeup Artists", branch_id=4),
    row(708, f"Not Interested, {PV}, Wedding Decor", branch_id=4),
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
            for who, role in (("lucksh", "vendor"), ("viewer", "viewer"), ("dhruva", "dhruva")):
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

    def lucksh_takes_gifts(self):
        """The live setup: a partner rule gives the gifts to Lucksh (crm_partner_rules has rows now, so the
        gifts setting no longer gives them to Kraftyz)."""
        with Session(self.engine) as s:
            s.add(CrmPartnerRule(keyword=GIFT, vendor_id=self.vendor_ids["lucksh"],
                                 active_from=datetime(2026, 1, 1, tzinfo=timezone.utc), created_at=base.NOW, updated_at=base.NOW))
            s.commit()
        rules_service._changed()
        response_cache.clear()


class ListAndExportTests(ViewBase):
    def test_admins_and_view_only_see_everything_dhruva_unchanged(self):
        self.assertEqual(self.services("admin"), FULL)
        self.assertEqual(self.services("viewer"), FULL)
        self.assertEqual(self.export_services("viewer")["707"], FULL["707"])
        with self.logged_in("dhruva"):           # Dhruva logins never read spin leads, as before
            for path in ("/spin-leads", "/spin-leads/filter-options", "/crm-leads/spin/export"):
                self.assertEqual(self.client.get(f"{base.API}{path}").status_code, 403, path)

    def test_each_vendor_sees_only_its_own_services(self):
        self.assertEqual(self.services("phodeo"), {
            "701": PV,                                       # decor and gifts dropped
            "704": "Photography",
            "706": f"Not Interested, {GIFT}",                # none of its own: the whole value
            "707": PV,
            "708": f"Not Interested, {PV}",                  # Not Interested always kept
        })
        self.assertEqual(self.services("kraftyz"), {
            "701": GIFT,
            "705": PV,                                       # by hand, none of its own: the whole value
            "706": f"Not Interested, {GIFT}",                # nothing dropped
            "707": GIFT,
        })
        self.assertEqual(self.services("rj"), {"702": "Not Interested"})          # its own keyword
        self.assertEqual(self.services("ohp"), {"703": "Photography", "705": PV})
        # No services of its own (no condition, no partner rule): everything
        self.assertEqual(self.services("lucksh"), {"703": "Makeup Artists, Photography"})

    def test_the_export_is_the_same(self):
        self.assertEqual(self.export_services("phodeo"), {"701": PV, "704": "Photography",
                                                          "706": f"Not Interested, {GIFT}", "707": PV,
                                                          "708": f"Not Interested, {PV}"})
        self.assertEqual(self.export_services("kraftyz")["707"], GIFT)
        self.assertEqual(self.export_services("admin")["707"], FULL["707"])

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
        # crm_vendor_service_conditions too: only Phodeo has a condition, so RJ names nothing
        self.assertEqual(vendor_services.terms_for(Session(self.engine), self.vendor_ids["kraftyz"]).partners,
                         ("makeup artists",))
        self.assertIsNone(vendor_services.terms_for(Session(self.engine), self.vendor_ids["rj"]))
        self.assertEqual(self.services("rj"), {"702": FULL["702"]})                         # everything
        self.assertEqual(self.services("phodeo")["704"], "Photography")


class PartnerVendorTests(ViewBase):
    """A vendor whose services are a partner rule (Lucksh: gifts) next to a branch vendor (Phodeo)."""

    def setUp(self):
        super().setUp()
        self.lucksh_takes_gifts()

    def test_phodeo_photography_lucksh_gifts_admin_everything(self):
        self.assertEqual(self.services("phodeo")["707"], PV)
        self.assertEqual(self.services("lucksh")["707"], GIFT)
        self.assertEqual(self.services("admin")["707"], FULL["707"])
        self.assertEqual(self.services("viewer")["707"], FULL["707"])
        self.assertEqual(self.export_services("phodeo")["707"], PV)
        self.assertEqual(self.export_services("lucksh")["707"], GIFT)
        self.assertEqual(self.export_services("admin")["707"], FULL["707"])

    def test_lucksh_list(self):
        self.assertEqual(self.services("lucksh"), {
            "701": GIFT,
            "703": "Makeup Artists, Photography",            # by hand, none of its own: the whole value
            "706": f"Not Interested, {GIFT}",
            "707": GIFT,
        })
        self.assertEqual(self.services("kraftyz"), {"705": PV})                   # names nothing now

    def test_filters_options_and_search(self):
        self.assertEqual(self.options("lucksh"), {GIFT: 3, "Makeup Artists": 1, "Photography": 1,
                                                  "Not Interested": 1})
        self.assertEqual(self.options("phodeo")[GIFT], 1)                         # only 706 (whole value)
        self.assertNotIn("707", self.services("lucksh", other_services="makeup"))
        self.assertNotIn("707", self.services("lucksh", search="videography"))
        self.assertIn("707", self.services("lucksh", search="gifts"))
        self.assertNotIn("707", self.services("phodeo", other_services="gifts"))
        self.assertNotIn("707", self.services("phodeo", search="makeup"))
        self.assertIn("707", self.services("admin", other_services="makeup"))


class FilterAndSearchTests(ViewBase):
    def test_filter_options_count_what_their_leads_show(self):
        self.assertEqual(self.options("phodeo"), {PV: 3, "Photography": 1, "Not Interested": 2, GIFT: 1})
        self.assertEqual(self.options("kraftyz"), {GIFT: 3, PV: 1, "Not Interested": 1})
        self.assertEqual(self.options("rj"), {"Not Interested": 1})
        self.assertEqual(self.options("ohp"), {"Photography": 1, PV: 1})
        self.assertEqual(self.options("lucksh"), {"Makeup Artists": 1, "Photography": 1})
        admin = self.options("admin")
        self.assertEqual((admin[GIFT], admin["Wedding Decor"], admin["Makeup Artists"]), (3, 3, 3))

    def test_the_other_services_filter_matches_what_they_see(self):
        self.assertEqual(set(self.services("admin", other_services="decor")), {"701", "704", "708"})
        self.assertEqual(self.services("phodeo", other_services="decor"), {})
        self.assertEqual(set(self.services("phodeo", other_services="gifts")), {"706"})     # the whole value
        self.assertEqual(set(self.services("phodeo", other_services="not interested")), {"706", "708"})
        self.assertEqual(set(self.services("kraftyz", other_services="photo")), {"705"})
        self.assertEqual(set(self.services("lucksh", other_services="photo")), {"703"})
        self.assertEqual(self.services("rj", other_services="makeup"), {})
        stats = self.get("/spin-leads/stats", "phodeo", other_services="decor")
        self.assertEqual(stats["total"], 0)

    def test_the_search_reads_what_they_see(self):
        self.assertEqual(set(self.services("admin", search="decor")), {"701", "704", "708"})
        self.assertEqual(self.services("phodeo", search="decor"), {})
        self.assertEqual(set(self.services("phodeo", search="gifts")), {"706"})
        self.assertEqual(set(self.services("phodeo", search="Lead 70")), {"701", "704", "706", "707", "708"})
        self.assertEqual(set(self.services("kraftyz", search="videography")), {"705"})
        self.assertEqual(self.services("kraftyz", search="makeup"), {})
        self.assertEqual(set(self.services("lucksh", search="makeup")), {"703"})

    def test_uploaded_spin_leads_too(self):
        result = self.import_spin({**base.SAMPLE["spin"], "otherWeddingServices": f"Photography, Mehendi Artists, {GIFT}",
                                   "assigned_to": "Phodeo"})
        key = result["lead_key"]
        response_cache.clear()
        self.assertEqual(self.services("phodeo")[key], "Photography")
        self.assertEqual(self.services("admin")[key], f"Photography, Mehendi Artists, {GIFT}")
        self.assertNotIn(key, self.services("phodeo", search="gifts"))
        self.assertNotIn(key, self.services("phodeo", other_services="mehendi"))
        self.assertIn(key, self.services("phodeo", other_services="photo"))
        self.assertIn(key, self.services("admin", search="gifts"))
        self.assertNotIn("Mehendi Artists", self.options("phodeo"))


class HelperTests(unittest.TestCase):
    def test_visible(self):
        phodeo = vendor_services.View(vendor_services.Terms(("photography", "videography"), ()))
        rj = vendor_services.View(vendor_services.Terms(("photography", "videography", "not interested"), ()))
        lucksh = vendor_services.View(vendor_services.Terms(None, ("wedding gifts & return gifts",)))
        value = f"{PV}, Decor, {GIFT}, Not Interested"
        self.assertEqual(vendor_services.visible(phodeo, value), f"{PV}, Not Interested")
        self.assertEqual(vendor_services.visible(rj, value), f"{PV}, Not Interested")
        self.assertEqual(vendor_services.visible(lucksh, value), f"{GIFT}, Not Interested")
        self.assertEqual(vendor_services.visible(lucksh, PV), PV)                            # none: whole
        self.assertEqual(vendor_services.visible(phodeo, "Not Interested, Decor"), "Not Interested, Decor")
        self.assertEqual(vendor_services.visible(phodeo, "Photography,Videography"), "Photography,Videography")
        self.assertEqual(vendor_services.visible(phodeo, "Decor,  Makeup"), "Decor,  Makeup")   # untouched
        self.assertEqual(vendor_services.visible(phodeo, "Photographyx, Decor"), "Photographyx, Decor")  # words
        self.assertIsNone(vendor_services.visible(phodeo, None))
        self.assertEqual(vendor_services.visible(None, GIFT), GIFT)                          # no restriction
        self.assertTrue(vendor_services.shows(lucksh, "NOT INTERESTED"))                    # always kept
        self.assertTrue(vendor_services.matches(lucksh, f"{PV}, {GIFT}", "gifts"))
        self.assertFalse(vendor_services.matches(lucksh, f"{PV}, {GIFT}", "video"))

    def test_no_services_no_view(self):
        vendor = SimpleNamespace(id=1, name="X")
        rules = SimpleNamespace(conditions={1: []}, partners=[])           # paused, no partner rule
        self.assertIsNone(vendor_services._terms(vendor, rules))
        rules = SimpleNamespace(conditions={}, partners=[("gifts", 1, None, None, None)])
        self.assertEqual(vendor_services._terms(vendor, rules),
                         vendor_services.Terms(None, ("gifts",)))


if __name__ == "__main__":
    unittest.main()
