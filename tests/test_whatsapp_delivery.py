"""KwikEngage delivery webhook: token check, matching reports to messages, status order."""
import unittest
from unittest import mock

from sqlmodel import Session, select

from tests.test_crm_leads_api import API, ApiTestBase

from app.core.config import settings
from app.models.whatsapp_alert import MessageStatus, WhatsAppMessage, WhatsAppWebhookEvent
from app.services import whatsapp_alerts, whatsapp_delivery

HOOK = f"{API}/whatsapp-alerts/webhook/delivery"


class DeliveryWebhookTests(ApiTestBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.token = mock.patch.object(settings, "KWIKENGAGE_WEBHOOK_TOKEN", "secret-123")
        self.token.start()
        now = whatsapp_alerts.utcnow()
        with Session(self.engine) as s:
            m = WhatsAppMessage(kind="vendor_lead", recipient_name="Me", to_phone="+919900000001",
                                template_id="t", language="en", parameters=["a"], status=MessageStatus.SENT,
                                provider_message_id="6b09abc", next_attempt_at=now, created_at=now, updated_at=now, sent_at=now)
            s.add(m)
            s.commit()
            self.mid = m.id

    def tearDown(self):
        self.token.stop()
        super().tearDown()

    def message(self) -> WhatsAppMessage:
        with Session(self.engine) as s:
            return s.get(WhatsAppMessage, self.mid)

    def post(self, payload, token="secret-123"):
        return self.client.post(HOOK, params={"token": token}, json=payload)

    def test_wrong_or_missing_token_is_refused(self):
        self.assertEqual(self.post({"status": "delivered", "message_id_attr": "6b09abc"}, token="nope").status_code, 403)
        with mock.patch.object(settings, "KWIKENGAGE_WEBHOOK_TOKEN", ""):
            self.assertEqual(self.post({"status": "delivered"}, token="").status_code, 403)
        self.assertIsNone(self.message().delivery_status)

    def test_delivered_then_read(self):
        r = self.post({"status": "delivered", "message_id_attr": "6b09abc"})
        self.assertEqual(r.json(), {"ok": True, "reports": 1, "matched": 1})
        self.assertEqual(self.message().delivery_status, "delivered")
        self.post({"data": {"messageId": "6b09abc", "status": "READ"}})
        m = self.message()
        self.assertEqual(m.delivery_status, "read")
        self.assertIsNotNone(m.read_at)
        self.assertEqual(whatsapp_alerts.display_status(m), "read")

    def test_late_reports_do_not_move_back(self):
        self.post({"status": "read", "message_id": "6b09abc"})
        self.post({"status": "delivered", "message_id": "6b09abc"})
        self.post({"status": "failed", "message_id": "6b09abc", "error": "x"})
        self.assertEqual(self.message().delivery_status, "read")

    def test_failed_with_reason_and_retry_clears_it(self):
        self.post({"statuses": [{"id": "6b09abc", "status": "failed",
                                 "errors": [{"title": "Recipient is not a WhatsApp user"}]}]})
        m = self.message()
        self.assertEqual((m.delivery_status, whatsapp_alerts.display_status(m)), ("failed", "failed"))
        self.assertIn("not a WhatsApp user", m.delivery_error)
        with self.logged_in("admin"):
            retried = self.client.post(f"{API}/whatsapp-alerts/messages/{self.mid}/retry").json()
        self.assertEqual((retried["display_status"], retried["delivery_status"]), ("pending", None))

    def test_every_call_is_logged_even_unknown(self):
        self.post({"status": "delivered", "message_id_attr": "someone-else"})
        self.client.post(HOOK, params={"token": "secret-123"}, content=b"not json")
        with self.logged_in("admin"):
            events = self.client.get(f"{API}/whatsapp-alerts/webhook-events").json()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["payload"], {"raw": "not json"})
        self.assertEqual((events[1]["status"], events[1]["message_id"]), ("delivered", None))
        with self.logged_in("phodeo"):
            self.assertEqual(self.client.get(f"{API}/whatsapp-alerts/webhook-events").status_code, 403)

    def test_display_status(self):
        m = self.message()
        self.assertEqual(whatsapp_alerts.display_status(m), "accepted")
        m.status = MessageStatus.PENDING
        self.assertEqual(whatsapp_alerts.display_status(m), "pending")

    def test_parse_ignores_non_status_words(self):
        self.assertEqual(whatsapp_delivery.parse({"type": "template", "status": "success"}), [])


if __name__ == "__main__":
    unittest.main()
