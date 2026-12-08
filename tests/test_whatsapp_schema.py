"""The WhatsApp message log with old and new rows, and the alert tables still in an older shape (their
migration not run): a 503 naming the migration instead of a 500, GET /status still answering, and the
scan still starting store visit alerts. In-memory SQLite only. Run:

    python -m unittest tests.test_whatsapp_schema -v
"""
import unittest
from datetime import timedelta

from sqlalchemy import text
from sqlmodel import Session, select

from tests.test_vendor_alerts import WA, VendorAlertBase

from app.core import schema_check
from app.models.whatsapp_alert import MessageKind, StoreVisitAlert, VendorAlertBaseline, WhatsAppMessage
from app.services import shared_lead_alerts as sla
from app.services import whatsapp_alerts


class MessageLogTests(VendorAlertBase):
    """Rows as production has them: before December (kinds vendor_lead / vendor_bulk, to admins, no
    lead_key, never a delivery update) and the new kinds, to admins and to vendors."""

    def setUp(self):
        super().setUp()
        now = whatsapp_alerts.utcnow()
        phodeo, ohp = self.vendor_ids["phodeo"], self.vendor_ids["ohp"]
        rows = [
            # (kind, recipient_type, status, vendor_id, lead_key, delivery_status, sent)
            (MessageKind.VENDOR_LEAD, "admin", "failed", phodeo, None, None, False),     # 27 Nov, old
            (MessageKind.VENDOR_BULK, "admin", "sent", phodeo, None, None, True),        # old
            (MessageKind.VENDOR_LEAD, "admin", "sent", ohp, None, "delivered", True),    # old
            (MessageKind.UPLOAD_SUMMARY, "admin", "sent", ohp, None, "read", True),
            (MessageKind.STORE_VISIT, "vendor", "pending", phodeo, "v-9", None, False),
            (MessageKind.VENDOR_ASSIGNED, "vendor", "sent", ohp, "4306", None, True),
            (MessageKind.VENDOR_ASSIGNED_BULK, "vendor", "sending", ohp, None, None, False),
            (MessageKind.TEST, "admin", "sent", None, None, None, True),
        ]
        with Session(self.engine) as s:
            for i, (kind, rtype, status, vendor_id, lead_key, delivery, sent) in enumerate(rows):
                at = now - timedelta(days=10 - i)
                s.add(WhatsAppMessage(kind=kind, recipient_type=rtype, recipient_name="Owner", to_phone="+919900000001",
                                      template_id="tpl", language="en", parameters=["a", "b"], source="vendor_to_koc",
                                      vendor_id=vendor_id, lead_key=lead_key, status=status, next_attempt_at=at,
                                      created_at=at, updated_at=at, sent_at=at if sent else None,
                                      delivery_status=delivery))
            s.commit()

    def log(self, **params) -> dict:
        resp = self.api("get", "/messages", params={"page_size": 50, **params})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def kinds(self, **params) -> list[str]:
        return [m["kind"] for m in self.log(**params)["items"]]

    def test_every_row_newest_first(self):
        log = self.log()
        self.assertEqual(log["total"], 8)
        self.assertEqual([m["kind"] for m in log["items"]][-3:], ["vendor_lead", "vendor_bulk", "vendor_lead"])
        old = log["items"][-1]
        self.assertEqual((old["recipient_type"], old["lead_key"], old["display_status"], old["sent_at"]),
                         ("admin", None, "failed", None))
        self.assertEqual(log["items"][-3]["display_status"], "delivered")

    def test_every_filter(self):
        phodeo, ohp = self.vendor_ids["phodeo"], self.vendor_ids["ohp"]
        self.assertEqual(self.kinds(status="failed"), ["vendor_lead"])
        self.assertEqual(self.kinds(status="pending"), ["store_visit"])
        self.assertEqual(self.kinds(status="sending"), ["vendor_assigned_bulk"])
        self.assertEqual(len(self.kinds(status="sent")), 5)
        self.assertEqual(self.kinds(recipient_type="vendor"), ["vendor_assigned_bulk", "vendor_assigned", "store_visit"])
        self.assertEqual(len(self.kinds(recipient_type="admin")), 5)                  # old rows are admin
        self.assertEqual(self.kinds(vendor_id=phodeo), ["store_visit", "vendor_bulk", "vendor_lead"])
        self.assertEqual(len(self.kinds(vendor_id=ohp)), 4)
        for kind, n in (("vendor_lead", 2), ("vendor_bulk", 1), ("upload_summary", 1), ("store_visit", 1),
                        ("vendor_assigned", 1), ("vendor_assigned_bulk", 1), ("test", 1)):
            self.assertEqual(self.kinds(kind=kind), [kind] * n, kind)
        self.assertEqual(self.kinds(kind="vendor_lead", recipient_type="admin", vendor_id=ohp, status="sent"),
                         ["vendor_lead"])
        page = self.log(page_size=10, page=1)
        self.assertEqual((page["pages"], len(page["items"])), (1, 8))
        self.assertEqual(self.api("get", "/messages", params={"kind": "other"}).status_code, 422)
        self.assertEqual(self.api("get", "/messages", who="viewer").status_code, 200)

    def test_status_counts(self):
        status = self.api("get", "/status").json()
        self.assertEqual((status["pending_messages"], status["failed_messages"], status["schema_problems"]),
                         (1, 1, {}))


