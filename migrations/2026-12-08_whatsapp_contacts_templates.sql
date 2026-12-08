-- CRM MySQL migration: WhatsApp alerts managed in the app: templates and contacts
-- (app/services/whatsapp_contacts.py; API /api/v1/whatsapp-alerts/templates..., /contacts...,
-- /vendors/{id}/paused).
-- Do not run against the read-only Spin workflow PostgreSQL database. Run ONCE on the shared CRM
-- database, AFTER 2026-12-04_vendor_whatsapp.sql, 2026-12-07_vendor_lead_alerts_fix.sql and
-- 2026-12-04_store_visit_alerts.sql, and BEFORE deploying the new code: the new code sends alerts only to
-- crm_whatsapp_contacts, so until step 3 has run nobody gets any alert (the app logs an error at startup).
-- Safe to run again: step 2 creates only missing tables, step 3 copies only rows not copied yet.
--
--   crm_whatsapp_templates   one row per alert type (upload_summary, store_visit, vendor_lead, vendor_bulk):
--                            KwikEngage template id, language, on / off. NOT filled here: the app adds the
--                            missing rows at startup from its .env (on when the .env id is set; the two
--                            vendor ones also need VENDOR_ASSIGNMENT_ALERTS_ENABLED=true), exactly what
--                            it does today. After that the table counts; .env is only the fallback.
--   crm_whatsapp_contacts    everyone who gets alerts: KOC / admin contacts (vendor_id NULL) and vendor
--                            contacts, with branches and one toggle per alert type. Filled in step 3 from
--                            the two old lists, so each number gets exactly the alerts it gets today:
--                              admin numbers   (crm_whatsapp_recipients)     -> KOC contacts: upload summary
--                                              and store visit on, vendor_lead / vendor_bulk off
--                              vendor numbers  (crm_vendor_whatsapp_numbers) -> that vendor's contacts: all
--                                              four on (they get only alerts about their own vendor)
--                            all branches, active / paused as today, created_at kept.
--   crm_vendor_alert_settings  unchanged, and nothing to move: its alerts_enabled is now the vendor's
--                            "paused" flag (0 = paused; no row = not paused), the same values as today's
--                            vendor switch. Pausing keeps the contacts' toggles.
-- The old tables crm_whatsapp_recipients and crm_vendor_whatsapp_numbers are kept unchanged (no longer
-- read), so old message log rows can still be traced (legacy_table / legacy_id on each contact).

-- ── 1. Preview (read only) ─────────────────────────────────────────────
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE() AND table_name IN ('crm_whatsapp_templates', 'crm_whatsapp_contacts');   -- none yet
SELECT 'admin numbers' AS list, COUNT(*) AS numbers, SUM(is_active) AS active FROM crm_whatsapp_recipients
UNION ALL
SELECT 'vendor numbers', COUNT(*), SUM(is_active) FROM crm_vendor_whatsapp_numbers;
SELECT s.vendor_id, v.name, s.alerts_enabled = 0 AS paused
FROM crm_vendor_alert_settings s JOIN crm_vendors v ON v.id = s.vendor_id;    -- paused = 1: stays paused

