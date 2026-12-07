"""WhatsApp alerts: the upload summary queued when vendors add leads, sending through KwikEngage (fake HTTP), retries,
the contacts API and the test send. In-memory SQLite; KwikEngage is never really called."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import httpx
from sqlmodel import Session, select

from tests.test_crm_leads_api import API, ApiTestBase
from tests.whatsapp_helpers import add_contacts, contact

from app.core.config import settings
from app.models.whatsapp_alert import MessageKind, MessageStatus, WhatsAppMessage
from app.models.whatsapp_lead import WhatsAppLead
from app.services import kwikengage, whatsapp_alerts, whatsapp_contacts

VTK = f"{API}/vendor-to-koc"
WA = f"{API}/whatsapp-alerts"
SETTINGS = {
    "WHATSAPP_ALERTS_ENABLED": True, "KWIKENGAGE_API_KEY": "test-key",
    "KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID": "upload_tpl", "KWIKENGAGE_VISIT_TEMPLATE_ID": "visit_tpl",
    "KWIKENGAGE_TEMPLATE_LANGUAGE": "en", "KWIKENGAGE_PHONE_FORMAT": "digits",
}
LEAD = {"name": "Asha Rao", "date": "2026-11-20", "phone": "9845012345", "city": "Bengaluru"}


def fake_client(status_code=200, body=None, calls=None, error=None):
    """An httpx.Client whose requests never leave the test: records them, answers status_code."""
    def handler(request: httpx.Request):
        if calls is not None:
            calls.append(request)
        if error is not None:
            raise error
        return httpx.Response(status_code, json=body if body is not None else {"status": "success", "message_id": "m-1"})
    return httpx.Client(transport=httpx.MockTransport(handler))


class WhatsAppAlertTests(ApiTestBase, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.settings_patches = [mock.patch.object(settings, k, v) for k, v in SETTINGS.items()]
        for p in self.settings_patches:
            p.start()
        self.owner_id, _, _ = add_contacts(self.engine, contact("Owner", "+919900000001"),
                                           contact("Manager", "+919900000002"),
                                           contact("Away", "+919900000003", active=False))

    def tearDown(self):
        for p in self.settings_patches:
            p.stop()
        super().tearDown()

    def messages(self) -> list[WhatsAppMessage]:
        with Session(self.engine) as s:
            return list(s.exec(select(WhatsAppMessage).order_by(WhatsAppMessage.id)).all())

    def already_with_koc(self, phone: str) -> None:
        """KOC already has the phone: an International lead."""
        now = whatsapp_alerts.utcnow()
        with Session(self.engine) as s:
            s.add(WhatsAppLead(sheet_key=f"wa{phone:0>38}", origin="sheet", country="UAE", phone="91" + phone,
                               phone_e164="+91" + phone, row_hash="", submitted_at=now, first_seen_at=now, updated_at=now))
            s.commit()

    def add_lead(self, who="phodeo", lead=LEAD):
        with self.logged_in(who):
            response = self.client.post(f"{VTK}/leads", json=lead)
        self.assertEqual(response.status_code, 201, response.text)

    def add_bulk(self, leads, who="phodeo"):
        with self.logged_in(who):
            response = self.client.post(f"{VTK}/leads/bulk", json={"leads": leads})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    # ── queueing: the upload summary (app/services/shared_lead_alerts.py) ──
    def test_one_lead_queues_the_summary_for_each_active_recipient(self):
        self.add_lead()
        rows = self.messages()
        self.assertEqual([r.to_phone for r in rows], ["+919900000001", "+919900000002"])   # not the inactive one
        for r in rows:
            self.assertEqual((r.kind, r.template_id, r.status, r.lead_count, r.source, r.recipient_type),
                             (MessageKind.UPLOAD_SUMMARY, "upload_tpl", MessageStatus.PENDING, 1, "vendor_to_koc", "admin"))
            self.assertEqual(r.parameters, ["Phodeo", "1", "0", "1"])

    def test_bulk_upload_queues_one_summary_per_recipient(self):
        leads = [dict(LEAD, phone=p, name=f"Lead {i}") for i, p in enumerate(("9845011111", "9845022222", "9845033333"))]
        self.assertEqual(self.add_bulk(leads)["added"], 3)
        rows = self.messages()
        self.assertEqual(len(rows), 2)
        self.assertEqual({(r.kind, r.template_id, r.lead_count) for r in rows}, {(MessageKind.UPLOAD_SUMMARY, "upload_tpl", 3)})
        self.assertEqual(rows[0].parameters, ["Phodeo", "3", "0", "3"])

    def test_bulk_total_counts_every_row_sent(self):
        # saved, a repeat of it in the same upload, an invalid row, and one already with KOC
        self.already_with_koc("9833333333")
        result = self.add_bulk([LEAD, LEAD, dict(LEAD, phone="12345"), dict(LEAD, phone="9833333333")])
        self.assertEqual((result["added"], result["already_with_koc"]), (1, 1))
        self.assertEqual(self.messages()[0].parameters, ["Phodeo", "4", "1", "1"])

    def test_upload_saving_nothing_still_sends(self):
        self.add_lead()
        before = len(self.messages())
        self.assertEqual(self.add_bulk([LEAD])["added"], 0)            # its own saved lead: already present
        rows = self.messages()[before:]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].parameters, ["Phodeo", "1", "1", "0"])

    def test_single_add_already_present_sends_errors_do_not(self):
        self.already_with_koc("9833333333")
        with self.logged_in("phodeo"):
            known = self.client.post(f"{VTK}/leads", json=dict(LEAD, phone="9833333333"))
        self.assertEqual(known.status_code, 409)
        self.assertEqual([r.parameters for r in self.messages()], [["Phodeo", "1", "1", "0"]] * 2)
        self.add_lead()
        before = len(self.messages())
        with self.logged_in("phodeo"):
            self.assertEqual(self.client.post(f"{VTK}/leads", json=LEAD).status_code, 409)          # its own lead
        self.assertEqual([r.parameters for r in self.messages()[before:]], [["Phodeo", "1", "1", "0"]] * 2)
        before = len(self.messages())
        with self.logged_in("phodeo"):
            self.assertEqual(self.client.post(f"{VTK}/leads", json=dict(LEAD, phone="1")).status_code, 422)
        self.assertEqual(len(self.messages()), before)

    def test_disabled_or_missing_template_queues_nothing(self):
        with mock.patch.object(settings, "WHATSAPP_ALERTS_ENABLED", False):
            self.add_lead()
        with mock.patch.object(settings, "KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID", ""):
            self.add_lead(lead=dict(LEAD, phone="9845077777"))
        self.assertEqual(self.messages(), [])

    def test_date_is_the_india_day(self):
        # 20:00 UTC on 26 Nov is already 27 Nov in India
        self.assertEqual(whatsapp_alerts.today_label(datetime(2026, 11, 26, 20, 0, tzinfo=timezone.utc)), "27 Nov 2026")
        self.assertEqual(whatsapp_alerts.today_label(datetime(2026, 3, 5, 1, 0, tzinfo=timezone.utc)), "5 Mar 2026")

    def test_a_queue_failure_does_not_fail_adding_the_lead(self):
        with mock.patch.object(whatsapp_contacts, "recipients", side_effect=RuntimeError("db hiccup")):
            self.add_lead()
            self.add_bulk([dict(LEAD, phone="9845011111"), dict(LEAD, phone="9845022222")])
        self.assertEqual(self.messages(), [])

    # ── sending ──
    def test_payload_matches_kwikengage_template_format(self):
        payload = kwikengage.build_payload("+919900000001", "lead_tpl", "en", ["A", "line\nbreak", "", None], "t-1")
        self.assertEqual(payload, {
            "to": "919900000001", "channel": "whatsapp",
            "content": {"type": "template", "template": {
                "template_id": "lead_tpl", "language": "en",
                "components": [{"type": "body", "parameters": [
                    {"type": "text", "text": "A"}, {"type": "text", "text": "line break"},
                    {"type": "text", "text": "-"}, {"type": "text", "text": "-"}]}]}},
            "meta_data": {"ticket_id": "t-1"},
        })
        with mock.patch.object(settings, "KWIKENGAGE_PHONE_FORMAT", "e164"):
            self.assertEqual(kwikengage.build_payload("+919900000001", "x", "en", [])["to"], "+919900000001")

    def test_worker_sends_pending_messages_with_the_api_key(self):
        self.add_lead()
        calls = []
        with Session(self.engine) as s:
            counts = whatsapp_alerts.process_due(s, client=fake_client(calls=calls))
        self.assertEqual(counts[MessageStatus.SENT], 2)
        self.assertEqual(calls[0].headers["Authorization"], "test-key")
        self.assertEqual(json.loads(calls[0].content)["content"]["template"]["template_id"], "upload_tpl")
        for r in self.messages():
            self.assertEqual((r.status, r.attempts, r.provider_message_id), (MessageStatus.SENT, 1, "m-1"))
            self.assertIsNotNone(r.sent_at)
        with Session(self.engine) as s:            # nothing left: a second pass sends nothing
            self.assertEqual(sum(whatsapp_alerts.process_due(s, client=fake_client(calls=calls)).values()), 0)
        self.assertEqual(len(calls), 2)

    def test_server_errors_are_retried_then_fail(self):
        self.add_lead()
        for attempt in range(1, whatsapp_alerts.MAX_ATTEMPTS + 1):
            with Session(self.engine) as s:
                for r in s.exec(select(WhatsAppMessage)).all():      # pretend the retry time has come
                    r.next_attempt_at = whatsapp_alerts.utcnow() - timedelta(seconds=1)
                    s.add(r)
                s.commit()
                whatsapp_alerts.process_due(s, client=fake_client(status_code=503))
            expected = MessageStatus.PENDING if attempt < whatsapp_alerts.MAX_ATTEMPTS else MessageStatus.FAILED
            self.assertEqual({(r.status, r.attempts) for r in self.messages()}, {(expected, attempt)})
        self.assertIn("503", self.messages()[0].last_error)

    def test_retry_waits_before_the_next_attempt(self):
        self.add_lead()
        with Session(self.engine) as s:
            whatsapp_alerts.process_due(s, client=fake_client(error=httpx.ConnectTimeout("slow")))
            calls = []
            whatsapp_alerts.process_due(s, client=fake_client(calls=calls))   # too early: not sent again
        self.assertEqual(calls, [])
        self.assertEqual({r.status for r in self.messages()}, {MessageStatus.PENDING})

    def test_client_errors_fail_at_once(self):
        self.add_lead()
        with Session(self.engine) as s:
            whatsapp_alerts.process_due(s, client=fake_client(status_code=400, body={"error": "invalid template"}))
        rows = self.messages()
        self.assertEqual({(r.status, r.attempts, r.provider_status_code) for r in rows}, {(MessageStatus.FAILED, 1, 400)})
        self.assertIn("invalid template", rows[0].provider_response)

    def test_a_claimed_message_is_not_sent_twice(self):
        self.add_lead()
        message_id = self.messages()[0].id
        with Session(self.engine) as s:
            now = whatsapp_alerts.utcnow()
            self.assertTrue(whatsapp_alerts._claim(s, message_id, now))
            self.assertFalse(whatsapp_alerts._claim(s, message_id, now))   # a second process loses

    def test_stuck_sending_rows_are_picked_up_again(self):
        self.add_lead()
        with Session(self.engine) as s:
            for r in s.exec(select(WhatsAppMessage)).all():
                r.status, r.updated_at = MessageStatus.SENDING, whatsapp_alerts.utcnow() - timedelta(minutes=10)
                s.add(r)
            s.commit()
            self.assertEqual(whatsapp_alerts.process_due(s, client=fake_client())[MessageStatus.SENT], 2)

    # ── admin API ──
    def test_contacts_api(self):
        with self.logged_in("admin"):
            created = self.client.post(f"{WA}/contacts", json={"name": "  New   Person ", "phone": "+91 98450 77777"})
            self.assertEqual(created.status_code, 201, created.text)
            self.assertEqual(created.json()["name"], "New Person")
            self.assertEqual(created.json()["phone"], "+919845077777")
            self.assertEqual(created.json()["alerts"], {"upload_summary": True, "store_visit": True,
                                                        "vendor_lead": False, "vendor_bulk": False})
            rid = created.json()["id"]
            self.assertEqual(self.client.post(f"{WA}/contacts", json={"name": "Again", "phone": "09845077777"}).status_code, 409)
            self.assertEqual(self.client.post(f"{WA}/contacts", json={"name": "Bad", "phone": "12345"}).status_code, 422)
            self.assertEqual(self.client.patch(f"{WA}/contacts/{rid}", json={"is_active": False}).json()["is_active"], False)
            self.assertEqual(len(self.client.get(f"{WA}/contacts").json()), 4)
            self.assertEqual(self.client.delete(f"{WA}/contacts/{rid}").status_code, 204)
            status_ = self.client.get(f"{WA}/status").json()
        self.assertEqual((status_["active_koc_contacts"], status_["api_key_set"]), (2, True))
        self.assertNotIn("test-key", json.dumps(status_))
        with self.logged_in("phodeo"):
            self.assertEqual(self.client.get(f"{WA}/contacts").status_code, 403)
            self.assertEqual(self.client.post(f"{WA}/contacts", json={"name": "X", "phone": "9845066666"}).status_code, 403)

    def test_message_log_and_retry(self):
        self.add_lead()
        with Session(self.engine) as s:
            whatsapp_alerts.process_due(s, client=fake_client(status_code=401))
        with self.logged_in("admin"):
            log = self.client.get(f"{WA}/messages", params={"status": "failed"}).json()
            self.assertEqual(log["total"], 2)
            mid = log["items"][0]["id"]
            retried = self.client.post(f"{WA}/messages/{mid}/retry")
            self.assertEqual((retried.json()["status"], retried.json()["attempts"]), ("pending", 0))
            self.assertEqual(self.client.post(f"{WA}/messages/{mid}/retry").status_code, 409)

    def test_test_send(self):
        rid = self.owner_id
        with mock.patch.object(kwikengage.httpx, "post", return_value=httpx.Response(
                200, json={"message_id": "abc"}, request=httpx.Request("POST", settings.KWIKENGAGE_BASE_URL))):
            with mock.patch.object(settings, "WHATSAPP_ALERTS_ENABLED", False), self.logged_in("admin"):
                result = self.client.post(f"{WA}/contacts/{rid}/test", json={"template": "store_visit"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual((result.json()["status"], result.json()["template_id"], result.json()["provider_message_id"]),
                         ("sent", "visit_tpl", "abc"))
        params = self.messages()[-1].parameters
        self.assertEqual((len(params), params[1], params[2]), (4, "Test lead, 9999999999", "HSR Layout"))
        with mock.patch.object(kwikengage.httpx, "post", side_effect=httpx.ConnectError("down")), self.logged_in("admin"):
            failed = self.client.post(f"{WA}/contacts/{rid}/test", json={})
        self.assertEqual(failed.json()["status"], "failed")              # tests are never retried
        self.assertEqual(self.messages()[-1].parameters, ["Test vendor", "10", "3", "7"])   # default: upload_summary
        with mock.patch.object(settings, "KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID", ""), self.logged_in("admin"):
            self.assertEqual(self.client.post(f"{WA}/contacts/{rid}/test", json={}).status_code, 400)
            self.assertEqual(self.client.post(f"{WA}/contacts/{rid}/test", json={"template": "lead"}).status_code, 422)
            self.assertEqual(self.client.post(f"{WA}/contacts/999/test", json={}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