OLD_MESSAGES = """CREATE TABLE crm_whatsapp_messages (
    id INTEGER PRIMARY KEY, kind VARCHAR(20) NOT NULL, recipient_id INTEGER, recipient_name VARCHAR(100) NOT NULL,
    to_phone VARCHAR(20) NOT NULL, template_id VARCHAR(100) NOT NULL, language VARCHAR(20) NOT NULL, parameters JSON,
    source VARCHAR(30), lead_id INTEGER, lead_count INTEGER NOT NULL, vendor_id INTEGER, actor_user_id INTEGER,
    status VARCHAR(20) NOT NULL, attempts INTEGER NOT NULL, next_attempt_at DATETIME NOT NULL, last_error TEXT,
    provider_status_code INTEGER, provider_response TEXT, provider_message_id VARCHAR(200),
    created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, sent_at DATETIME, delivery_status VARCHAR(20),
    delivery_error TEXT, delivered_at DATETIME, read_at DATETIME, delivery_updated_at DATETIME)"""
OLD_LEDGER = """CREATE TABLE crm_vendor_lead_alerts (
    id INTEGER PRIMARY KEY, source VARCHAR(30) NOT NULL, lead_key VARCHAR(100) NOT NULL, vendor_id INTEGER NOT NULL,
    seen_at DATETIME NOT NULL, queued BOOLEAN NOT NULL)"""