-- ── 2. Tables ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crm_whatsapp_templates (
    alert_type VARCHAR(30) NOT NULL,            -- upload_summary | store_visit | vendor_lead | vendor_bulk
    template_id VARCHAR(100) NOT NULL,          -- the approved KwikEngage template; '' = none
    language VARCHAR(20) NOT NULL,              -- en
    enabled BOOL NOT NULL,                      -- 0 = nothing queued for this alert
    updated_by INTEGER,                         -- user id; NULL = seeded from .env
    updated_at DATETIME NOT NULL,               -- UTC
    PRIMARY KEY (alert_type)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE IF NOT EXISTS crm_whatsapp_contacts (
    id INTEGER NOT NULL AUTO_INCREMENT,
    name VARCHAR(100) NOT NULL,
    phone_e164 VARCHAR(20) NOT NULL,            -- +919845012345
    vendor_id INTEGER,                          -- NULL = KOC / admin contact
    owner_key VARCHAR(20) NOT NULL,             -- 'koc' or 'vendor:<id>': a number once per owner
    all_branches BOOL NOT NULL,
    branch_ids JSON,                            -- crm_branches ids as strings, when all_branches = 0
    is_active BOOL NOT NULL,                    -- 0 = paused: kept, gets nothing
    alert_upload_summary BOOL NOT NULL,
    alert_store_visit BOOL NOT NULL,
    alert_vendor_lead BOOL NOT NULL,
    alert_vendor_bulk BOOL NOT NULL,
    legacy_table VARCHAR(40),                   -- crm_whatsapp_recipients | crm_vendor_whatsapp_numbers
    legacy_id INTEGER,                          -- its id there (old message log rows' recipient_id)
    created_by INTEGER,                         -- user id; no FK: logins can be deleted
    created_at DATETIME NOT NULL,               -- UTC
    updated_by INTEGER,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_crm_whatsapp_contacts_owner_phone (owner_key, phone_e164),
    INDEX ix_crm_whatsapp_contacts_vendor_id (vendor_id),
    CONSTRAINT fk_crm_whatsapp_contacts_vendor FOREIGN KEY (vendor_id) REFERENCES crm_vendors (id)
) DEFAULT CHARSET = utf8mb4;

-- ── 3. Move today's numbers (each only once: skipped when already copied, or when its owner already
--       has that number, e.g. added in the app meanwhile) ──────────────
-- Admin numbers -> KOC contacts: upload summary + store visit, as today
INSERT INTO crm_whatsapp_contacts
    (name, phone_e164, vendor_id, owner_key, all_branches, branch_ids, is_active,
     alert_upload_summary, alert_store_visit, alert_vendor_lead, alert_vendor_bulk,
     legacy_table, legacy_id, created_by, created_at, updated_by, updated_at)
SELECT r.name, r.phone_e164, NULL, 'koc', 1, JSON_ARRAY(), r.is_active,
       1, 1, 0, 0,
       'crm_whatsapp_recipients', r.id, NULL, r.created_at, NULL, UTC_TIMESTAMP()
FROM crm_whatsapp_recipients r
WHERE NOT EXISTS (SELECT 1 FROM crm_whatsapp_contacts c
                  WHERE (c.legacy_table = 'crm_whatsapp_recipients' AND c.legacy_id = r.id)
                     OR (c.owner_key = 'koc' AND c.phone_e164 = r.phone_e164))
ORDER BY r.id;

-- Vendor numbers -> that vendor's contacts: all four alerts (only ever about their own vendor), as today
INSERT INTO crm_whatsapp_contacts
    (name, phone_e164, vendor_id, owner_key, all_branches, branch_ids, is_active,
     alert_upload_summary, alert_store_visit, alert_vendor_lead, alert_vendor_bulk,
     legacy_table, legacy_id, created_by, created_at, updated_by, updated_at)
SELECT n.name, n.phone_e164, n.vendor_id, CONCAT('vendor:', n.vendor_id), 1, JSON_ARRAY(), n.is_active,
       1, 1, 1, 1,
       'crm_vendor_whatsapp_numbers', n.id, n.created_by, n.created_at, n.updated_by, UTC_TIMESTAMP()
FROM crm_vendor_whatsapp_numbers n
WHERE NOT EXISTS (SELECT 1 FROM crm_whatsapp_contacts c
                  WHERE (c.legacy_table = 'crm_vendor_whatsapp_numbers' AND c.legacy_id = n.id)
                     OR (c.owner_key = CONCAT('vendor:', n.vendor_id) AND c.phone_e164 = n.phone_e164))
ORDER BY n.id;

-- ── 4. Check (read only): nothing lost ─────────────────────────────────
-- Every old number has a contact with the same owner and number: both counts must be 0
SELECT COUNT(*) AS admin_numbers_missing FROM crm_whatsapp_recipients r
WHERE NOT EXISTS (SELECT 1 FROM crm_whatsapp_contacts c WHERE c.owner_key = 'koc' AND c.phone_e164 = r.phone_e164);
SELECT COUNT(*) AS vendor_numbers_missing FROM crm_vendor_whatsapp_numbers n
WHERE NOT EXISTS (SELECT 1 FROM crm_whatsapp_contacts c
                  WHERE c.owner_key = CONCAT('vendor:', n.vendor_id) AND c.phone_e164 = n.phone_e164);
-- Side by side: the same numbers and active counts as the preview in step 1
SELECT IFNULL(legacy_table, 'added in the app') AS came_from, COUNT(*) AS contacts, SUM(is_active) AS active
FROM crm_whatsapp_contacts GROUP BY legacy_table;
-- After the first start of the new code: the four template rows (as in the server's .env)
SELECT alert_type, template_id, language, enabled, updated_by FROM crm_whatsapp_templates;

-- ── Rollback (only before the new code has been used: contacts added or templates changed in the app
--    would be lost). The old lists are untouched, so the previous code works again as it was:
-- DROP TABLE crm_whatsapp_contacts;
-- DROP TABLE crm_whatsapp_templates;
