"""Spin assignment rules edited by admins (app/services/assignment_rules.py, /api/v1/assignment-rules):
partner rules (crm_partner_rules) and vendor service conditions (crm_vendor_service_conditions), the
settings fallback while a table has no rows, the change log and who may do what.

Leads (tests/test_spin_service_rule.ROWS, all received 2026-11-25 06:00 UTC = 11:30 India time):
501 Phodeo branch, Photography & Videography · 502 Phodeo branch, Not Interested · 503 Phodeo branch,
gifts · 504 OHP branch, Wedding Decor + Makeup · 505 OHP branch, Makeup + P&V · 506 RJ branch, Not
Interested · 507 RJ branch, Wedding Decor · 508 area rules (Phodeo), Not Interested.
"""
import unittest
from datetime import datetime, timezone
from unittest import mock

from sqlmodel import Session, select

import tests.test_crm_leads_api as base
from tests.test_spin_history_upload import GIFT
from tests.test_spin_service_rule import ServiceRuleBase

from app.core import response_cache
from app.core.config import settings
from app.models.assignment_rule import AssignmentRuleLog, CrmPartnerRule, VendorServiceCondition
from app.models.user import User
from app.models.vendor import Vendor
from app.services import assignment_rules as rules_service

URL = f"{base.API}/assignment-rules"
NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)

# Today's behaviour (the settings), as the spin list shows it
TODAY = {
    "501": [("Phodeo", "branch")],
    "502": [],
    "503": [("Kraftyz", "partner")],
    "504": [],
    "505": [("OHP", "branch")],
    "506": [("RJ", "branch")],
    "507": [],
    "508": [],
}


def vendor(vid, name, active=True):
    return Vendor(id=vid, name=name, is_active=active, created_at=NOW, updated_at=NOW)


# ── The matching itself ────────────────────────────────────────────────
class PartnerMatchTests(unittest.TestCase):
    def setUp(self):
        self.k, self.off = vendor(5, "Kraftyz"), vendor(6, "Gone", active=False)
        self.active, self.by_id = [self.k], {5: self.k, 6: self.off}

    def match(self, partners, services, received):
        found = rules_service.Rules(tuple(partners), {}).partner_vendors(services, received, self.active, self.by_id)
        return [v.name for v in found]

    def test_keyword_any_case_anywhere_and_dates(self):
        start, end = datetime(2026, 11, 20, 18, 30), datetime(2026, 12, 1)
        rule = ("wedding gifts & return gifts", 5, None, start, end)
        self.assertEqual(self.match([rule], "Decor, WEDDING GIFTS & Return Gifts", start), ["Kraftyz"])   # from: included
        self.assertEqual(self.match([rule], "wedding gifts & return giftsXYZ", start), ["Kraftyz"])      # anywhere
        self.assertEqual(self.match([rule], GIFT, datetime(2026, 11, 20, 18, 29, 59)), [])             # before
        self.assertEqual(self.match([rule], GIFT, end), [])                                            # to: excluded
        self.assertEqual(self.match([rule[:4] + (None,)], GIFT, datetime(2030, 1, 1)), ["Kraftyz"])    # no end
        self.assertEqual(self.match([rule], GIFT, None), [])                                           # no received date
        self.assertEqual(self.match([rule], None, start), [])
        self.assertEqual(self.match([rule], "Wedding Decor", start), [])
        self.assertEqual(self.match([rule, ("gifts", 5, None, start, None)], GIFT, start), ["Kraftyz"])  # once

    def test_inactive_and_unknown_vendors_are_skipped(self):
        start = datetime(2026, 1, 1)
        self.assertEqual(self.match([("decor", 6, None, start, None)], "Decor", start), [])
        self.assertEqual(self.match([("decor", 99, None, start, None)], "Decor", start), [])
        self.assertEqual(self.match([("decor", None, "kraftyz", start, None)], "Decor", start), ["Kraftyz"])  # fallback: by name

    def test_conditions(self):
        r = rules_service.Rules((), {5: ["photography"], 6: []})
        self.assertTrue(r.allows(self.k, "Photography & Videography"))
        self.assertFalse(r.allows(self.k, "Photographyx"))                    # whole words
        self.assertFalse(r.allows(self.off, "Photography"))                   # []: never
        self.assertTrue(r.allows(vendor(7, "Other"), "Anything"))             # no row: no condition


