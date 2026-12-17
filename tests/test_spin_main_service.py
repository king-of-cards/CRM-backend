"""The spin main service (details "service": "Wedding Cards", "Return Gifts", "Gift Hampers" …): partner
rules and service conditions match it together with the Other wedding services (lead_crm.rule_services),
and a vendor login's Other wedding services include it, first, when it is one of the vendor's own
(app/services/vendor_services.py). The main Service column is never changed.

Service conditions: the defaults (Phodeo / OHP Photography, Videography; RJ also Not Interested).
Partner rules: Lucksh "Return Gifts" and "Gift Hampers".

801 Jayanagar  main PV            other Not Interested                      -> Phodeo (the main service)
802 Mysore     main PV            other Holiday Packages, Decor             -> OHP (the main service)
803 Jayanagar  main Wedding Cards other Not Interested                      -> nobody
804 Jayanagar  main Gift Hampers  other Wedding Invitations                 -> Lucksh (partner, main)
805 Jayanagar  main Return Gifts  other Not Interested                      -> Lucksh (partner, main)
806 Jayanagar  main Wedding Cards other PV, Wedding Gifts & Return Gifts    -> Phodeo + Lucksh (partner, other)
807 Jayanagar  main PV            other PV, Wedding Decor                   -> Phodeo
"""
import csv
import io
import unittest
from datetime import datetime, timezone
from unittest import mock

from sqlmodel import Session

import tests.test_crm_leads_api as base
from tests.test_spin_history_upload import GIFT
from tests.test_spin_service_rule import PV, ServiceRuleBase, row

from app.api.v1.endpoints import spin_leads as spin_ep
from app.core import response_cache
from app.models.assignment_rule import CrmPartnerRule
from app.models.user import User
from app.models.vendor import Vendor
from app.models.vendor_user import VendorUser
from app.services import assignment_rules as rules_service
from app.services import lead_crm, vendor_services

SERVICES = "additional_details.otherWeddingServices"
MAIN = "additional_details.service"
COLUMNS = [*base.WORKFLOW_COLUMNS,
           {"name": MAIN, "type": "string", "json_field": True, "source": "additional_details", "key": "service"}]


def main_row(lead_id, main, other, branch_id=4):
    return {**row(lead_id, other, branch_id=branch_id), MAIN: main}


ROWS = [
    main_row(801, PV, "Not Interested"),
    main_row(802, PV, "Holiday Packages for Couples, Wedding Decor", branch_id=10),
    main_row(803, "Wedding Cards", "Not Interested"),
    main_row(804, "Gift Hampers", "Wedding Invitations"),
    main_row(805, "Return Gifts", "Not Interested"),
    main_row(806, "Wedding Cards", f"{PV}, {GIFT}"),
    main_row(807, PV, f"{PV}, Wedding Decor"),
]
FULL = {str(r["id"]): r[SERVICES] for r in ROWS}


def fake_filter_options(ids=None, flow=spin_ep.SPIN):
    services: dict[str, int] = {}
    for r in base.WORKFLOW_ROWS:
        if ids is None or str(r["id"]) in ids:
            for s in spin_ep.split_services(r.get(SERVICES)):
                services[s] = services.get(s, 0) + 1
    return {"budgets": [], "pincodes": [], "has_branch": True, "has_pincode": False, "has_budget": False,
            "workflow_branches": {}, "workflow_total": len(base.WORKFLOW_ROWS), "workflow_other_services": services}


class MainServiceBase(ServiceRuleBase):
    def setUp(self):
        super().setUp()
        self.main = [mock.patch.object(base, "WORKFLOW_ROWS", ROWS),
                     mock.patch.object(base, "WORKFLOW_COLUMNS", COLUMNS),
                     mock.patch.object(spin_ep, "spin_filter_options", fake_filter_options)]
        for p in self.main:
            p.start()
        with Session(self.engine, expire_on_commit=False) as s:
            lucksh = Vendor(name="Lucksh by Madhu", priority=50, created_at=base.NOW, updated_at=base.NOW)
            s.add(lucksh)
            self.users["lucksh"] = User(name="lucksh", email="lucksh@example.com", hashed_password="x", role="vendor")
            s.add(self.users["lucksh"])
            s.commit()
            s.add(VendorUser(user_id=self.users["lucksh"].id, vendor_id=lucksh.id))
            for keyword in ("Return Gifts", "Gift Hampers"):
                s.add(CrmPartnerRule(keyword=keyword, vendor_id=lucksh.id,
                                     active_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
                                     created_at=base.NOW, updated_at=base.NOW))
            s.commit()
            self.vendor_ids["lucksh"] = lucksh.id
        rules_service._changed()
        response_cache.clear()

    def tearDown(self):
        for p in self.main:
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


