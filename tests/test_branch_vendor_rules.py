"""Branch -> vendor rules with dates (crm_branch_vendor_rules, app/services/assignment_rules.py, API
/api/v1/assignment-rules/branch-vendor-rules) and the Branches page vendor (from now on).

The seed (seed_like_migration) mirrors migrations/2026-12-04_branch_vendor_rules.sql: every branch one
open-ended rule with its vendor, HSR Layout Phodeo until 5 Dec 2026 00:00 IST (= 2026-12-04 18:30 UTC)
and OHP from then. Service conditions: the defaults (Phodeo / OHP photography, videography; RJ also
not interested). Branches: 1 Chamrajpet, 2 HSR Layout (added here), 4 Jayanagar (Bangalore), 10 Mysore;
none has a vendor picked, so without rules the area rules give RJ / Phodeo / Phodeo / OHP.
"""
import unittest
from datetime import datetime, timezone
from unittest import mock

from sqlmodel import Session, select

import tests.test_crm_leads_api as base
from tests.test_spin_history_upload import GIFT
from tests.test_spin_service_rule import PV, ServiceRuleBase

from app.api.v1.endpoints import branches as branches_ep
from app.core import response_cache
from app.models.assignment_rule import AssignmentRuleLog, BranchVendorRule
from app.models.branch import Branch
from app.models.user import User
from app.services import assignment_rules as rules_service

URL = f"{base.API}/assignment-rules/branch-vendor-rules"
CUT = datetime(2026, 12, 4, 18, 30, tzinfo=timezone.utc)          # 5 Dec 2026 00:00 IST
NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)


def row(lead_id, services, branch_id, created):
    return {"id": lead_id, "name": f"Lead {lead_id}", "phone": f"98451{lead_id:05d}", "created_at": created,
            "branch_id": branch_id, "additional_details.pincode": None,
            "additional_details.occasionDate": "2026-12-20", "additional_details.estimatedBudgetPerCard": "10-20",
            "additional_details.otherWeddingServices": services}


ROWS = [
    row(601, PV, 2, "2026-12-04T18:29:59"),                 # HSR, 4 Dec 23:59:59 IST
    row(602, PV, 2, "2026-12-04T18:30:00"),                 # HSR, 5 Dec 00:00 IST
    row(603, "Wedding Decor", 2, "2026-12-05T06:00:00"),    # HSR, after: OHP doesn't take decor
    row(604, "Not Interested", 2, "2026-12-05T06:00:00"),   # HSR, after: OHP doesn't take it either
    row(605, "Not Interested", 1, "2026-12-05T06:00:00"),   # Chamrajpet, after: RJ
    row(606, PV, 4, "2026-12-05T06:00:00"),                 # Jayanagar, after: Phodeo
    row(607, f"{PV}, {GIFT}", 4, "2026-12-05T06:00:00"),    # Jayanagar + gifts: Phodeo + Kraftyz
    row(608, PV, 10, "2026-11-25T06:00:00"),                # Mysore, before: OHP
    row(610, PV, 2, "2026-12-11T00:00:00"),                 # HSR, 11 Dec
]

WITH_SEED = {
    "601": [("Phodeo", "branch")],
    "602": [("OHP", "branch")],
    "603": [],
    "604": [],
    "605": [("RJ", "branch")],
    "606": [("Phodeo", "branch")],
    "607": [("Phodeo", "branch"), ("Kraftyz", "partner")],
    "608": [("OHP", "branch")],
    "610": [("OHP", "branch")],
}


def at(moment: datetime):
    """Freeze the rules' "now" (ending rules, the Branches page, statuses)."""
    return mock.patch.object(rules_service, "now_utc", lambda: moment)


