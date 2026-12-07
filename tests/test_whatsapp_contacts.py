"""WhatsApp templates and contacts (app/services/whatsapp_contacts.py): templates seeded from .env and then
managed in the app (API, logging, validation); who gets which alert (template on, contact active, toggle,
branches, own vendor, vendor paused, Dhruva); vendor assignment alerts split per contact by branch; and
migrations/2026-12-08_whatsapp_contacts_templates.sql: run on today's number lists (in SQLite), every
alert goes to exactly the same numbers as before, nothing lost, safe to run twice.
In-memory SQLite; KwikEngage is never really called."""
import re
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import text
from sqlmodel import Session, SQLModel, select

from tests.test_crm_leads_api import API
from tests.test_vendor_alerts import VendorAlertBase
from tests.whatsapp_helpers import add_contacts, contact

from app.core.config import settings
from app.models.whatsapp_alert import (
    AlertState, AlertType, MessageKind, VendorAlertSetting, VendorLeadAlert, VendorWhatsAppNumber, WhatsAppContact,
    WhatsAppMessage, WhatsAppRecipient, WhatsAppTemplate,
)
from app.services import vendor_alerts, whatsapp_alerts, whatsapp_contacts as wc

MIGRATION = Path(__file__).resolve().parent.parent / "migrations" / "2026-12-08_whatsapp_contacts_templates.sql"