class OldShapeTests(VendorAlertBase):
    """Production on 2026-12-07: crm_whatsapp_messages without recipient_type / lead_key
    (2026-12-04_vendor_whatsapp.sql not run) and crm_vendor_lead_alerts from an earlier version."""

    def setUp(self):
        super().setUp()
        schema_check.forget()
        with self.engine.begin() as conn:
            for name, ddl in (("crm_whatsapp_messages", OLD_MESSAGES), ("crm_vendor_lead_alerts", OLD_LEDGER)):
                conn.execute(text(f"DROP TABLE {name}"))
                conn.execute(text(ddl))
            conn.execute(text("INSERT INTO crm_whatsapp_messages (kind, recipient_name, to_phone, template_id, language, "
                              "parameters, lead_count, status, attempts, next_attempt_at, created_at, updated_at) "
                              "VALUES ('vendor_lead', 'Owner', '+919900000001', 'tpl', 'en', '[]', 1, 'sent', 1, "
                              "'2026-11-27 07:01:20', '2026-11-27 07:01:20', '2026-11-27 07:01:20')"))

    def tearDown(self):
        schema_check.forget()
        super().tearDown()

    def test_a_503_naming_the_migration_instead_of_a_500(self):
        resp = self.api("get", "/messages")
        self.assertEqual(resp.status_code, 503, resp.text)
        self.assertIn("2026-12-04_vendor_whatsapp.sql", resp.json()["detail"])
        self.assertIn("recipient_type", resp.json()["detail"])
        ledger = self.api("get", "/vendor-lead-alerts")
        self.assertEqual(ledger.status_code, 503)
        self.assertIn("2026-12-07_vendor_lead_alerts_fix.sql", ledger.json()["detail"])
        self.assertEqual(self.api("get", "/store-visit-alerts").status_code, 200)      # its table is fine

    def test_status_still_answers(self):
        resp = self.api("get", "/status")
        self.assertEqual(resp.status_code, 200, resp.text)
        status = resp.json()
        self.assertEqual(set(status["schema_problems"]), {"crm_whatsapp_messages", "crm_vendor_lead_alerts"})
        self.assertEqual(status["schema_problems"]["crm_whatsapp_messages"]["missing_columns"],
                         ["recipient_type", "lead_key"])
        self.assertIsNone(status["pending_messages"])

    def test_the_startup_log_names_both(self):
        with self.assertLogs("app.core.schema_check", "ERROR") as logs:
            found = schema_check.log_problems(self.engine)
        self.assertEqual(set(found), {"crm_whatsapp_messages", "crm_vendor_lead_alerts"})
        self.assertTrue(any("2026-12-07_vendor_lead_alerts_fix.sql" in line for line in logs.output))

    def test_store_visits_start_although_vendor_alerts_fail(self):
        with self.assertLogs("app.services.vendor_alerts", "ERROR") as logs:
            result = self.scan()
        self.assertEqual(result["spin"], {"error": 1})
        self.assertEqual(result["store_visit"], {"started": 1})
        self.assertTrue(any("2026-12-07_vendor_lead_alerts_fix.sql" in line for line in logs.output))
        with Session(self.engine) as s:
            started = {b.source for b in s.exec(select(VendorAlertBaseline))}
        self.assertIn(sla.VISIT_SOURCE, started)
        self.assertNotIn("spin", started)                    # its baseline insert failed: tried again next scan
        status = self.api("get", "/status").json()
        self.assertIsNotNone(status["store_visit_alerts_started"])                    # no longer "Not started yet"

    def test_after_the_migration_everything_works(self):
        with self.engine.begin() as conn:                    # what the two migrations do (SQLite spelling)
            conn.execute(text("ALTER TABLE crm_whatsapp_messages ADD COLUMN recipient_type VARCHAR(10) NOT NULL "
                              "DEFAULT 'admin'"))
            conn.execute(text("ALTER TABLE crm_whatsapp_messages ADD COLUMN lead_key VARCHAR(100)"))
            conn.execute(text("ALTER TABLE crm_vendor_lead_alerts RENAME TO crm_vendor_lead_alerts_old_shape"))
        from app.models.whatsapp_alert import VendorLeadAlert
        VendorLeadAlert.__table__.create(self.engine)
        self.assertEqual(schema_check.problems(self.engine), {})
        log = self.api("get", "/messages").json()
        self.assertEqual([(m["kind"], m["recipient_type"], m["lead_key"]) for m in log["items"]],
                         [("vendor_lead", "admin", None)])
        self.assertEqual(self.api("get", "/messages", params={"kind": "vendor_lead", "recipient_type": "admin"})
                         .json()["total"], 1)
        result = self.scan()
        self.assertNotIn("error", str(result))
        with Session(self.engine) as s:
            started = {b.source for b in s.exec(select(VendorAlertBaseline))}
        self.assertEqual(started, {"spin", "whatsapp", "wedding", "wedding_planner", sla.VISIT_SOURCE})
        self.assertEqual(self.api("get", "/vendor-lead-alerts").status_code, 200)
        with Session(self.engine) as s:
            self.assertEqual(s.exec(select(StoreVisitAlert)).all(), [])


if __name__ == "__main__":
    unittest.main()