class BranchRuleBase(ServiceRuleBase):
    def setUp(self):
        super().setUp()
        self.rows = mock.patch.object(base, "WORKFLOW_ROWS", ROWS)
        self.rows.start()
        self.counts = mock.patch.object(branches_ep, "_lead_counts", lambda: {})   # its own database session
        self.counts.start()
        with Session(self.engine, expire_on_commit=False) as s:
            s.add(Branch(id=2, name="HSR Layout", code="HSR 002", city="Bangalore", source="workflow",
                         created_at=NOW, updated_at=NOW))
            for who, role in (("viewer", "viewer"),):
                self.users[who] = User(name=who.title(), email=f"{who}@example.com", hashed_password="x", role=role)
                s.add(self.users[who])
            s.commit()
        response_cache.clear()

    def tearDown(self):
        self.counts.stop()
        self.rows.stop()
        super().tearDown()

    def seed_like_migration(self):
        v = self.vendor_ids
        with Session(self.engine) as s:
            for branch_id, vendor, start, end in ((1, "rj", None, None), (4, "phodeo", None, None),
                                                  (10, "ohp", None, None), (2, "phodeo", None, CUT),
                                                  (2, "ohp", CUT, None)):
                s.add(BranchVendorRule(branch_id=branch_id, vendor_id=v[vendor], active_from=start, active_to=end,
                                       created_at=NOW, updated_at=NOW))
            s.commit()
        rules_service._changed()

    def call(self, method, path="", who="admin", status=200, url=URL, **kw):
        with self.logged_in(who):
            resp = self.client.request(method, f"{url}{path}", **kw)
        self.assertEqual(resp.status_code, status, f"{method} {path}: {resp.text}")
        response_cache.clear()
        return resp.json()

    def rules_of(self, branch_id) -> list[tuple]:
        names = {v: k for k, v in self.vendor_ids.items()}
        with Session(self.engine) as s:
            rows = s.exec(select(BranchVendorRule).where(BranchVendorRule.branch_id == branch_id)).all()
            out = [(names[r.vendor_id], r.active_from and r.active_from.replace(tzinfo=timezone.utc),
                    r.active_to and r.active_to.replace(tzinfo=timezone.utc)) for r in rows]
        return sorted(out, key=lambda r: (r[1] is not None, r[1] or NOW))

    def branch(self, branch_id) -> dict:
        data = self.call("GET", url=f"{base.API}/branches")
        return next(b for b in data["branches"] if b["id"] == branch_id)


# ── The matching itself ────────────────────────────────────────────────
class MatchTests(unittest.TestCase):
    def test_dates(self):
        cut = CUT.replace(tzinfo=None)
        r = rules_service.Rules((), {}, {2: ((7, None, cut), (8, cut, None)), 3: ((9, cut, datetime(2027, 1, 1)),)})
        self.assertEqual(r.branch_vendor_id(2, datetime(2020, 1, 1)), 7)          # no start: from the beginning
        self.assertEqual(r.branch_vendor_id(2, datetime(2026, 12, 4, 18, 29, 59)), 7)
        self.assertEqual(r.branch_vendor_id(2, cut), 8)                           # to excluded, from included
        self.assertEqual(r.branch_vendor_id("2", datetime(2030, 1, 1)), 8)        # branch id as text
        self.assertIs(r.branch_vendor_id(3, datetime(2026, 1, 1)), rules_service.NO_RULE)   # before its start
        self.assertIs(r.branch_vendor_id(3, datetime(2027, 1, 1)), rules_service.NO_RULE)   # after its end
        self.assertIs(r.branch_vendor_id(5, cut), rules_service.NO_RULE)          # no rule for the branch
        self.assertIs(r.branch_vendor_id(2, None), rules_service.NO_RULE)         # no received date
        self.assertIs(r.branch_vendor_id(None, cut), rules_service.NO_RULE)
        self.assertIs(r.branch_vendor_id("x", cut), rules_service.NO_RULE)


