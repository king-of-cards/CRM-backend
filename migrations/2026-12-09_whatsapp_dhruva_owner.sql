-- CRM MySQL migration: Dhruva as an owner of WhatsApp contacts (app/services/whatsapp_contacts.py; API
-- /api/v1/whatsapp-alerts/contacts with owner "dhruva", /dhruva, /dhruva/paused).
-- Do not run against the read-only Spin workflow PostgreSQL database. Run on the shared CRM database
-- (schema CRM), after 2026-12-08_whatsapp_contacts_templates.sql. Safe to run again; it changes no
-- existing table or row.
--
-- Dhruva contacts need no column change: crm_whatsapp_contacts.owner_key (VARCHAR(20)) takes "dhruva"
-- (vendor_id NULL) next to "koc" and "vendor:<id>", and its unique key (owner_key, phone_e164) keeps a
-- number once per owner. Messages to them have crm_whatsapp_messages.recipient_type "dhruva" (VARCHAR(10)).
--
--   crm_whatsapp_owner_settings   Dhruva's "paused" flag: one row, owner_key "dhruva", written the first
--                                 time it is paused in the app. No row = not paused (nothing to seed).
-- The app also creates this table at startup when it is missing (create_all), with the same shape.

-- ── 1. Preview (read only) ─────────────────────────────────────────────
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE() AND table_name = 'crm_whatsapp_owner_settings';      -- none yet (or created by the app)

-- ── 2. Table ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crm_whatsapp_owner_settings (
    owner_key VARCHAR(20) NOT NULL,             -- dhruva
    paused BOOL NOT NULL,                       -- 1 = none of its contacts gets any alert (toggles kept)
    updated_by INTEGER,                         -- user id; no FK: logins can be deleted
    updated_at DATETIME NOT NULL,               -- UTC
    PRIMARY KEY (owner_key)
) DEFAULT CHARSET = utf8mb4;

-- ── 3. Check (read only) ───────────────────────────────────────────────
SHOW CREATE TABLE crm_whatsapp_owner_settings;
SELECT owner_key, paused, updated_by, updated_at FROM crm_whatsapp_owner_settings;    -- empty until paused in the app

-- ── Rollback (only before Dhruva was paused in the app; Dhruva contacts stay, unpaused):
-- DROP TABLE crm_whatsapp_owner_settings;