class TemplateTests(VendorAlertBase):
    def rows(self) -> dict[str, WhatsAppTemplate]:
        with Session(self.engine) as s:
            return {r.alert_type: r for r in s.exec(select(WhatsAppTemplate))}

    def seed(self) -> list[str]:
        with Session(self.engine) as s:
            return wc.seed_templates(s)

    def test_seeded_from_env_once_then_the_table_counts(self):
        with mock.patch.object(settings, "VENDOR_ASSIGNMENT_ALERTS_ENABLED", False), \
                mock.patch.object(settings, "KWIKENGAGE_VISIT_TEMPLATE_ID", ""):
            self.assertEqual(self.seed(), list(AlertType.ALL))
        rows = self.rows()
        self.assertEqual({a: (r.template_id, r.language, r.enabled, r.updated_by) for a, r in rows.items()}, {
            "upload_summary": ("upload_tpl", "en", True, None),
            "store_visit": ("", "en", False, None),                         # no id in .env: off
            "vendor_lead": ("vendor_lead_tpl", "en", False, None),          # id kept, off: the .env switch is off
            "vendor_bulk": ("vendor_bulk_tpl", "en", False, None)})
        self.assertEqual(self.seed(), [])                                   # never again
        # .env changes no longer matter: the table counts
        with mock.patch.object(settings, "KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID", "other"), Session(self.engine) as s:
            self.assertEqual((wc.template(s, "upload_summary").template_id, wc.template(s, "upload_summary").source),
                             ("upload_tpl", "table"))
            self.assertFalse(wc.assignment_alerts_on(s))
            self.assertFalse(vendor_alerts.assignment_alerts_on(s))

    def test_env_is_the_fallback_while_a_row_is_missing(self):
        with Session(self.engine) as s:
            t = wc.template(s, "vendor_bulk")
            self.assertEqual((t.template_id, t.enabled, t.source), ("vendor_bulk_tpl", True, "env"))
            with mock.patch.object(settings, "VENDOR_ASSIGNMENT_ALERTS_ENABLED", False):
                self.assertFalse(wc.template(s, "vendor_bulk").enabled)
            with mock.patch.object(settings, "KWIKENGAGE_UPLOAD_SUMMARY_TEMPLATE_ID", ""):
                self.assertIsNone(wc.usable(s, "upload_summary"))

    def test_api_list_edit_validate_and_log(self):
        listed = {t["alert_type"]: t for t in self.api("get", "/templates", who="viewer").json()}
        self.assertEqual(list(listed), list(AlertType.ALL))
        self.assertEqual((listed["store_visit"]["source"], listed["store_visit"]["ready"],
                          listed["store_visit"]["parameters"][2]), ("env", True, "{{3}} branch visited"))
        self.seed()
        resp = self.api("patch", "/templates/store_visit", json={"template_id": " visit_v2 ", "language": "hi"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual((resp.json()["template_id"], resp.json()["language"], resp.json()["enabled"],
                          resp.json()["source"], resp.json()["updated_by"]),
                         ("visit_v2", "hi", True, "table", self.admin.id))
        self.api("patch", "/templates/store_visit", json={"enabled": False})
        self.api("patch", "/templates/store_visit", json={"enabled": False})            # no change: not logged
        self.api("patch", "/templates/store_visit", json={"enabled": True})
        # On without an id: refused (also clearing the id of one that is on)
        self.assertEqual(self.api("patch", "/templates/store_visit", json={"template_id": ""}).status_code, 422)
        self.api("patch", "/templates/store_visit", json={"enabled": False, "template_id": ""})
        self.assertEqual(self.api("patch", "/templates/store_visit", json={"enabled": True}).status_code, 422)
        self.assertEqual(self.api("patch", "/templates/nope", json={"enabled": True}).status_code, 422)
        self.assertEqual(self.api("patch", "/templates/store_visit", json={"parameters": []}).status_code, 422)
        rows = [r for r in self.log() if r.kind == "template"]
        self.assertEqual([r.action for r in rows], ["edited", "paused", "resumed", "edited"])
        self.assertEqual((rows[0].before["template_id"], rows[0].after["template_id"], rows[0].after["language"]),
                         ("visit_tpl", "visit_v2", "hi"))
        self.assertEqual((rows[3].after["template_id"], rows[3].after["enabled"]), (None, False))
        self.assertEqual(self.rows()["store_visit"].template_id, "")

    def test_an_edit_before_seeding_starts_from_env(self):
        self.api("patch", "/templates/vendor_lead", json={"language": "en_US"})
        row = self.rows()["vendor_lead"]
        self.assertEqual((row.template_id, row.language, row.enabled), ("vendor_lead_tpl", "en_US", True))


class RoutingTests(VendorAlertBase):
    """whatsapp_contacts.recipients: template not checked there (usable()), everything else is."""

    def setUp(self):
        super().setUp()
        self.p, self.r = self.vendor_ids["phodeo"], self.vendor_ids["rj"]
        ids = add_contacts(
            self.engine,
            contact("KOC all", "+919900000001"),
            contact("KOC Jayanagar", "+919900000002", branches=[4], alerts={"vendor_lead": True}),
            contact("KOC paused", "+919900000003", active=False),
            contact("Phodeo all", "+919845000001", vendor_id=self.p),
            contact("Phodeo Chamrajpet", "+919845000002", vendor_id=self.p, branches=[1]),
            contact("Phodeo no visits", "+919845000003", vendor_id=self.p, alerts={"store_visit": False}),
            contact("RJ", "+919845000004", vendor_id=self.r))
        self.ids = dict(zip(("koc", "koc_j", "koc_off", "p_all", "p_cha", "p_novisit", "rj"), ids))

    def who(self, alert, vendor_id, branch=None) -> list[str]:
        with Session(self.engine) as s:
            return [c.name for c in wc.recipients(s, alert, vendor_id, branch)]

    def test_active_toggle_branch_and_own_vendor(self):
        self.assertEqual(self.who("store_visit", self.p, "4"),
                         ["Phodeo all", "KOC all", "KOC Jayanagar"])                   # own vendor first
        self.assertEqual(self.who("store_visit", self.p, "1"), ["Phodeo all", "Phodeo Chamrajpet", "KOC all"])
        self.assertEqual(self.who("store_visit", self.r, "4"), ["RJ", "KOC all", "KOC Jayanagar"])
        self.assertEqual(self.who("upload_summary", self.p),                         # no branch: every list
                         ["Phodeo all", "Phodeo Chamrajpet", "Phodeo no visits", "KOC all", "KOC Jayanagar"])
        self.assertEqual(self.who("vendor_lead", self.r, "4"), ["RJ", "KOC Jayanagar"])
        self.assertEqual(self.who("vendor_lead", self.r, "1"), ["RJ"])

    def test_dhruva_goes_to_koc_contacts_only(self):
        self.assertEqual(self.who("upload_summary", None), ["KOC all", "KOC Jayanagar"])
        self.assertEqual(self.who("store_visit", None, "99"), ["KOC all"])            # an unknown branch

    def test_paused_vendor_gets_nothing_and_unpausing_restores_its_toggles(self):
        before = self.api("get", "/contacts", params={"vendor_id": self.p}).json()
        self.pause("phodeo")
        self.assertEqual(self.who("upload_summary", self.p), ["KOC all", "KOC Jayanagar"])
        self.assertEqual(self.who("store_visit", self.r, "4"), ["RJ", "KOC all", "KOC Jayanagar"])   # others unchanged
        self.pause("phodeo", False)
        self.assertEqual(self.api("get", "/contacts", params={"vendor_id": self.p}).json(), before)
        self.assertEqual(self.who("store_visit", self.p, "1"), ["Phodeo all", "Phodeo Chamrajpet", "KOC all"])

    def test_template_off_queues_nothing_for_anyone(self):
        self.api("patch", "/templates/upload_summary", json={"enabled": False})
        with self.logged_in("phodeo"):
            self.client.post(f"{API}/vendor-to-koc/leads",
                             json={"name": "A", "date": "2026-11-20", "phone": "9845012345", "city": "Bengaluru"})
        with Session(self.engine) as s:
            self.assertEqual(s.exec(select(WhatsAppMessage)).all(), [])


class DhruvaOwnerTests(VendorAlertBase):
    """Dhruva as an owner of contacts: only Dhruva's alerts, never vendor ones; paused; the API."""

    def who(self, alert, vendor_id, branch=None, dhruva=False) -> list[str]:
        with Session(self.engine) as s:
            return [c.name for c in wc.recipients(s, alert, vendor_id, branch, dhruva=dhruva)]

    def add(self, **body):
        return self.api("post", "/contacts", json={"name": "X", "phone": "9845011111", **body})

    def names(self, **query) -> list[str]:
        return [c["name"] for c in self.api("get", "/contacts", params=query).json()]

    def test_routing_and_pause(self):
        p = self.vendor_ids["phodeo"]
        add_contacts(self.engine,
                     contact("KOC all", "+919900000001", alerts={"vendor_lead": True}),
                     contact("Dhruva all", "+919900000002", owner="dhruva"),
                     contact("Dhruva Chamrajpet", "+919900000003", owner="dhruva", branches=[1]),
                     contact("Dhruva forced", "+919900000004", owner="dhruva",        # toggles forced on in the db
                             alerts={"vendor_lead": True, "vendor_bulk": True}),
                     contact("Phodeo", "+919845000001", vendor_id=p))
        self.assertEqual(self.who("upload_summary", None, dhruva=True),
                         ["Dhruva all", "Dhruva Chamrajpet", "Dhruva forced", "KOC all"])
        self.assertEqual(self.who("store_visit", None, "4", dhruva=True), ["Dhruva all", "Dhruva forced", "KOC all"])
        self.assertEqual(self.who("upload_summary", p), ["Phodeo", "KOC all"])                    # not Dhruva's
        self.assertEqual(self.who("store_visit", p, "1"), ["Phodeo", "KOC all"])
        self.assertEqual(self.who("vendor_lead", p, "4"), ["Phodeo", "KOC all"])                  # never Dhruva's
        self.assertEqual(self.who("vendor_bulk", None, dhruva=True), [])
        self.assertEqual(self.who("upload_summary", None), ["KOC all"])                           # no owner given
        before = self.api("get", "/contacts", params={"owner": "dhruva"}).json()
        self.assertEqual(self.api("put", "/dhruva/paused", json={"paused": True}).json(), {"paused": True})
        self.assertEqual(self.who("upload_summary", None, dhruva=True), ["KOC all"])              # KOC still
        self.assertEqual(self.who("upload_summary", p), ["Phodeo", "KOC all"])                    # vendors untouched
        self.api("put", "/dhruva/paused", json={"paused": False})
        self.assertEqual(self.api("get", "/contacts", params={"owner": "dhruva"}).json(), before)  # toggles kept
        self.assertEqual(len(self.who("upload_summary", None, dhruva=True)), 4)

    def test_add_edit_move_filter_and_status(self):
        d = self.add(owner="dhruva", name="Dhruva desk")
        self.assertEqual(d.status_code, 201, d.text)
        d = d.json()
        self.assertEqual((d["owner"], d["vendor_id"], d["vendor_name"], d["alerts"]),
                         ("dhruva", None, None, {"upload_summary": True, "store_visit": True, "vendor_lead": False,
                                                 "vendor_bulk": False}))
        dup = self.add(owner="dhruva", phone="+91 98450 11111")
        self.assertEqual((dup.status_code, dup.json()["detail"]), (409, "This number is already a Dhruva contact"))
        self.assertEqual(self.add(name="Same number, KOC").status_code, 201)                    # another owner
        for body in ({"owner": "dhruva", "vendor_id": self.vendor_ids["phodeo"], "phone": "9845011112"},
                     {"owner": "koc", "vendor_id": self.vendor_ids["phodeo"], "phone": "9845011112"},
                     {"owner": "vendor", "phone": "9845011112"},
                     {"owner": "nobody", "phone": "9845011112"},
                     {"owner": "dhruva", "phone": "9845011112", "alerts": {"vendor_lead": True}}):
            self.assertEqual(self.add(**body).status_code, 422, body)
        self.assertEqual(self.api("patch", f"/contacts/{d['id']}", json={"alerts": {"vendor_bulk": True}}).status_code, 422)
        self.assertEqual(self.api("patch", f"/contacts/{d['id']}", json={"vendor_id": 9999}).status_code, 422)
        # A KOC contact with a vendor toggle on, moved to Dhruva: the vendor toggles go off
        k = self.add(name="Mover", phone="9845022222", alerts={"vendor_lead": True}).json()
        moved = self.api("patch", f"/contacts/{k['id']}", json={"owner": "dhruva"}).json()
        self.assertEqual((moved["owner"], moved["alerts"]["vendor_lead"]), ("dhruva", False))
        self.assertEqual(self.api("patch", f"/contacts/{k['id']}", json={"owner": "dhruva"}).status_code, 200)  # no change
        to_vendor = self.api("patch", f"/contacts/{k['id']}", json={"owner": "vendor", "vendor_id": self.vendor_ids["rj"]})
        self.assertEqual((to_vendor.json()["owner"], to_vendor.json()["vendor_name"]), ("vendor", "RJ"))
        back = self.api("patch", f"/contacts/{k['id']}", json={"owner": "dhruva"}).json()   # vendor_id cleared
        self.assertEqual((back["owner"], back["vendor_id"]), ("dhruva", None))
        rows = [r for r in self.log() if r.number_id == k["id"]]
        self.assertEqual([(r.action, r.before and r.before["owner"], r.after["owner"]) for r in rows],
                         [("added", None, "koc"), ("edited", "koc", "dhruva"), ("edited", "dhruva", "vendor"),
                          ("edited", "vendor", "dhruva")])
        self.assertEqual((rows[1].before["alerts"]["vendor_lead"], rows[1].after["alerts"]["vendor_lead"]), (True, False))
        self.add(name="Phodeo owner", phone="9845033333", vendor_id=self.vendor_ids["phodeo"])
        self.api("patch", f"/contacts/{d['id']}", json={"is_active": False})
        # Filters and order: KOC, Dhruva, vendors
        self.assertEqual(self.names(), ["Same number, KOC", "Dhruva desk", "Mover", "Phodeo owner"])
        self.assertEqual(self.names(owner="dhruva"), ["Dhruva desk", "Mover"])
        self.assertEqual(self.names(owner="koc"), ["Same number, KOC"])
        self.assertEqual(self.names(koc=True), ["Same number, KOC"])                              # KOC only now
        self.assertEqual(self.names(owner="vendor"), ["Phodeo owner"])
        self.assertEqual(self.names(owner="dhruva", active=True), ["Mover"])
        status_ = self.api("get", "/status").json()
        self.assertEqual((status_["active_koc_contacts"], status_["active_dhruva_contacts"],
                          status_["active_vendor_contacts"], status_["dhruva_paused"]), (1, 1, 1, False))
        self.assertEqual(self.api("get", "/dhruva", who="viewer").json(),
                         {"paused": False, "contacts": 2, "active_contacts": 1})

    def test_pause_is_logged_once_per_change_and_admins_only(self):
        self.assertEqual(self.api("put", "/dhruva/paused", who="viewer", json={"paused": True}).status_code, 403)
        self.assertEqual(self.api("get", "/dhruva", who="phodeo").status_code, 403)
        self.api("put", "/dhruva/paused", json={"paused": True})
        self.api("put", "/dhruva/paused", json={"paused": True})                    # no change: not logged
        self.assertEqual(self.api("get", "/status").json()["dhruva_paused"], True)
        self.api("put", "/dhruva/paused", json={"paused": False})
        items = self.api("get", "/log", params={"kind": "dhruva_paused"}).json()["items"]
        self.assertEqual([(i["action"], i["vendor_id"], i["before"], i["after"]) for i in items],
                         [("unpaused", None, {"paused": True}, {"paused": False}),
                          ("paused", None, {"paused": False}, {"paused": True})])

    def test_test_sends(self):
        d = self.add(owner="dhruva", name="Dhruva desk").json()
        with mock.patch.object(whatsapp_alerts, "send_message", lambda db, m, **kw: m):
            out = self.api("post", f"/contacts/{d['id']}/test", json={"template": "store_visit"})
        self.assertEqual(out.status_code, 200, out.text)
        self.assertEqual((out.json()["recipient_type"], out.json()["vendor_id"], out.json()["parameters"][0]),
                         ("dhruva", None, "Dhruva"))
        self.assertEqual(self.api("post", f"/contacts/{d['id']}/test", json={"template": "vendor_lead"}).status_code, 422)
        self.assertEqual(self.api("post", "/templates/vendor_bulk/test", json={"contact_id": d["id"]}).status_code, 422)
        self.assertEqual(self.api("get", "/messages", params={"recipient_type": "dhruva"}).json()["total"], 1)


class AssignmentSplitTests(VendorAlertBase):
    """Leads assigned to a vendor, per contact: the leads of its branches; 1 -> per lead, several -> summary."""

    def pairs(self, *branches) -> list:
        vid = self.vendor_ids["phodeo"]
        return [vendor_alerts.Pair("spin", f"90{i:02d}", vid, "manual",
                                   vendor_alerts.LeadInfo(f"90{i:02d}", name=f"Lead {i}", phone="9845000000",
                                                          city="Bangalore", branch=b))
                for i, b in enumerate(branches)]

    def save(self, pairs) -> dict:
        with Session(self.engine) as s:
            return vendor_alerts._save(s, pairs, manual=True, trigger="manual", actor_user_id=None,
                                       now=whatsapp_alerts.utcnow())

    def sent(self) -> list[tuple]:
        with Session(self.engine) as s:
            return sorted((m.recipient_name, m.kind, m.lead_count, m.template_id)
                          for m in s.exec(select(WhatsAppMessage)))

    def ledger(self) -> dict[str, VendorLeadAlert]:
        with Session(self.engine) as s:
            return {r.lead_key: r for r in s.exec(select(VendorLeadAlert))}

    def test_each_contact_gets_the_leads_of_its_branches(self):
        p = self.vendor_ids["phodeo"]
        add_contacts(self.engine,
                     contact("Jayanagar", "+919845000001", vendor_id=p, branches=[4]),
                     contact("Everywhere", "+919845000002", vendor_id=p),
                     contact("KOC Chamrajpet", "+919900000001", branches=[1], alerts={"vendor_lead": True}),
                     contact("KOC no summaries", "+919900000002", alerts={"vendor_lead": True}),
                     contact("RJ", "+919845000003", vendor_id=self.vendor_ids["rj"]))
        counts = self.save(self.pairs("4", "1"))
        self.assertEqual((counts["alerted"], counts["messages"]), (2, 3))
        self.assertEqual(self.sent(), [
            ("Everywhere", MessageKind.VENDOR_ASSIGNED_BULK, 2, "vendor_bulk_tpl"),
            ("Jayanagar", MessageKind.VENDOR_ASSIGNED, 1, "vendor_lead_tpl"),
            ("KOC Chamrajpet", MessageKind.VENDOR_ASSIGNED, 1, "vendor_lead_tpl")])  # not RJ; no summary toggle
        ledger = self.ledger()
        self.assertEqual({k: (r.state, r.message_count) for k, r in ledger.items()},
                         {"9000": (AlertState.ALERTED, 2), "9001": (AlertState.ALERTED, 2)})
        with Session(self.engine) as s:
            first = s.get(WhatsAppMessage, ledger["9000"].message_id)
            self.assertIn(first.recipient_name, ("Everywhere", "Jayanagar"))

    def test_states_when_nobody_or_no_template(self):
        p = self.vendor_ids["phodeo"]
        add_contacts(self.engine, contact("Summaries only", "+919845000001", vendor_id=p, alerts={"vendor_lead": False}))
        self.save(self.pairs("4"))                                 # one lead: nobody wants the per-lead alert
        self.assertEqual(self.ledger()["9000"].state, AlertState.NO_NUMBERS)
        self.api("patch", "/templates/vendor_bulk", json={"enabled": False})
        pairs = self.pairs("4", "1", "1")[1:]
        self.save(pairs)                                           # a summary wanted, its template off
        self.assertEqual({k: r.state for k, r in self.ledger().items() if k != "9000"},
                         {"9001": AlertState.NO_TEMPLATE, "9002": AlertState.NO_TEMPLATE})
        self.pause("phodeo")
        with Session(self.engine) as s:                            # paused, nobody else: vendor_off
            vendor_alerts._save(s, [vendor_alerts.Pair("spin", "9100", p, "manual", vendor_alerts.LeadInfo("9100"))],
                                manual=True, trigger="manual", actor_user_id=None, now=whatsapp_alerts.utcnow())
        self.assertEqual(self.ledger()["9100"].state, AlertState.VENDOR_OFF)
        self.assertEqual(self.sent(), [])

    def test_language_comes_from_the_template(self):
        add_contacts(self.engine, contact("P", "+919845000001", vendor_id=self.vendor_ids["phodeo"]))
        self.api("patch", "/templates/vendor_lead", json={"language": "kn"})
        self.save(self.pairs("4"))
        with Session(self.engine) as s:
            self.assertEqual(s.exec(select(WhatsAppMessage.language)).one(), "kn")


class MigrationTests(VendorAlertBase):
    """The SQL file's step 3 (MySQL functions mapped to SQLite) on today's lists."""

    def setUp(self):
        super().setUp()
        self.p, self.r, self.o = self.vendor_ids["phodeo"], self.vendor_ids["rj"], self.vendor_ids["ohp"]
        now = whatsapp_alerts.utcnow()
        with Session(self.engine) as s:
            s.add_all([
                WhatsAppRecipient(name="Suresh", phone_e164="+919900000001", is_active=True, created_at=now, updated_at=now),
                WhatsAppRecipient(name="Rahul", phone_e164="+919900000002", is_active=True, created_at=now, updated_at=now),
                WhatsAppRecipient(name="Away", phone_e164="+919900000003", is_active=False, created_at=now, updated_at=now),
                VendorWhatsAppNumber(vendor_id=self.p, name="P owner", phone_e164="+919845000001", is_active=True,
                                     created_by=self.admin.id, created_at=now, updated_at=now),
                VendorWhatsAppNumber(vendor_id=self.p, name="P paused", phone_e164="+919845000002", is_active=False,
                                     created_at=now, updated_at=now),
                VendorWhatsAppNumber(vendor_id=self.r, name="RJ owner", phone_e164="+919900000001", is_active=True,
                                     created_at=now, updated_at=now),        # also an admin number
                VendorWhatsAppNumber(vendor_id=self.o, name="OHP owner", phone_e164="+919845000005", is_active=True,
                                     created_at=now, updated_at=now),
                VendorAlertSetting(vendor_id=self.r, alerts_enabled=False, updated_at=now),     # RJ switched off
                VendorAlertSetting(vendor_id=self.o, alerts_enabled=True, updated_at=now),
            ])
            s.commit()

    @staticmethod
    def statements() -> list[str]:
        sql = "\n".join(re.sub(r"--.*$", "", line) for line in MIGRATION.read_text(encoding="utf-8").splitlines())
        return [st.strip() for st in sql.split(";") if st.strip()]

    def migrate(self) -> None:
        inserts = [st for st in self.statements() if st.startswith("INSERT INTO crm_whatsapp_contacts")]
        self.assertEqual(len(inserts), 2)
        with self.engine.begin() as conn:
            for st in inserts:
                st = (st.replace("JSON_ARRAY()", "'[]'").replace("UTC_TIMESTAMP()", "CURRENT_TIMESTAMP")
                      .replace("CONCAT('vendor:', n.vendor_id)", "('vendor:' || n.vendor_id)"))
                conn.execute(text(st))

    def today(self, alert, owner) -> list[str]:
        """Who got it before (the old code's rules)."""
        with Session(self.engine) as s:
            admins = [r.phone_e164 for r in s.exec(select(WhatsAppRecipient)) if r.is_active]
            switch = {x.vendor_id: x.alerts_enabled for x in s.exec(select(VendorAlertSetting))}
            vendor = [n.phone_e164 for n in s.exec(select(VendorWhatsAppNumber))
                      if owner is not None and n.vendor_id == owner and n.is_active and switch.get(owner, True)]
        if alert in ("upload_summary", "store_visit"):
            return sorted(vendor + admins)
        return sorted(vendor)

    def now(self, alert, owner, branch=None) -> list[str]:
        with Session(self.engine) as s:
            return sorted(c.phone_e164 for c in wc.recipients(s, alert, owner, branch))

    def test_the_create_table_matches_the_model(self):
        for name in ("crm_whatsapp_contacts", "crm_whatsapp_templates"):
            create = next(st for st in self.statements() if st.startswith(f"CREATE TABLE IF NOT EXISTS {name}"))
            body = create[create.index("(") + 1:create.rindex(")")]
            columns = {line.split()[0].strip("`") for line in body.splitlines() if line.strip()
                       and not line.strip().upper().startswith(("PRIMARY", "UNIQUE", "INDEX", "CONSTRAINT"))}
            self.assertEqual(columns, {c.name for c in SQLModel.metadata.tables[name].columns}, name)

    def test_the_dhruva_owner_table_matches_the_model(self):
        path = MIGRATION.with_name("2026-12-09_whatsapp_dhruva_owner.sql")
        sql = "\n".join(re.sub(r"--.*$", "", line) for line in path.read_text(encoding="utf-8").splitlines())
        create = next(st.strip() for st in sql.split(";")
                      if st.strip().startswith("CREATE TABLE IF NOT EXISTS crm_whatsapp_owner_settings"))
        body = create[create.index("(") + 1:create.rindex(")")]
        columns = {line.split()[0] for line in body.splitlines() if line.strip()
                   and not line.strip().upper().startswith("PRIMARY")}
        self.assertEqual(columns, {c.name for c in SQLModel.metadata.tables["crm_whatsapp_owner_settings"].columns})
        writes = [st.strip().split()[0].upper() for st in sql.split(";") if st.strip()]
        self.assertEqual(set(writes) - {"SELECT", "SHOW"}, {"CREATE"})      # changes nothing existing

    def test_every_alert_goes_to_the_same_numbers_and_nothing_is_lost(self):
        with Session(self.engine) as s:
            self.assertTrue(wc.legacy_not_moved(s))
        self.migrate()
        cases = 0
        for alert in AlertType.ALL:
            for owner in (self.p, self.r, self.o, None):
                for branch in (None, "1", "4", "99"):
                    self.assertEqual(self.now(alert, owner, branch), self.today(alert, owner), (alert, owner, branch))
                    cases += 1
        self.assertEqual(cases, 64)
        with Session(self.engine) as s:
            contacts = list(s.exec(select(WhatsAppContact).order_by(WhatsAppContact.id)))
            self.assertFalse(wc.legacy_not_moved(s))
        self.assertEqual([(c.name, c.owner_key, c.is_active, c.legacy_table) for c in contacts], [
            ("Suresh", "koc", True, "crm_whatsapp_recipients"), ("Rahul", "koc", True, "crm_whatsapp_recipients"),
            ("Away", "koc", False, "crm_whatsapp_recipients"),
            ("P owner", f"vendor:{self.p}", True, "crm_vendor_whatsapp_numbers"),
            ("P paused", f"vendor:{self.p}", False, "crm_vendor_whatsapp_numbers"),
            ("RJ owner", f"vendor:{self.r}", True, "crm_vendor_whatsapp_numbers"),
            ("OHP owner", f"vendor:{self.o}", True, "crm_vendor_whatsapp_numbers")])
        self.assertEqual(contacts[3].created_by, self.admin.id)
        self.assertTrue(all(c.all_branches and c.branch_ids == [] for c in contacts))
        # RJ's switch is now its paused flag: unpaused, its contact gets everything again
        self.pause("rj", False)
        self.assertEqual(self.now("vendor_lead", self.r), ["+919900000001"])
        # The API reads them
        listed = self.api("get", "/contacts").json()
        self.assertEqual(len(listed), 7)
        self.assertEqual(listed[0]["alerts"], {"upload_summary": True, "store_visit": True, "vendor_lead": False,
                                               "vendor_bulk": False})

    def test_running_it_twice_copies_nothing_more(self):
        self.migrate()
        self.add_koc("9845077777", "Added in the app")
        self.migrate()
        with Session(self.engine) as s:
            self.assertEqual(len(s.exec(select(WhatsAppContact)).all()), 8)
            # A number the owner already has (added in the app before the migration ran) is not copied again
            s.execute(text("DELETE FROM crm_whatsapp_contacts WHERE name = 'Suresh'"))
            s.commit()
            s.add(contact("Suresh again", "+919900000001"))
            s.commit()
        self.migrate()
        with Session(self.engine) as s:
            self.assertEqual([c.name for c in s.exec(select(WhatsAppContact).where(
                WhatsAppContact.phone_e164 == "+919900000001", WhatsAppContact.owner_key == "koc"))], ["Suresh again"])


if __name__ == "__main__":
    unittest.main()