# ── Assignment ─────────────────────────────────────────────────────────
class AssignmentTests(BranchRuleBase):
    def test_without_rules_the_branch_vendor_applies_as_before(self):
        got = self.assigned()
        self.assertEqual(got["601"], [("Phodeo", "branch")])
        self.assertEqual(got["602"], [("Phodeo", "branch")])                     # HSR still Phodeo
        self.assertEqual(got["610"], [("Phodeo", "branch")])

    def test_the_received_date_picks_the_rule(self):
        self.seed_like_migration()
        self.assertEqual(self.assigned(), WITH_SEED)

    def test_vendor_logins_and_stats_follow(self):
        self.seed_like_migration()
        self.assertEqual(set(self.spin_items("phodeo")), {"601", "606", "607"})
        self.assertEqual(set(self.spin_items("ohp")), {"602", "608", "610"})
        self.assertEqual(set(self.spin_items("rj")), {"605"})
        self.assertEqual(set(self.spin_items("kraftyz")), {"607"})
        self.assertEqual(self.get("/leads/spin/602/crm")["vendors"][0]["vendor"]["name"], "OHP")

    def test_no_rule_for_the_date_falls_back(self):
        with Session(self.engine) as s:                     # HSR: OHP from 5 Dec only
            s.add(BranchVendorRule(branch_id=2, vendor_id=self.vendor_ids["ohp"], active_from=CUT, active_to=None,
                                   created_at=NOW, updated_at=NOW))
            s.commit()
        rules_service._changed()
        got = self.assigned()
        self.assertEqual(got["601"], [("Phodeo", "branch")])                     # before: the area rules
        self.assertEqual(got["602"], [("OHP", "branch")])
        self.assertEqual(got["606"], [("Phodeo", "branch")])                     # Jayanagar: no rule at all

    def test_a_vendor_the_condition_rejects_is_not_suggested_either(self):
        """Like live lead 4574: the branch rule gives OHP, the lead only wants gifts. OHP is neither assigned
        nor suggested; the gifts partner still gets it. A photography lead from the same branch: OHP both."""
        self.seed_like_migration()
        extra = ROWS + [row(611, GIFT, 10, "2026-12-05T06:00:00"),          # Mysore (rule: OHP), gifts only
                        row(612, PV, 10, "2026-12-05T06:00:00")]            # Mysore, photography
        with mock.patch.object(base, "WORKFLOW_ROWS", extra):
            response_cache.clear()
            got = self.assigned()
            self.assertEqual(got["611"], [("Kraftyz", "partner")])
            self.assertEqual(got["612"], [("OHP", "branch")])
            items = self.spin_items()                                       # the list's crm objects
            gifts, photos = items["611"]["crm"], items["612"]["crm"]
            self.assertEqual(gifts["vendor"]["name"], "Kraftyz")
            self.assertIsNone(gifts["suggested_vendor"])                    # was OHP (area rules alone)
            self.assertEqual(photos["vendor"]["name"], "OHP")
            self.assertEqual(photos["suggested_vendor"]["name"], "OHP")

    def test_manual_assignments_still_win(self):
        self.seed_like_migration()
        self.put("602", {"vendor_ids": [self.vendor_ids["phodeo"]]})
        self.assertEqual(self.assigned()["602"], [("Phodeo", "manual")])

    def test_an_inactive_rule_vendor_gives_the_area_rules(self):
        self.seed_like_migration()
        with Session(self.engine) as s:
            ohp = s.get(base.Vendor, self.vendor_ids["ohp"])
            ohp.is_active = False
            s.add(ohp)
            s.commit()
        rules_service._changed()
        self.assertEqual(self.assigned()["602"], [("Phodeo", "suggested")])      # Bangalore -> Phodeo


# ── Why a lead has no vendor (crm.unassigned_reason) ────────────────────
NO_PLACE = {**row(613, PV, None, "2026-12-05T06:00:00")}                 # no branch, no location
REASON_ROWS = ROWS + [row(611, GIFT, 10, "2026-12-05T06:00:00"),          # Mysore (rule: OHP), gifts only
                      row(612, PV, 10, "2026-12-05T06:00:00"),            # Mysore, photography
                      NO_PLACE]


