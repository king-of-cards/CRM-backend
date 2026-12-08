"""The newest leads show first in every list (default order, no filters, no search).

Spin and KOC -> Dhruva used to put every CRM / uploaded lead before the workflow leads, so with
the 1,760 imported history leads the newest workflow lead was on page 177. Now both are sorted
together: no sort = newest first; any sort applies to CRM and workflow leads alike, and paging
runs over the combined list. KOC -> Dhruva also accepts sort=received (its "Oldest first").

International and Wedding leads whose sheet timestamp is blank sort, filter and count by when the
CRM first saw them (lead_filters.received_at) instead of falling to the end.
"""
import csv
import io
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from sqlmodel import Session

import tests.test_crm_leads_api as base

from app.core import response_cache
from app.models.crm_spin_lead import CrmSpinLead
from app.models.koc_dhruva_lead import KocDhruvaLead
from app.models.wedding_lead import WeddingLead
from app.models.whatsapp_lead import WhatsAppLead
from app.services import periods

API = base.API
T0 = datetime(2026, 11, 22, 6, 0, tzinfo=timezone.utc)          # after the spin cut-off
OLD = datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc)            # the imported history


def workflow_row(lead_id, minutes, budget="10-20"):
    return {"id": lead_id, "name": f"Workflow {lead_id}", "phone": f"98770{lead_id:05d}",
            "created_at": (T0 + timedelta(minutes=minutes)).replace(tzinfo=None).isoformat(), "branch_id": 1,
            "additional_details.pincode": "560018", "additional_details.occasionDate": "2026-12-20",
            "additional_details.estimatedBudgetPerCard": budget}


class ListBase(base.ApiTestBase, unittest.TestCase):
    url: str
    key = "id"

    def keys(self, **params) -> list[str]:
        resp = self.client.get(f"{API}{self.url}", params={"page_size": 10, **params})
        self.assertEqual(resp.status_code, 200, resp.text)
        return [str(i[self.key]) for i in resp.json()["items"]]

    def every_page(self, pages, **params) -> list[str]:
        return [k for p in range(1, pages + 1) for k in self.keys(page=p, **params)]


class SpinNewestFirstTests(ListBase):
    """30 imported history leads (June) and 3 workflow leads (22 Nov): the workflow ones are newest."""
    url = "/spin-leads"

    def setUp(self):
        super().setUp()
        self.rows = mock.patch.object(base, "WORKFLOW_ROWS", [workflow_row(301 + i, 10 * i) for i in range(3)])
        self.rows.start()
        self.addCleanup(self.rows.stop)
        with Session(self.engine) as s:
            for n in range(30):
                at = OLD + timedelta(days=n)
                s.add(CrmSpinLead(origin="imported", name=f"History {n}", phone=f"98880{n:05d}",
                                  phone_e164=f"+9198880{n:05d}", branch_id=4, created_at=at, updated_at=at))
            s.commit()
            self.crm = {lead.name: lead.lead_key for lead in s.exec(base.select(CrmSpinLead))}
        response_cache.clear()

    def newest_history(self, n):
        return [self.crm[f"History {i}"] for i in range(29, 29 - n, -1)]

    def test_newest_first_by_default_and_with_created_desc(self):
        expected = ["303", "302", "301"] + self.newest_history(7)
        self.assertEqual(self.keys(), expected)                                   # no sort
        self.assertEqual(self.keys(sort="created_at", order="desc"), expected)    # the screen's "Newest first"
        self.assertEqual(self.keys(order="asc"), expected)                        # no sort: order is ignored

    def test_any_sort_applies_to_both_and_paging_covers_everything(self):
        oldest = self.keys(sort="created_at", order="asc")
        self.assertEqual(oldest, [self.crm[f"History {i}"] for i in range(10)])
        everything = self.every_page(4)
        self.assertEqual(len(everything), 33)
        self.assertEqual(len(set(everything)), 33)                                # nothing twice, nothing missing
        self.assertEqual(everything[:3], ["303", "302", "301"])
        self.assertEqual(self.every_page(4, sort="created_at", order="asc")[-3:], ["301", "302", "303"])
        stats = self.client.get(f"{API}/spin-leads/stats").json()
        self.assertEqual(stats["total"], 33)

    def test_a_vendor_sees_its_newest_leads_first(self):
        rj, ohp = self.vendor_ids["rj"], self.vendor_ids["ohp"]
        for key, vendor in [("302", rj), ("303", ohp), ("301", ohp)] + [(k, rj) for k in self.newest_history(12)]:
            resp = self.client.put(f"{API}/leads/spin/{key}/crm", json={"vendor_ids": [vendor]})
            self.assertEqual(resp.status_code, 200, resp.text)
        response_cache.clear()
        with self.logged_in("rj"):
            self.assertEqual(self.keys(sort="created_at", order="desc"), ["302"] + self.newest_history(9))
            self.assertEqual(self.keys(), ["302"] + self.newest_history(9))

    def test_the_export_is_newest_first(self):
        resp = self.client.get(f"{API}/crm-leads/spin/export", params={"format": "csv"})
        self.assertEqual(resp.status_code, 200, resp.text)
        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
        col = rows[0].index("Lead")
        self.assertEqual([r[col] for r in rows[1:4]], ["Workflow 303", "Workflow 302", "Workflow 301"])


