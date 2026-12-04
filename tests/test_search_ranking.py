"""Search in every lead list: any case, partial, on name, phone (digits, with or without +91 / spaces),
email and city; while searching, results are ranked: the name starts with the text, then a word in the
name starts with it, then the name contains it, then any other match; newest first within a rank.

Each list gets the same people (newest last in this list, so ranking visibly beats date):
  Nitesh mahawar   phone 95842 21234                      (oldest)
  Nitesh Kumar     name starts with "ni" / "nitesh"
  Amit Nitesh      a word starts with it
  Vinitesh Rao     the name contains it
  Bob              matches only by email / city / venue   (newest)
  Zed              never matches
"""
import csv
import io
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from sqlalchemy import BigInteger, Column, MetaData, String, Table, Text, cast, select
from sqlalchemy.dialects import postgresql
from sqlmodel import Session

import tests.test_crm_leads_api as base

from app.api.v1.endpoints import spin_leads as spin_ep
from app.core import response_cache
from app.models.crm_spin_lead import CrmSpinLead
from app.models.dhruva import DhruvaLead, DhruvaPhone
from app.models.koc_dhruva_lead import KocDhruvaLead
from app.models.vendor_to_koc import VendorToKocLead
from app.models.wedding_lead import WeddingLead
from app.models.wedding_plan import WeddingPlan
from app.models.whatsapp_lead import WhatsAppLead
from app.services import lead_filters

API = base.API
T0 = datetime(2026, 11, 22, 6, 0, tzinfo=timezone.utc)          # after the spin cut-off
PHONE = "9584221234"

# (name, phone, email, city / venue, minutes after T0)
PEOPLE = [
    ("Nitesh mahawar", PHONE, "nm@example.com", "Bangalore", 0),
    ("Nitesh Kumar", "9811100002", "nk@example.com", "Bangalore", 10),
    ("Amit Nitesh", "9811100003", "an@example.com", "Bangalore", 20),
    ("Vinitesh Rao", "9811100004", "vr@example.com", "Bangalore", 30),
    ("Bob", "9811100005", "nitesh.b@example.com", "Mysore", 40),
    ("Zed", "9811100006", "z@example.com", "Bangalore", 50),
]
RANKED_NI = ["Nitesh Kumar", "Nitesh mahawar", "Amit Nitesh", "Vinitesh Rao", "Bob"]


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


class HelperTests(unittest.TestCase):
    def test_phone_term(self):
        for text in ("958422", "+91 95842 2", "+91-95842-2", "0091 958422", "(958) 422"):
            self.assertEqual(lead_filters.phone_term(text), "958422", text)
        self.assertEqual(lead_filters.phone_term("95842 21234"), PHONE)
        self.assertEqual(lead_filters.phone_term("919584221234"), PHONE)
        self.assertEqual(lead_filters.phone_term("09584221234"), PHONE)
        for text in ("ni", "NITESH", "KOC-QP6J5A", "98", "Nitesh 9584", ""):
            self.assertIsNone(lead_filters.phone_term(text), text)
        self.assertTrue(lead_filters.phone_matches("919584221234", "+91 95842 21234"))
        self.assertFalse(lead_filters.phone_matches("9811100002", "958422"))

    def test_name_rank(self):
        for text in ("ni", "NITESH", " nitesh "):
            self.assertEqual([lead_filters.name_rank(n, text) for n, *_ in PEOPLE], [0, 0, 1, 2, 3, 3], text)
        self.assertEqual(lead_filters.name_rank(None, "ni"), 3)

    def test_workflow_sql_builds_for_postgresql(self):
        table = Table("spin_lead", MetaData(), Column("id", BigInteger, primary_key=True), Column("name", String),
                      Column("phone", String), Column("branch_id", BigInteger))
        cond = spin_ep._search_condition(table, [cast(table.c.name, Text)], "+91 95842", cast(table.c.branch_id, Text),
                                         ["10"])
        rank = lead_filters.name_rank_expr(cast(table.c.name, Text), "50%_ni")
        sql = str(select(table.c.id, rank).where(cond).compile(dialect=postgresql.dialect(),
                                                                compile_kwargs={"literal_binds": True}))
        sql = sql.replace("%%", "%")                  # pyformat doubles % in the rendered text
        self.assertIn("regexp_replace(CAST(spin_lead.phone AS TEXT), '[^0-9]', '', 'g') LIKE '%95842%'", sql)
        self.assertIn("CAST(spin_lead.branch_id AS TEXT) IN ('10')", sql)
        self.assertIn("lower(coalesce(CAST(spin_lead.name AS TEXT), '')) LIKE '50\\%\\_ni%'", sql)