class UnassignedReasonTests(BranchRuleBase):
    def setUp(self):
        super().setUp()
        self.reason_rows = mock.patch.object(base, "WORKFLOW_ROWS", REASON_ROWS)
        self.reason_rows.start()
        response_cache.clear()
        self.seed_like_migration()

    def tearDown(self):
        self.reason_rows.stop()
        super().tearDown()

    def reasons(self) -> dict[str, tuple | None]:
        """{lead key: (code, vendor name or None) or None} from the spin list."""
        out = {}
        for key, item in self.spin_items().items():
            r = item["crm"]["unassigned_reason"]
            out[key] = (r["code"], (r["vendor"] or {}).get("name")) if r else None
        return out

    def single(self, key):
        r = self.get(f"/leads/spin/{key}/crm")["unassigned_reason"]
        return (r["code"], (r["vendor"] or {}).get("name")) if r else None

    def delete_vendor(self, key, vendor):
        with self.logged_in("admin"):
            resp = self.client.delete(f"{base.API}/leads/spin/{key}/vendors/{self.vendor_ids[vendor]}")
        self.assertEqual(resp.status_code, 200, resp.text)
        response_cache.clear()

    def set_condition(self, vendor, keywords):
        with Session(self.engine) as s:
            admin = s.get(User, self.users["admin"].id)
            rules_service.set_condition(s, admin, self.vendor_ids[vendor], keywords)
        response_cache.clear()

    def test_null_when_the_lead_has_vendors(self):
        got = self.reasons()
        for key in ("601", "602", "605", "606", "607", "608", "610", "611", "612"):
            self.assertIsNone(got[key], key)

    def test_service_not_taken(self):
        got = self.reasons()
        self.assertEqual(got["603"], ("service_not_taken", "OHP"))           # HSR -> OHP, Wedding Decor
        self.assertEqual(got["604"], ("service_not_taken", "OHP"))           # HSR -> OHP, Not Interested
        self.assertEqual(self.single("603"), ("service_not_taken", "OHP"))   # the lead's own endpoint: the same

    def test_vendor_paused(self):
        self.set_condition("ohp", [])                                       # "Pause automatic Spin leads"
        got = self.reasons()
        self.assertEqual(got["612"], ("vendor_paused", "OHP"))               # photography, but OHP is paused
        self.assertEqual(got["603"], ("vendor_paused", "OHP"))
        self.assertIsNone(got["611"])                                       # the gifts partner still gets it
        self.assertEqual(self.single("612"), ("vendor_paused", "OHP"))

    def test_vendor_inactive(self):
        with Session(self.engine) as s:                                     # OHP: Mysore's rule and the fallback
            ohp = s.get(base.Vendor, self.vendor_ids["ohp"])
            ohp.is_active = False
            s.add(ohp)
            s.commit()
        rules_service._changed()
        got = self.reasons()
        self.assertEqual(got["612"], ("vendor_inactive", "OHP"))             # no area rule for Mysore either
        self.assertEqual(self.single("612"), ("vendor_inactive", "OHP"))

    def test_no_branch_vendor(self):
        self.assertEqual(self.reasons()["613"], ("no_branch_vendor", None))
        self.assertEqual(self.single("613"), ("no_branch_vendor", None))

    def test_vendor_removed(self):
        self.delete_vendor("612", "ohp")                                    # the branch vendor
        self.delete_vendor("611", "kraftyz")                                # the only vendor: the gifts partner
        self.delete_vendor("607", "kraftyz")                                # both: the main vendor is named
        self.delete_vendor("607", "phodeo")
        got = self.reasons()
        self.assertEqual(got["612"], ("vendor_removed", "OHP"))
        self.assertEqual(got["611"], ("vendor_removed", "Kraftyz"))
        self.assertEqual(got["607"], ("vendor_removed", "Phodeo"))
        self.assertEqual(self.single("611"), ("vendor_removed", "Kraftyz"))

    def test_null_for_manual_unassigned_and_vendor_logins(self):
        self.put("603", {"assigned_to": "unassigned"})
        self.assertIsNone(self.reasons()["603"])
        self.assertIsNone(self.single("603"))
        ohp_items = self.spin_items("ohp")                                  # a vendor login: never present
        self.assertTrue(ohp_items)
        for item in ohp_items.values():
            self.assertIsNone(item["crm"]["unassigned_reason"])

    def test_spin_only(self):
        from app.services import lead_crm

        with Session(self.engine) as s:
            for source in ("whatsapp", "wedding", "wedding_planner", "koc_to_dhruva"):
                book = lead_crm.Book(s, source, ["x"])
                self.assertIsNone(book.unassigned_reason(lead_crm.LeadFacts("x"), []), source)
                self.assertNotIn("unassigned_reason", book.crm(lead_crm.LeadFacts("x", "Bangalore")), source)


