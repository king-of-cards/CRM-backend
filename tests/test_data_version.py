"""Caches kept until the data changes (app/core/data_version.py, response_cache.get_versioned): any
insert, delete or change made outside the app (a script, another process, manual SQL; nothing clears
the cache) shows on the next GET, and unchanged data is reused."""
import unittest
from unittest import mock

from sqlalchemy import text
from sqlmodel import Session

from tests.test_spin_service_rule import ServiceRuleBase

from app.core import data_version, response_cache
from app.models.lead_assignment import LeadAssignment
from tests.test_crm_leads_api import NOW


class VersionTests(ServiceRuleBase):
    def version(self, *tables):
        with Session(self.engine) as s:
            return data_version.version(s, tables)

    def test_any_change_changes_the_version(self):
        before = self.version(data_version.LEAD_META, data_version.ASSIGNMENTS)
        self.assertEqual(before, self.version(data_version.LEAD_META, data_version.ASSIGNMENTS))   # stable
        with Session(self.engine) as s:
            s.add(LeadAssignment(source="spin", lead_key="502", vendor_id=self.vendor_ids["rj"], state="added",
                                 updated_at=NOW))
            s.commit()
        inserted = self.version(data_version.LEAD_META, data_version.ASSIGNMENTS)
        self.assertNotEqual(before, inserted)
        with Session(self.engine) as s:                                  # updated_at untouched
            s.execute(text("UPDATE crm_lead_assignments SET state = 'removed' WHERE lead_key = '502'"))
            s.commit()
        changed = self.version(data_version.LEAD_META, data_version.ASSIGNMENTS)
        self.assertNotEqual(inserted, changed)
        with Session(self.engine) as s:
            s.execute(text("DELETE FROM crm_lead_assignments WHERE lead_key = '502'"))
            s.commit()
        self.assertEqual(before, self.version(data_version.LEAD_META, data_version.ASSIGNMENTS))   # same rows again
        # Another table's change doesn't change this version
        with Session(self.engine) as s:
            s.execute(text("UPDATE crm_vendors SET coverage = 'x'"))
            s.commit()
        self.assertEqual(before, self.version(data_version.LEAD_META, data_version.ASSIGNMENTS))

    def test_a_vendors_update_on_its_copy_keeps_the_assignment_version(self):
        from app.models.lead_meta import LeadMeta

        access = data_version.SOURCE_TABLES["spin"]
        before_access, before_meta = self.version(*access), self.version(data_version.LEAD_META)
        with Session(self.engine) as s:                                  # Phodeo's own copy: an Update
            s.add(LeadMeta(source="spin", lead_key="501", copy_vendor_id=self.vendor_ids["phodeo"],
                           update_status="interested", updated_at=NOW))
            s.commit()
        self.assertEqual(before_access, self.version(*access))           # vendor map kept
        self.assertNotEqual(before_meta, self.version(data_version.LEAD_META))
        with Session(self.engine) as s:                                  # the vendor-less row: Unassigned
            s.add(LeadMeta(source="spin", lead_key="501", copy_vendor_id=0, auto_assign=False, updated_at=NOW))
            s.commit()
        self.assertNotEqual(before_access, self.version(*access))
        self.assertEqual(self.assigned()["501"], [])

    def test_unreadable_version_is_never_reused(self):
        with mock.patch.object(data_version, "_crm_signatures", lambda db: None):
            a, b = self.version(data_version.LEAD_META), self.version(data_version.LEAD_META)
        self.assertNotEqual(a, b)


class GetVersionedTests(unittest.TestCase):
    def tearDown(self):
        response_cache.clear()

    def test_reused_until_the_version_changes_or_too_old(self):
        builds, version = [], ["v1"]
        get = lambda **kw: response_cache.get_versioned(("t", "k"), lambda: version[0],  # noqa: E731
                                                        lambda: builds.append(1) or len(builds), **kw)
        self.assertEqual((get(), get()), (1, 1))
        version[0] = "v2"
        self.assertEqual((get(), get()), (2, 2))
        self.assertEqual(get(max_age=0), 3)                     # older than max_age: built again
        response_cache.clear("t")                               # the app's clears: the version decides
        self.assertEqual(get(), 3)
        response_cache.clear("t", versioned=True)               # forced (e.g. the overview's refresh)
        self.assertEqual(get(), 4)
        response_cache.clear()                                  # everything
        self.assertEqual(get(), 5)