class SearchBase(base.ApiTestBase, unittest.TestCase):
    url: str
    name_key = "name"

    def get_list(self, search=None, **params) -> list[dict]:
        if search is not None:
            params["search"] = search
        resp = self.client.get(f"{API}{self.url}", params={"page_size": 100, **params})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["items"]

    def names(self, search=None, **params) -> list[str]:
        return [i[self.name_key] for i in self.get_list(search, **params)]

    def check_common(self, phone_ok=True, other=("nitesh", "Bob")):
        self.assertEqual(self.names("ni"), RANKED_NI)
        self.assertEqual(self.names("NITESH"), RANKED_NI)
        self.assertEqual(self.names("nitesh mah"), ["Nitesh mahawar"])
        self.assertEqual(self.names("zzz"), [])
        if phone_ok:
            for text in ("958422", "+91 95842 21234", "95842-21234", "919584221234"):
                self.assertEqual(self.names(text), ["Nitesh mahawar"], text)
        if other:
            self.assertIn(other[1], self.names(other[0]))


# ── Wedding, wedding planner, whatsapp (sheet lists) ───────────────────
class WeddingSearchTests(SearchBase):
    url = "/wedding-leads"

    def setUp(self):
        super().setUp()
        with Session(self.engine) as s:
            for n, (name, phone, email, city, m) in enumerate(PEOPLE):
                s.add(WeddingLead(sheet_key=f"w{n}", row_hash="x", name=name, phone=f"91{phone}", email=email,
                                  city=city, submitted_at=at(m), first_seen_at=at(m), updated_at=at(m)))
            s.commit()

    def test_search_and_ranking(self):
        self.check_common()
        self.assertEqual(self.names("mysore"), ["Bob"])                                       # city
        self.assertEqual(self.names("NM@EXAMPLE"), ["Nitesh mahawar"])                        # email
        self.assertEqual(self.names("ni", sort="name", order="asc"), RANKED_NI)               # ranking wins
        self.assertEqual(self.names(sort="name", order="asc"),                                # no search: the sort
                         sorted(p[0] for p in PEOPLE))

    def test_export_follows_the_ranking(self):
        resp = self.client.get(f"{API}/crm-leads/wedding/export", params={"format": "csv", "search": "ni"})
        self.assertEqual(resp.status_code, 200, resp.text)
        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
        col = rows[0].index("Lead")
        self.assertEqual([r[col] for r in rows[1:]], RANKED_NI)


class PlannerSearchTests(SearchBase):
    url = "/wedding-plans"

    def setUp(self):
        super().setUp()
        with Session(self.engine) as s:
            for n, (name, phone, email, city, m) in enumerate(PEOPLE):
                s.add(WeddingPlan(plan_id=f"KOC-{n}", row_hash="x", name=name, phone=f"91{phone}", email=email,
                                  city=city, updated_in_sheet_at=at(m), first_seen_at=at(m), updated_at=at(m)))
            s.commit()

    def test_search_and_ranking(self):
        self.check_common()
        self.assertEqual(self.names("mysore"), ["Bob"])
        self.assertEqual(self.names("koc-2"), ["Amit Nitesh"])                                 # plan id kept


class WhatsAppSearchTests(SearchBase):
    url = "/whatsapp-leads"
    name_key = "phone"

    def setUp(self):
        super().setUp()
        with Session(self.engine) as s:
            for n, (_name, phone, *_rest, m) in enumerate(PEOPLE):
                s.add(WhatsAppLead(sheet_key=f"wa{n}", row_hash="x", phone=f"91{phone}", country="India",
                                   submitted_at=at(m), first_seen_at=at(m), updated_at=at(m)))
            s.add(WhatsAppLead(sheet_key="wa-x", row_hash="x", phone="97195842299", country="UAE",
                               submitted_at=at(60), first_seen_at=at(60), updated_at=at(60)))
            s.commit()

    def test_phone_search_newest_first(self):
        self.assertEqual(self.names("958422"), ["97195842299", f"91{PHONE}"])                # newest first
        self.assertEqual(self.names("+91 95842 21234"), [f"91{PHONE}"])
        self.assertEqual(self.names("uae"), ["97195842299"])
        self.assertEqual(len(self.names("india")), 6)
        self.assertEqual(self.names("65"), [])                       # too few digits: no phone match


# ── Vendor -> KOC, Dhruva ──────────────────────────────────────────────
class VendorToKocSearchTests(SearchBase):
    url = "/vendor-to-koc/leads"

    def setUp(self):
        super().setUp()
        with Session(self.engine) as s:
            for name, phone, _email, city, m in PEOPLE:
                s.add(VendorToKocLead(vendor_id=self.vendor_ids["rj"], name=name, phone=phone,
                                      city="Nitesh Nagar" if name == "Bob" else city, source="manual",
                                      created_by=self.admin.id, created_at=at(m), updated_at=at(m)))
            s.commit()

    def test_search_and_ranking(self):
        self.check_common()
        self.assertEqual(self.names("ni", sort="name", order="asc"), RANKED_NI)