class AssignmentTests(MainServiceBase):
    def test_rules_match_the_main_service_too(self):
        self.assertEqual(self.assigned(), {
            "801": [("Phodeo", "branch")],                       # its condition takes the main service
            "802": [("OHP", "branch")],
            "803": [],                                           # Wedding Cards: nobody's
            "804": [("Lucksh by Madhu", "partner")],             # Gift Hampers (main)
            "805": [("Lucksh by Madhu", "partner")],             # Return Gifts (main)
            "806": [("Phodeo", "branch"), ("Lucksh by Madhu", "partner")],
            "807": [("Phodeo", "branch")],
        })

    def test_vendor_logins_see_those_leads(self):
        self.assertEqual(set(self.spin_items("phodeo")), {"801", "806", "807"})
        self.assertEqual(set(self.spin_items("lucksh")), {"804", "805", "806"})
        self.assertEqual(set(self.spin_items("ohp")), {"802"})

    def test_unassigned_reason(self):
        crm = {k: i["crm"] for k, i in self.spin_items("admin").items()}
        self.assertEqual(crm["803"]["unassigned_reason"]["code"], "service_not_taken")
        self.assertIsNone(crm["801"]["unassigned_reason"])

    def test_uploaded_spin_leads_too(self):
        result = self.import_spin({**base.SAMPLE["spin"], "service": "Return Gifts", "assigned_to": "Automatic",
                                   "otherWeddingServices": "Not Interested"})
        key = result["lead_key"]
        response_cache.clear()
        self.assertEqual(self.assigned()[key], [("Lucksh by Madhu", "partner")])   # Phodeo: not its service
        self.assertEqual(self.services("lucksh")[key], "Return Gifts, Not Interested")
        self.assertEqual(self.services("admin")[key], "Not Interested")


class VendorViewTests(MainServiceBase):
    def test_vendors_see_their_main_service_first(self):
        self.assertEqual(self.services("phodeo"), {
            "801": f"{PV}, Not Interested",                      # main service added; Not Interested kept
            "806": PV,                                           # Wedding Cards isn't Phodeo's: not added
            "807": PV,                                           # already listed: not twice; decor dropped
        })
        self.assertEqual(self.services("lucksh"), {
            "804": "Gift Hampers",                               # only the main service is its own
            "805": "Return Gifts, Not Interested",
            "806": GIFT,
        })
        self.assertEqual(self.services("ohp"), {"802": PV})
        self.assertEqual(self.services("admin"), FULL)

    def test_the_service_column_is_unchanged(self):
        self.assertEqual(self.spin_items("lucksh")["804"][MAIN], "Gift Hampers")
        self.assertEqual(self.spin_items("phodeo")["806"][MAIN], "Wedding Cards")
        self.assertEqual(self.spin_items("lucksh")["806"][MAIN], "Wedding Cards")

    def test_export(self):
        self.assertEqual(self.export_services("lucksh"), {"804": "Gift Hampers",
                                                          "805": "Return Gifts, Not Interested", "806": GIFT})
        self.assertEqual(self.export_services("admin")["804"], "Wedding Invitations")

    def test_filter_options_filter_and_search(self):
        self.assertEqual(self.options("lucksh"), {"Gift Hampers": 1, "Return Gifts": 1, "Not Interested": 1, GIFT: 1})
        self.assertEqual(self.options("phodeo"), {PV: 3, "Not Interested": 1})
        self.assertEqual(set(self.services("lucksh", other_services="hampers")), {"804"})
        self.assertEqual(self.services("lucksh", other_services="invitations"), {})
        self.assertEqual(self.services("phodeo", other_services="decor"), {})
        self.assertEqual(set(self.services("admin", other_services="decor")), {"802", "807"})
        self.assertEqual(self.services("ohp", search="holiday"), {})
        self.assertEqual(set(self.services("lucksh", search="return gifts")), {"805", "806"})


class HelperTests(unittest.TestCase):
    def test_rule_services(self):
        self.assertEqual(lead_crm.rule_services("Return Gifts", "Not Interested"), "Return Gifts, Not Interested")
        self.assertEqual(lead_crm.rule_services(None, "A, B"), "A, B")
        self.assertEqual(lead_crm.rule_services("  ", "A"), "A")
        self.assertEqual(lead_crm.rule_services("Gift Hampers", None), "Gift Hampers")
        self.assertEqual(lead_crm.rule_services("Gift Hampers", ""), "Gift Hampers")
        self.assertEqual(lead_crm.rule_services(PV, f"{PV.lower()}, Decor"), f"{PV.lower()}, Decor")   # listed
        self.assertIsNone(lead_crm.rule_services(None, None))
        facts = lead_crm.LeadFacts("1", services="Not Interested", main_service="Return Gifts")
        self.assertEqual(facts.rule_services, "Return Gifts, Not Interested")

    def test_visible_with_the_main_service(self):
        lucksh = vendor_services.View(vendor_services.Terms(None, ("return gifts", "gift hampers")))
        phodeo = vendor_services.View(vendor_services.Terms(("photography", "videography"), ()))
        self.assertEqual(vendor_services.visible(lucksh, "Wedding Invitations", "Gift Hampers"), "Gift Hampers")
        self.assertEqual(vendor_services.visible(lucksh, None, "Gift Hampers"), "Gift Hampers")
        self.assertEqual(vendor_services.visible(lucksh, "Not Interested", "Return Gifts"),
                         "Return Gifts, Not Interested")
        self.assertEqual(vendor_services.visible(lucksh, "Decor", "Wedding Cards"), "Decor")        # none: whole
        self.assertEqual(vendor_services.visible(phodeo, f"{PV}, Decor", PV), PV)                   # not twice
        self.assertEqual(vendor_services.visible(phodeo, PV, PV), PV)
        self.assertEqual(vendor_services.visible(None, "Decor", PV), "Decor")                       # no restriction
        self.assertTrue(vendor_services.matches(lucksh, "Wedding Invitations", "hampers", "Gift Hampers"))
        self.assertFalse(vendor_services.matches(lucksh, "Wedding Invitations", "invitations", "Gift Hampers"))


if __name__ == "__main__":
    unittest.main()