class KocToDhruvaNewestFirstTests(ListBase):
    """20 uploaded leads (June) and 2 workflow leads that meet the rule (22 Nov)."""
    url = "/koc-to-dhruva/leads"
    key = "lead_key"

    def setUp(self):
        super().setUp()
        self.rows = mock.patch.object(base, "WORKFLOW_ROWS", [workflow_row(401 + i, 10 * i, "70-100") for i in range(2)])
        self.rows.start()
        self.addCleanup(self.rows.stop)
        with Session(self.engine) as s:
            for n in range(20):
                at = OLD + timedelta(days=n)
                s.add(KocDhruvaLead(origin="imported", name=f"Upload {n}", phone=f"98990{n:05d}",
                                    phone_e164=f"+9198990{n:05d}", created_at=at, updated_at=at))
            s.commit()
            self.kd = [lead.lead_key for lead in sorted(s.exec(base.select(KocDhruvaLead)), key=lambda r: r.id)]
        response_cache.clear()

    def test_newest_first_and_the_received_sort(self):
        newest = ["402", "401"] + self.kd[::-1][:8]
        self.assertEqual(self.keys(), newest)                                     # the screen's "Newest first"
        self.assertEqual(self.keys(sort="received", order="desc"), newest)
        self.assertEqual(self.keys(sort="received", order="asc"), self.kd[:10])   # "Oldest first": was 400
        self.assertEqual(self.every_page(3, sort="received", order="asc")[-2:], ["401", "402"])
        export = self.client.get(f"{API}/koc-to-dhruva/leads/export", params={"format": "csv", "sort": "received",
                                                                             "order": "asc"})
        self.assertEqual(export.status_code, 200, export.text)


class SheetTimestampTests(ListBase):
    """A lead whose sheet timestamp is blank arrived when the CRM first saw it (now): it is the newest."""
    key = "lead_key"

    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        with Session(self.engine) as s:
            for n in range(12):
                at = self.now - timedelta(days=20 + n)
                s.add(WhatsAppLead(sheet_key=f"wa{n}", row_hash="x", phone=f"91981110{n:04d}", country="India",
                                   submitted_at=at, first_seen_at=at, updated_at=at))
                s.add(WeddingLead(sheet_key=f"wd{n}", row_hash="x", name=f"W{n}", phone=f"91982220{n:04d}",
                                  submitted_at=at, first_seen_at=at, updated_at=at))
            # Blank timestamp, first seen an hour ago
            seen = self.now - timedelta(hours=1)
            s.add(WhatsAppLead(sheet_key="wa-blank", row_hash="x", phone="919811199999", country="India",
                               submitted_at=None, first_seen_at=seen, updated_at=seen))
            s.add(WeddingLead(sheet_key="wd-blank", row_hash="x", name="Blank", phone="919822299999",
                              submitted_at=None, first_seen_at=seen, updated_at=seen))
            s.commit()

    def test_blank_timestamp_counts_from_first_seen(self):
        today = periods.today_ist().isoformat()
        for url, blank, other in (("/whatsapp-leads", "wa-blank", "wa0"), ("/wedding-leads", "wd-blank", "wd0")):
            self.url = url
            self.assertEqual(self.keys()[:2], [blank, other], url)                       # newest first
            self.assertEqual(self.keys(sort="submitted_at", order="asc", page_size=25)[-1], blank, url)
            self.assertEqual(self.keys(date_from=today, date_to=today), [blank], url)   # period filter
            stats = self.client.get(f"{API}{url}/stats").json()
            self.assertEqual(stats["last_7_days"], 1, url)
            overview = self.client.get(f"{API}/analytics/overview", params={"date_from": today, "date_to": today})
            source = "whatsapp" if url == "/whatsapp-leads" else "wedding"
            self.assertEqual(overview.json()["new_in_period"][source], 1, url)        # the dashboard too


if __name__ == "__main__":
    unittest.main()