# ── Through the API ────────────────────────────────────────────────────
class RulesApiBase(ServiceRuleBase):
    def setUp(self):
        super().setUp()
        with Session(self.engine, expire_on_commit=False) as s:
            for who, role in (("viewer", "viewer"), ("dhruva", "dhruva")):
                self.users[who] = User(name=who.title(), email=f"{who}@example.com", hashed_password="x", role=role)
                s.add(self.users[who])
            s.commit()

    def call(self, method, path="", who="admin", status=200, **kw):
        with self.logged_in(who):
            resp = self.client.request(method, f"{URL}{path}", **kw)
        self.assertEqual(resp.status_code, status, f"{method} {path}: {resp.text}")
        return resp.json()

    def add_rule(self, keyword, vendor_name, active_from="2026-01-01T00:00", active_to=None, status=201):
        body = {"keyword": keyword, "vendor_id": self.vendor_ids[vendor_name], "active_from": active_from}
        if active_to is not None:
            body["active_to"] = active_to
        return self.call("POST", "/partner-rules", status=status, json=body)

    def seed_like_migration(self):
        """The rows migrations/2026-12-03_assignment_rules.sql inserts."""
        with Session(self.engine) as s:
            s.add(CrmPartnerRule(keyword=GIFT, vendor_id=self.vendor_ids["kraftyz"], active_from=datetime(2026, 11, 20, 18, 30, tzinfo=timezone.utc),
                                 active_to=None, created_at=NOW, updated_at=NOW))
            for name, kws in (("phodeo", ["photography", "videography"]), ("ohp", ["photography", "videography"]),
                              ("rj", ["photography", "videography", "not interested"])):
                s.add(VendorServiceCondition(vendor_id=self.vendor_ids[name], keywords=kws, is_active=True,
                                             created_at=NOW, updated_at=NOW))
            s.commit()
        response_cache.clear()

    def log(self, **params):
        return self.call("GET", "/log", params=params)


class FallbackAndSeedTests(RulesApiBase):
    def test_empty_tables_use_the_settings(self):
        data = self.call("GET")
        self.assertEqual(data["fallback"], {"partner_rules": True, "service_conditions": True,
                                            "branch_vendor_rules": True})
        self.assertEqual(data["partner_rules"], [])
        sources = {c["vendor_name"]: (c["keywords"], c["source"]) for c in data["service_conditions"]}
        self.assertEqual(sources["RJ"], (["photography", "videography", "not interested"], "settings"))
        self.assertEqual(sources["Kraftyz"], (None, None))
        self.assertEqual(self.assigned(), TODAY)

    def test_seeded_rows_give_todays_assignments_without_the_settings(self):
        self.seed_like_migration()
        with mock.patch.object(settings, "SPIN_VENDOR_SERVICES", {}), \
                mock.patch.object(settings, "WEDDING_GIFTS_VENDOR_NAME", "Nobody"):
            self.assertEqual(self.assigned(), TODAY)
            data = self.call("GET")
        self.assertEqual(data["fallback"], {"partner_rules": False, "service_conditions": False,
                                            "branch_vendor_rules": True})
        self.assertEqual([(r["keyword"], r["vendor_name"], r["active_from"], r["active_to"], r["status"])
                          for r in data["partner_rules"]],
                         [(GIFT, "Kraftyz", "2026-11-21T00:00:00+05:30", None, "active")])

    def test_first_rule_keeps_the_settings_gift_rule(self):
        self.add_rule("Wedding Decor", "kraftyz")
        rules = self.call("GET", "/partner-rules")
        self.assertEqual(sorted((r["keyword"], r["active_from"]) for r in rules),
                         [("Wedding Decor", "2026-01-01T00:00:00+05:30"), (GIFT, "2026-11-21T00:00:00+05:30")])
        got = self.assigned()
        self.assertEqual(got["503"], [("Kraftyz", "partner")])
        self.assertEqual(got["504"], [("Kraftyz", "partner")])
        self.assertEqual(got["507"], [("Kraftyz", "partner")])
        copied = [e for e in self.log()["items"] if (e["after"] or {}).get("copied_from_settings")]
        self.assertEqual([e["action"] for e in copied], ["created"])

    def test_first_condition_change_keeps_the_others(self):
        self.call("PUT", f"/service-conditions/{self.vendor_ids['phodeo']}", json={"keywords": ["Not Interested"]})
        got = self.assigned()
        self.assertEqual((got["501"], got["502"], got["508"]), ([], [("Phodeo", "branch")], [("Phodeo", "suggested")]))
        self.assertEqual((got["505"], got["506"]), ([("OHP", "branch")], [("RJ", "branch")]))   # copied, unchanged
        self.assertFalse(self.call("GET")["fallback"]["service_conditions"])

    def test_removing_a_settings_condition_works(self):
        self.call("DELETE", f"/service-conditions/{self.vendor_ids['ohp']}")
        got = self.assigned()
        self.assertEqual(got["504"], [("OHP", "branch")])                       # no condition any more
        self.assertEqual(got["502"], [])                                        # Phodeo's kept