class OutsideWritesTests(ServiceRuleBase):
    """Fixture (tests/test_spin_service_rule): 502 "Not Interested" at Phodeo's branch -> nobody."""

    def test_a_change_made_outside_the_app_shows_on_the_next_get(self):
        self.assertNotIn("502", self.spin_items("phodeo"))
        self.assertEqual(self.get("/spin-leads/stats", "phodeo")["total"], 1)
        # Another process assigns 502 to Phodeo by hand: nothing clears this process's caches
        with Session(self.engine) as s:
            s.add(LeadAssignment(source="spin", lead_key="502", vendor_id=self.vendor_ids["phodeo"],
                                 state="added", updated_at=NOW))
            s.commit()
        self.assertIn("502", self.spin_items("phodeo"))
        self.assertEqual(self.get("/spin-leads/stats", "phodeo")["total"], 2)
        # Manual SQL that doesn't touch updated_at: a vendor deactivated
        with Session(self.engine) as s:
            s.execute(text("UPDATE crm_vendors SET is_active = 0 WHERE name = 'OHP'"))
            s.commit()
        self.assertEqual(self.assigned()["505"], [])                          # OHP's branch lead: nobody now

    def test_unchanged_data_is_reused(self):
        self.spin_items("phodeo")
        from app.services import lead_crm

        with mock.patch.object(lead_crm, "vendor_sets", side_effect=AssertionError("rebuilt")):
            self.spin_items("phodeo")                                         # the access map is reused


if __name__ == "__main__":
    unittest.main()


class ReuseAndConnectionTests(unittest.TestCase):
    def tearDown(self):
        response_cache.clear()

    def test_version_reused_for_a_few_seconds_and_reset_by_the_apps_changes(self):
        from app.core.config import settings

        reads = []
        with mock.patch.object(settings, "DATA_VERSION_REUSE_SECONDS", 3), \
                mock.patch.object(data_version, "_crm_signatures", lambda db: reads.append(1) or {"t": len(reads)}):
            self.assertEqual(data_version._reused("crm", lambda: data_version._crm_signatures(None)), {"t": 1})
            self.assertEqual(data_version._reused("crm", lambda: data_version._crm_signatures(None)), {"t": 1})
            response_cache.clear("access")                       # what the app's writes do
            self.assertEqual(data_version._reused("crm", lambda: data_version._crm_signatures(None)), {"t": 2})
        with mock.patch.object(settings, "DATA_VERSION_REUSE_SECONDS", 0):
            data_version._reused("crm", lambda: {"t": 3})
            self.assertEqual(data_version._reused("crm", lambda: {"t": 4}), {"t": 4})

    def test_one_workflow_connection_per_get_request(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sqlalchemy import create_engine
        from sqlalchemy.pool import StaticPool

        from app.core import request_memo
        from app.db import session as session_module

        fake = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        opened = []
        from sqlalchemy import event

        event.listen(fake, "checkout", lambda *a: opened.append(1))
        app = FastAPI()
        app.add_middleware(request_memo.RequestMemoMiddleware)

        @app.get("/q")
        def q():
            ids = []
            for _ in range(3):
                with session_module.read_connection() as conn:
                    ids.append(id(conn))
                    conn.execute(text("SELECT 1"))
            try:
                with session_module.read_connection() as conn:
                    conn.execute(text("SELECT * FROM no_such_table"))
            except Exception:  # noqa: BLE001
                pass
            with session_module.read_connection() as conn:          # still usable after an error
                value = conn.execute(text("SELECT 2")).scalar()
            return {"same": len(set(ids)) == 1, "value": value}

        with mock.patch.object(session_module, "read_engine", fake):
            body = TestClient(app).get("/q").json()
            self.assertEqual(body, {"same": True, "value": 2})
            self.assertEqual(len(opened), 1)                         # one checkout for the whole request
            with session_module.read_connection() as conn:           # outside a request: its own connection
                conn.execute(text("SELECT 1"))
            self.assertEqual(len(opened), 2)