# ── Admin API ──────────────────────────────────────────────────────────
class ApiTests(BranchRuleBase):
    def test_add_edit_end_list_and_log(self):
        with at(datetime(2026, 12, 1, tzinfo=timezone.utc)):
            first = self.call("POST", status=201, json={"branch_id": 2, "vendor_id": self.vendor_ids["phodeo"],
                                                         "from_beginning": True, "active_to": "2026-12-05T00:00"})
            self.assertEqual((first["branch_name"], first["vendor_name"], first["active_from"], first["active_to"],
                              first["status"]), ("HSR Layout", "Phodeo", None, "2026-12-05T00:00:00+05:30", "active"))
            second = self.call("POST", status=201, json={"branch_id": 2, "vendor_id": self.vendor_ids["ohp"],
                                                          "active_from": "2026-12-05T00:00"})
            self.assertEqual(second["status"], "upcoming")
            # One vendor per branch at any time
            self.call("POST", status=409, json={"branch_id": 2, "vendor_id": self.vendor_ids["rj"],
                                                 "active_from": "2026-12-20T00:00"})
            self.call("PATCH", f"/{first['id']}", status=409, json={"active_to": "2026-12-06T00:00"})
            self.call("POST", status=422, json={"branch_id": 99, "vendor_id": self.vendor_ids["rj"]})
            self.call("POST", status=422, json={"branch_id": 2, "vendor_id": 999})
            self.call("POST", status=422, json={"branch_id": 2, "vendor_id": self.vendor_ids["rj"],
                                                 "active_from": "2027-01-02T00:00", "active_to": "2027-01-01T00:00"})
            self.call("PATCH", f"/{second['id']}", status=422, json={"vendor_id": None})
            # Edit: RJ instead of OHP from 5 Dec
            edited = self.call("PATCH", f"/{second['id']}", json={"vendor_id": self.vendor_ids["rj"]})
            self.assertEqual(edited["vendor_name"], "RJ")
            self.assertEqual(self.assigned()["602"], [("RJ", "branch")])
            # End the upcoming rule: it never applies; leads from 5 Dec fall back (area rules: Phodeo)
            ended = self.call("POST", f"/{second['id']}/end")
            self.assertEqual((ended["status"], ended["active_to"]), ("ended", "2026-12-05T00:00:00+05:30"))
            self.call("POST", f"/{second['id']}/end", status=409)
            self.assertEqual(self.assigned()["602"], [("Phodeo", "branch")])
            listed = self.call("GET", params={"branch_id": 2})
            self.assertEqual([(r["vendor_name"], r["status"]) for r in listed], [("Phodeo", "active"), ("RJ", "ended")])
            self.assertEqual([r["vendor_name"] for r in self.call("GET", params={"status": "ended"})], ["RJ"])
            log = self.call("GET", url=f"{base.API}/assignment-rules/log", params={"kind": "branch_vendor"})
        self.assertEqual([(e["action"], e["branch_name"], e["vendor_name"]) for e in log["items"]],
                         [("ended", "HSR Layout", "RJ"), ("updated", "HSR Layout", "RJ"),
                          ("created", "HSR Layout", "OHP"), ("created", "HSR Layout", "Phodeo")])
        self.assertEqual(log["items"][1]["before"]["vendor_id"], self.vendor_ids["ohp"])
        overview = self.call("GET", url=f"{base.API}/assignment-rules")
        self.assertEqual(len(overview["branch_vendor_rules"]), 2)
        self.assertFalse(overview["fallback"]["branch_vendor_rules"])

    def test_who_may_do_what(self):
        self.seed_like_migration()
        rule_id = self.call("GET")[0]["id"]
        body = {"branch_id": 2, "vendor_id": self.vendor_ids["rj"], "active_from": "2030-01-01T00:00"}
        self.assertEqual(len(self.call("GET", who="viewer")), 5)                 # view-only: read
        self.call("GET", url=f"{base.API}/assignment-rules/log", who="viewer", params={"kind": "branch_vendor"})
        self.call("POST", who="viewer", status=403, json=body)
        self.call("PATCH", f"/{rule_id}", who="viewer", status=403, json={"active_to": None})
        self.call("POST", f"/{rule_id}/end", who="viewer", status=403)
        for who in ("phodeo", "kraftyz"):
            self.call("GET", who=who, status=403)
            self.call("POST", who=who, status=403, json=body)
        self.assertEqual(len(self.call("GET")), 5)