class DhruvaSearchTests(SearchBase):
    url = "/dhruva/leads"

    def setUp(self):
        super().setUp()
        with Session(self.engine) as s:
            for name, phone, _email, _city, m in PEOPLE:
                lead = DhruvaLead(name=name, venue="Nitesh Hall" if name == "Bob" else "Palace", source="manual",
                                  created_by=self.admin.id, created_at=at(m), updated_at=at(m))
                s.add(lead)
                s.flush()
                s.add(DhruvaPhone(lead_id=lead.id, phone=phone, phone_e164=f"+91{phone}"))
            s.commit()

    def test_search_and_ranking(self):
        self.check_common()


# ── Spin (workflow + CRM leads) and KOC -> Dhruva ──────────────────────
def workflow_row(lead_id, name, phone, minutes, branch_id=1):
    return {"id": lead_id, "name": name, "phone": phone, "created_at": at(minutes).replace(tzinfo=None).isoformat(),
            "branch_id": branch_id, "additional_details.pincode": "560018",
            "additional_details.occasionDate": "2026-12-20", "additional_details.estimatedBudgetPerCard": "10-20"}


class SpinSearchTests(SearchBase):
    """Workflow: Nitesh Kumar, Amit Nitesh, Zed. CRM: Nitesh mahawar, Vinitesh Rao, Bob (branch 10, Mysore)."""
    url = "/spin-leads"

    def setUp(self):
        super().setUp()
        people = {p[0]: p for p in PEOPLE}
        rows = [workflow_row(201 + i, name, people[name][1], people[name][4])
                for i, name in enumerate(("Nitesh Kumar", "Amit Nitesh", "Zed"))]
        self.rows = mock.patch.object(base, "WORKFLOW_ROWS", rows)
        self.rows.start()
        with Session(self.engine) as s:
            for name in ("Nitesh mahawar", "Vinitesh Rao", "Bob"):
                _, phone, email, _city, m = people[name]
                s.add(CrmSpinLead(origin="added", name=name, phone=phone, phone_e164=f"+91{phone}", email=email,
                                  branch_id=10 if name == "Bob" else 4, created_at=at(m), updated_at=at(m)))
            s.commit()
        response_cache.clear()

    def tearDown(self):
        self.rows.stop()
        super().tearDown()

    def test_search_ranks_workflow_and_crm_leads_together(self):
        self.check_common()
        self.assertEqual(self.names("mysore"), ["Bob"])                                       # branch city
        self.assertEqual(self.names("ni", sort="name", order="desc"), RANKED_NI)
        # Paging runs over the ranked list
        self.assertEqual([i["name"] for i in self.get_list("ni", page=2, page_size=10)], [])
        with Session(self.engine) as s:                                                 # rows [2, 4)
            page = spin_ep.merged_page(s, 2, 2, "ni", None, "asc", None, {}, use_cache=False)
        self.assertEqual([i["name"] for i in page["items"]], ["Amit Nitesh", "Vinitesh Rao"])
        self.assertEqual(page["total"], 5)
        stats = self.client.get(f"{API}/spin-leads/stats", params={"search": "ni"}).json()
        self.assertEqual(stats["total"], 5)

    def test_no_search_newest_first_over_crm_and_workflow_leads(self):
        self.assertEqual(self.names(), ["Zed", "Bob", "Vinitesh Rao", "Amit Nitesh", "Nitesh Kumar", "Nitesh mahawar"])

    def test_export_follows_the_ranking(self):
        resp = self.client.get(f"{API}/crm-leads/spin/export", params={"format": "csv", "search": "ni"})
        self.assertEqual(resp.status_code, 200, resp.text)
        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
        col = rows[0].index("Lead")
        self.assertEqual([r[col] for r in rows[1:]], RANKED_NI)


class KocToDhruvaSearchTests(SearchBase):
    url = "/koc-to-dhruva/leads"

    def setUp(self):
        super().setUp()
        with Session(self.engine) as s:
            for name, phone, email, _city, m in PEOPLE:
                s.add(KocDhruvaLead(origin="added", name=name, phone=phone, phone_e164=f"+91{phone}", email=email,
                                    created_at=at(m), updated_at=at(m)))
            s.commit()
        response_cache.clear()

    def test_search_and_ranking(self):
        self.check_common()


if __name__ == "__main__":
    unittest.main()