class PartnerRuleTests(RulesApiBase):
    def setUp(self):
        super().setUp()
        self.seed_like_migration()

    def test_rule_applies_at_once_with_its_dates(self):
        # Received 2026-11-25 11:30 India time
        made = self.add_rule("wedding DECOR", "rj", active_from="2026-11-25T11:30")
        self.assertEqual(made["status"], "active")
        got = self.assigned()
        self.assertEqual(got["504"], [("RJ", "partner")])                       # partners skip the conditions
        self.assertEqual(got["507"], [("RJ", "partner")])
        self.assertEqual(set(self.spin_items("rj")), {"504", "506", "507"})     # visibility follows
        self.call("PATCH", f"/partner-rules/{made['id']}", json={"active_from": "2026-11-25T11:30:01"})
        self.assertEqual(self.assigned()["504"], [])                            # starts after the lead
        self.call("PATCH", f"/partner-rules/{made['id']}",
                  json={"active_from": "2026-11-01T00:00", "active_to": "2026-11-25T11:30"})
        self.assertEqual(self.assigned()["504"], [])                            # to: excluded
        self.call("PATCH", f"/partner-rules/{made['id']}", json={"active_to": "2026-11-25T06:00:01Z"})
        self.assertEqual(self.assigned()["504"], [("RJ", "partner")])           # an offset is respected
        self.call("PATCH", f"/partner-rules/{made['id']}", json={"active_to": None})
        self.assertIsNone(next(r for r in self.call("GET", "/partner-rules") if r["id"] == made["id"])["active_to"])

    def test_inactive_vendor(self):
        made = self.add_rule("Wedding Decor", "ohp")
        with Session(self.engine) as s:
            ohp = s.get(Vendor, self.vendor_ids["ohp"])
            ohp.is_active = False
            s.add(ohp)
            s.commit()
        response_cache.clear()
        self.assertEqual(self.assigned()["507"], [])                            # skipped while inactive
        self.add_rule("Makeup", "ohp", status=422)
        self.call("PATCH", f"/partner-rules/{made['id']}", json={"vendor_id": self.vendor_ids["ohp"]}, status=422)
        self.add_rule("Makeup", "kraftyz")
        self.call("POST", "/partner-rules", status=422, json={"keyword": "x", "vendor_id": 999})

    def test_manual_choices_win(self):
        with self.logged_in("admin"):
            resp = self.client.put(f"{base.API}/leads/spin/503/crm", json={"vendor_ids": [self.vendor_ids["rj"]]})
        self.assertEqual(resp.status_code, 200, resp.text)
        response_cache.clear()
        self.assertEqual(self.assigned()["503"], [("RJ", "manual"), ("Kraftyz", "partner")])   # added by hand: partner kept
        with self.logged_in("admin"):
            resp = self.client.delete(f"{base.API}/leads/spin/503/vendors/{self.vendor_ids['kraftyz']}")
        self.assertEqual(resp.status_code, 200, resp.text)
        response_cache.clear()
        self.add_rule("Return Gifts", "kraftyz")                                    # another matching rule
        self.assertEqual(self.assigned()["503"], [("RJ", "manual")])            # removing sticks

    def test_validation_and_overlaps(self):
        first = self.add_rule("Wedding Decor", "rj", active_from="2026-11-01T00:00", active_to="2026-12-01T00:00")
        self.add_rule("  wedding   DECOR ", "rj", active_from="2026-11-30T00:00", status=409)   # any case / spacing
        self.add_rule("Wedding Decor", "rj", active_from="2026-10-01T00:00", status=409)        # open end over it
        self.add_rule("Wedding Decor", "rj", active_from="2026-12-01T00:00")                    # adjacent: fine
        self.add_rule("Wedding Decor", "ohp", active_from="2026-11-01T00:00")                   # another vendor: fine
        self.add_rule("Wedding Decor", "rj", active_from="2026-10-01T00:00", active_to="2026-11-01T00:00")
        self.add_rule("Decor", "rj", active_from="2026-11-01T00:00", active_to="2026-11-01T00:00", status=422)  # to <= from
        self.add_rule("   ", "rj", status=422)
        self.call("POST", "/partner-rules", status=422, json={"keyword": "x", "vendor_id": 1, "extra": 1})
        rid = first["id"]
        self.call("PATCH", f"/partner-rules/{rid}", json={}, status=422)
        self.call("PATCH", f"/partner-rules/{rid}", json={"keyword": None}, status=422)
        self.call("PATCH", f"/partner-rules/{rid}", json={"active_to": None}, status=409)   # would overlap Dec 1 on
        self.call("PATCH", "/partner-rules/9999", json={"keyword": "x"}, status=404)
        self.call("POST", "/partner-rules/9999/end", status=404)

    def test_end(self):
        live = self.add_rule("Wedding Decor", "rj")
        ended = self.call("POST", f"/partner-rules/{live['id']}/end")
        self.assertEqual(ended["status"], "ended")
        self.assertIsNotNone(ended["active_to"])
        self.assertEqual(self.assigned()["507"], [("RJ", "partner")])           # leads received before: kept
        self.call("POST", f"/partner-rules/{live['id']}/end", status=409)
        upcoming = self.add_rule("Makeup", "rj", active_from="2030-01-01T00:00")
        self.assertEqual(upcoming["status"], "upcoming")
        ended = self.call("POST", f"/partner-rules/{upcoming['id']}/end")
        self.assertEqual((ended["active_to"], ended["status"]), ("2030-01-01T00:00:00+05:30", "ended"))
        self.call("POST", f"/partner-rules/{upcoming['id']}/end", status=409)   # can never apply: ended
        self.assertEqual({r["keyword"] for r in self.call("GET", "/partner-rules", params={"status": "ended"})},
                         {"Wedding Decor", "Makeup"})
        self.assertEqual(len(self.call("GET", "/partner-rules", params={"vendor_id": self.vendor_ids["rj"]})), 2)