# ── The Branches page ──────────────────────────────────────────────────
class BranchesPageTests(BranchRuleBase):
    def patch_branch(self, branch_id, vendor, status=200):
        vendor_id = self.vendor_ids[vendor] if vendor else None
        return self.call("PATCH", url=f"{base.API}/branches/{branch_id}", status=status, json={"vendor_id": vendor_id})

    def test_shows_the_vendor_in_force_now_and_the_next_change(self):
        self.seed_like_migration()
        with at(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)):
            hsr = self.branch(2)
        self.assertEqual((hsr["vendor"]["name"], hsr["vendor_source"], hsr["vendor_since"]), ("Phodeo", "rule", None))
        self.assertEqual((hsr["next_vendor_change"]["vendor"]["name"], hsr["next_vendor_change"]["from"]),
                         ("OHP", "2026-12-05T00:00:00+05:30"))
        with at(datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)):
            hsr = self.branch(2)
        self.assertEqual((hsr["vendor"]["name"], hsr["vendor_since"], hsr["next_vendor_change"]),
                         ("OHP", "2026-12-05T00:00:00+05:30", None))

    def test_without_rules_a_change_keeps_earlier_leads(self):
        moment = datetime(2026, 12, 10, tzinfo=timezone.utc)
        with at(moment):
            out = self.patch_branch(2, "ohp")
        self.assertEqual((out["vendor"]["name"], out["vendor_source"]), ("OHP", "rule"))
        self.assertEqual(self.rules_of(2), [("phodeo", None, moment), ("ohp", moment, None)])   # area rules: Phodeo
        got = self.assigned()
        self.assertEqual((got["601"], got["602"], got["610"]),
                         ([("Phodeo", "branch")], [("Phodeo", "branch")], [("OHP", "branch")]))
        with Session(self.engine) as s:
            self.assertEqual(s.get(Branch, 2).vendor_id, self.vendor_ids["ohp"])          # the fallback follows
            log = s.exec(select(AssignmentRuleLog).where(AssignmentRuleLog.kind == "branch_vendor")).all()
        self.assertEqual([(e.action, e.after["from_branches_page"]) for e in log], [("created", True)] * 2)

    def test_with_rules_the_rule_in_force_ends_now(self):
        self.seed_like_migration()
        moment = datetime(2026, 12, 10, tzinfo=timezone.utc)
        with at(moment):
            self.patch_branch(2, "phodeo")
        self.assertEqual(self.rules_of(2), [("phodeo", None, CUT), ("ohp", CUT, moment), ("phodeo", moment, None)])
        got = self.assigned()
        self.assertEqual((got["601"], got["602"], got["610"]),
                         ([("Phodeo", "branch")], [("OHP", "branch")], [("Phodeo", "branch")]))

    def test_a_change_before_an_upcoming_rule_lasts_until_it(self):
        self.seed_like_migration()
        moment = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
        with at(moment):
            out = self.patch_branch(2, "rj")
        self.assertEqual((out["vendor"]["name"], out["next_vendor_change"]["vendor"]["name"]), ("RJ", "OHP"))
        self.assertEqual(self.rules_of(2), [("phodeo", None, moment), ("rj", moment, CUT), ("ohp", CUT, None)])
        got = self.assigned()
        self.assertEqual((got["601"], got["602"]), ([("RJ", "branch")], [("OHP", "branch")]))

    def test_automatic_and_unchanged(self):
        self.seed_like_migration()
        moment = datetime(2026, 12, 10, tzinfo=timezone.utc)
        with at(moment):
            self.patch_branch(2, "ohp")                                           # the same vendor: nothing
            self.assertEqual(self.rules_of(2), [("phodeo", None, CUT), ("ohp", CUT, None)])
            out = self.patch_branch(2, None)                                      # automatic from now
        self.assertEqual(self.rules_of(2), [("phodeo", None, CUT), ("ohp", CUT, moment)])
        self.assertEqual((out["vendor"], out["auto_vendor"]["name"]), (None, "Phodeo"))
        got = self.assigned()
        self.assertEqual((got["602"], got["610"]), ([("OHP", "branch")], [("Phodeo", "branch")]))

    def test_without_rules_the_same_vendor_adds_no_rule(self):
        out = self.patch_branch(2, "phodeo")                                      # area rules give Phodeo already
        self.assertEqual(self.rules_of(2), [])
        self.assertEqual((out["vendor"]["name"], out["vendor_source"]), ("Phodeo", "branch"))
        self.patch_branch(2, None)                                                # back to automatic: no rule
        self.assertEqual(self.rules_of(2), [])

    def test_an_inactive_vendor_is_refused(self):
        with Session(self.engine) as s:
            rj = s.get(base.Vendor, self.vendor_ids["rj"])
            rj.is_active = False
            s.add(rj)
            s.commit()
        self.patch_branch(2, "rj", status=422)
        self.assertEqual(self.rules_of(2), [])


if __name__ == "__main__":
    unittest.main()
