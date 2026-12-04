-- CRM MySQL migration: WhatsApp alerts to vendors (app/services/vendor_alerts.py, API
-- /api/v1/whatsapp-alerts/vendors..., /vendor-numbers..., /log, /vendor-lead-alerts).
-- Do not run against the read-only Spin workflow PostgreSQL database. Run ONCE on the shared CRM
-- database, BEFORE deploying the new code: step 3 adds two columns to crm_whatsapp_messages, and the new
-- code reads them (the app's create_all() creates missing tables, never missing columns).
--
--   crm_vendor_whatsapp_numbers   each vendor's WhatsApp numbers (name, number, on / paused)
--   crm_vendor_alert_settings     a vendor's alerts switch; no row = on
--   crm_whatsapp_change_log       every add / edit / pause / resume / remove / test of an admin or
--                                 vendor number and every switch change, with before / after values
--   crm_vendor_lead_alerts        one row per (lead, vendor) ever handled: alerted, or why not. The
--                                 unique key is what stops a second alert for the same lead + vendor
--   crm_vendor_alert_baselines    per source, when alerts started. Filled by the app's first scan:
--                                 every (lead, vendor) pair that exists then is recorded as "baseline"
--                                 and never alerts. Nothing is seeded here.
-- Nothing existing changes except two new columns on crm_whatsapp_messages (existing rows: admin).

-- ── 1. Preview (read only) ─────────────────────────────────────────────
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name IN ('crm_vendor_whatsapp_numbers', 'crm_vendor_alert_settings', 'crm_whatsapp_change_log',
                     'crm_vendor_lead_alerts', 'crm_vendor_alert_baselines');          -- none yet
SELECT column_name FROM information_schema.columns
WHERE table_schema = DATABASE() AND table_name = 'crm_whatsapp_messages'
  AND column_name IN ('recipient_type', 'lead_key');                                   -- none yet: run step 3

-- ── 2. Tables ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crm_vendor_whatsapp_numbers (
    id INTEGER NOT NULL AUTO_INCREMENT,
    vendor_id INTEGER NOT NULL,
    name VARCHAR(100) NOT NULL,
    phone_e164 VARCHAR(20) NOT NULL,            -- +919845012345
    is_active BOOL NOT NULL,                    -- 0 = paused
    created_by INTEGER,                         -- user id; no FK: logins can be deleted
    created_at DATETIME NOT NULL,               -- UTC
    updated_by INTEGER,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_crm_vendor_whatsapp_numbers_vendor_phone (vendor_id, phone_e164),
    INDEX ix_crm_vendor_whatsapp_numbers_vendor_id (vendor_id),
    CONSTRAINT fk_crm_vendor_whatsapp_numbers_vendor FOREIGN KEY (vendor_id) REFERENCES crm_vendors (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE IF NOT EXISTS crm_vendor_alert_settings (
    vendor_id INTEGER NOT NULL,
    alerts_enabled BOOL NOT NULL,
    updated_by INTEGER,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (vendor_id),
    CONSTRAINT fk_crm_vendor_alert_settings_vendor FOREIGN KEY (vendor_id) REFERENCES crm_vendors (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE IF NOT EXISTS crm_whatsapp_change_log (
    id INTEGER NOT NULL AUTO_INCREMENT,
    kind VARCHAR(20) NOT NULL,                  -- admin_number | vendor_number | vendor_alerts
    number_id INTEGER,                          -- crm_whatsapp_recipients / crm_vendor_whatsapp_numbers id
    vendor_id INTEGER,
    action VARCHAR(20) NOT NULL,                -- added | edited | paused | resumed | removed | test | alerts_on | alerts_off
    `before` JSON,
    `after` JSON,
    actor_user_id INTEGER,
    actor_name VARCHAR(100) NOT NULL,
    created_at DATETIME NOT NULL,               -- UTC
    PRIMARY KEY (id),
    INDEX ix_crm_whatsapp_change_log_kind (kind),
    INDEX ix_crm_whatsapp_change_log_number_id (number_id),
    INDEX ix_crm_whatsapp_change_log_vendor_id (vendor_id),
    INDEX ix_crm_whatsapp_change_log_created_at (created_at)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE IF NOT EXISTS crm_vendor_lead_alerts (
    id INTEGER NOT NULL AUTO_INCREMENT,
    source VARCHAR(30) NOT NULL,                -- spin | whatsapp | wedding | wedding_planner
    lead_key VARCHAR(100) NOT NULL,
    vendor_id INTEGER NOT NULL,                 -- no FK: kept as history
    state VARCHAR(20) NOT NULL,                 -- alerted | baseline | old_lead | alerts_off | vendor_off | no_numbers | no_template
    how VARCHAR(20),                            -- manual | sheet | branch | suggested | partner
    `trigger` VARCHAR(20) NOT NULL,             -- baseline | scan | manual | added | import
    message_id INTEGER,                         -- first message queued (no FK: messages are cleaned up after 90 days)
    message_count INTEGER NOT NULL,
    actor_user_id INTEGER,
    created_at DATETIME NOT NULL,               -- UTC
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_crm_vendor_lead_alerts_lead_vendor (source, lead_key, vendor_id),
    INDEX ix_crm_vendor_lead_alerts_vendor_created (vendor_id, created_at)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE IF NOT EXISTS crm_vendor_alert_baselines (
    source VARCHAR(30) NOT NULL,
    started_at DATETIME NOT NULL,               -- UTC; go-live for the source
    pairs INTEGER NOT NULL,                     -- pairs recorded as "baseline"
    PRIMARY KEY (source)
) DEFAULT CHARSET = utf8mb4;

-- ── 3. The outbox: who a message is for, and the lead of a per-lead vendor alert ──
-- (MySQL has no ADD COLUMN IF NOT EXISTS: run once; step 1 shows whether it was run. If the table
-- doesn't exist at all, skip this step: the app's create_all() creates it with both columns.)
ALTER TABLE crm_whatsapp_messages
    ADD COLUMN recipient_type VARCHAR(10) NOT NULL DEFAULT 'admin' AFTER kind,   -- admin | vendor
    ADD COLUMN lead_key VARCHAR(100) NULL AFTER lead_id;

-- ── 4. Check ───────────────────────────────────────────────────────────
SELECT recipient_type, COUNT(*) FROM crm_whatsapp_messages GROUP BY recipient_type;   -- all 'admin'
SELECT COUNT(*) FROM crm_vendor_lead_alerts;                                          -- 0 until the app's first scan

-- ── Undo (only before the new code is deployed) ────────────────────────
-- ALTER TABLE crm_whatsapp_messages DROP COLUMN recipient_type, DROP COLUMN lead_key;
-- DROP TABLE crm_vendor_alert_baselines, crm_vendor_lead_alerts, crm_whatsapp_change_log,
--            crm_vendor_alert_settings, crm_vendor_whatsapp_numbers;