class ConditionTests(RulesApiBase):
    def setUp(self):
        super().setUp()
        self.seed_like_migration()

    def test_set_remove_and_never(self):
        p, o, r = self.vendor_ids["phodeo"], self.vendor_ids["ohp"], self.vendor_ids["rj"]
        view = self.call("PUT", f"/service-conditions/{p}", json={"keywords": [" not   interested ", "Not Interested"]})
        self.assertEqual((view["keywords"], view["source"]), (["not interested"], "table"))
        self.call("DELETE", f"/service-conditions/{o}")
        self.call("PUT", f"/service-conditions/{r}", json={"keywords": []})
        got = self.assigned()
        self.assertEqual((got["501"], got["502"]), ([], [("Phodeo", "branch")]))
        self.assertEqual((got["504"], got["505"]), ([("OHP", "branch")], [("OHP", "branch")]))
        self.assertEqual(got["506"], [])
        self.call("PUT", f"/service-conditions/{p}", json={"keywords": [""]}, status=422)
        self.call("PUT", "/service-conditions/999", json={"keywords": ["x"]}, status=422)
        # Every condition removed: no conditions, and the settings don't come back
        for vid in (p, r):
            self.call("DELETE", f"/service-conditions/{vid}")
        data = self.call("GET")
        self.assertFalse(data["fallback"]["service_conditions"])
        self.assertTrue(all(c["keywords"] is None and c["source"] is None for c in data["service_conditions"]))
        self.assertEqual(self.assigned()["502"], [("Phodeo", "branch")])

    def test_bulk_is_all_or_nothing(self):
        p, o = self.vendor_ids["phodeo"], self.vendor_ids["ohp"]
        with Session(self.engine) as s:
            k = s.get(Vendor, self.vendor_ids["kraftyz"])
            k.is_active = False
            s.add(k)
            s.commit()
        before = self.call("GET", "/service-conditions")
        self.call("PUT", "/service-conditions", status=422, json={"conditions": [
            {"vendor_id": p, "keywords": ["makeup"]}, {"vendor_id": self.vendor_ids["kraftyz"], "keywords": ["gifts"]}]})
        self.call("PUT", "/service-conditions", status=422, json={"conditions": [
            {"vendor_id": p, "keywords": ["makeup"]}, {"vendor_id": p, "keywords": None}]})
        self.assertEqual(self.call("GET", "/service-conditions"), before)
        self.assertEqual(self.log()["total"], 0)
        view = self.call("PUT", "/service-conditions", json={"conditions": [
            {"vendor_id": p, "keywords": ["makeup"]}, {"vendor_id": o, "keywords": None}]})
        self.assertEqual({c["vendor_name"]: c["keywords"] for c in view if c["vendor_name"] in ("Phodeo", "OHP")},
                         {"Phodeo": ["makeup"], "OHP": None})
        self.assertEqual(self.assigned()["504"], [("OHP", "branch")])
        self.assertEqual(self.log()["total"], 2)


class LogAndAccessTests(RulesApiBase):
    def test_every_change_is_logged(self):
        made = self.add_rule("Wedding Decor", "rj")
        self.call("PATCH", f"/partner-rules/{made['id']}", json={"keyword": "Decor"})
        self.call("POST", f"/partner-rules/{made['id']}/end")
        self.call("PUT", f"/service-conditions/{self.vendor_ids['ohp']}", json={"keywords": ["decor"]})
        self.call("PUT", f"/service-conditions/{self.vendor_ids['ohp']}", json={"keywords": ["decor"]})   # no change
        self.call("DELETE", f"/service-conditions/{self.vendor_ids['ohp']}")
        log = self.log(page_size=50)
        mine = [(e["kind"], e["action"], e["vendor_name"]) for e in log["items"]
                if not (e["after"] or {}).get("copied_from_settings")]
        self.assertEqual(mine, [("service_condition", "removed", "OHP"), ("service_condition", "set", "OHP"),
                                ("partner_rule", "ended", "RJ"), ("partner_rule", "updated", "RJ"),
                                ("partner_rule", "created", "RJ")])
        updated = next(e for e in log["items"] if e["action"] == "updated")
        self.assertEqual((updated["before"]["keyword"], updated["after"]["keyword"], updated["actor_name"]),
                         ("Wedding Decor", "Decor", "Admin"))
        with Session(self.engine) as s:
            self.assertEqual(len(s.exec(select(AssignmentRuleLog)).all()), log["total"])
        self.assertEqual({e["kind"] for e in self.log(kind="partner_rule")["items"]}, {"partner_rule"})
        self.assertEqual({e["vendor_name"] for e in self.log(vendor_id=self.vendor_ids["ohp"])["items"]}, {"OHP"})
        self.assertEqual(len(self.log(page_size=10, page=1)["items"]), min(10, log["total"]))
        self.assertEqual(self.log(page_size=10, page=9)["items"], [])

    def test_who_may(self):
        for path in ("", "/partner-rules", "/service-conditions", "/log", f"/vendors/{self.vendor_ids['rj']}"):
            self.call("GET", path, "viewer")
            for who in ("phodeo", "unlinked", "dhruva"):
                self.call("GET", path, who, status=403)
        self.call("GET", "/vendors/999", status=404)
        body = {"keyword": "Decor", "vendor_id": self.vendor_ids["rj"]}
        for who in ("viewer", "phodeo", "dhruva"):
            self.call("POST", "/partner-rules", who, status=403, json=body)
            self.call("PUT", f"/service-conditions/{self.vendor_ids['rj']}", who, status=403, json={"keywords": []})
            self.call("PUT", "/service-conditions", who, status=403, json={"conditions": []})
            self.call("DELETE", f"/service-conditions/{self.vendor_ids['rj']}", who, status=403)
        self.assertEqual(self.log()["total"], 0)
        self.assertEqual(self.assigned(), TODAY)


if __name__ == "__main__":
    unittest.main()
