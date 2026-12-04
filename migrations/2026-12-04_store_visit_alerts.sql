-- CRM MySQL migration: WhatsApp store visit alerts for leads shared with KOC
-- (app/services/shared_lead_alerts.py, API GET /api/v1/whatsapp-alerts/store-visit-alerts).
-- Do not run against the read-only Spin workflow PostgreSQL database. Run ONCE on the shared CRM
-- database, AFTER migrations/2026-12-04_vendor_whatsapp.sql and before deploying the new code.
--
--   crm_store_visit_alerts   one row per (spin workflow visit, vendor or Dhruva, phone) ever handled:
--                            alerted, or why not. The unique key is what stops a second alert for the
--                            same visit to the same vendor (or Dhruva) and phone.
--
-- Go-live is not seeded here: the app's first scan adds the row 'store_visit' to
-- crm_vendor_alert_baselines (visits before it never alert). Nothing existing changes. The upload
-- summary needs no table (it uses crm_whatsapp_messages, kind 'upload_summary').

-- ── 1. Preview (read only) ─────────────────────────────────────────────
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE() AND table_name = 'crm_store_visit_alerts';            -- none yet
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE() AND table_name = 'crm_vendor_alert_baselines';        -- must exist (earlier migration)

-- ── 2. Table ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crm_store_visit_alerts (
    id INTEGER NOT NULL AUTO_INCREMENT,
    visit_id VARCHAR(40) NOT NULL,              -- the workflow spin_lead id
    owner_key VARCHAR(20) NOT NULL,             -- 'vendor:<id>' or 'dhruva'
    phone VARCHAR(10) NOT NULL,                 -- last 10 digits
    flow VARCHAR(20) NOT NULL,                  -- vendor_to_koc | dhruva
    vendor_id INTEGER,                          -- Vendor -> KOC only; no FK: kept as history
    lead_ids JSON,                              -- the matching shared lead ids
    branch VARCHAR(150) NOT NULL,               -- as sent ('our store' when unknown)
    visited_at DATETIME NOT NULL,               -- UTC, the workflow row's created_at
    state VARCHAR(20) NOT NULL,                 -- alerted | alerts_off | no_template | vendor_off | no_numbers
    message_id INTEGER,                         -- first message queued (no FK: messages are cleaned up after 90 days)
    message_count INTEGER NOT NULL,
    created_at DATETIME NOT NULL,               -- UTC
    PRIMARY KEY (id),
    UNIQUE KEY uq_crm_store_visit_alerts_visit_owner_phone (visit_id, owner_key, phone),
    INDEX ix_crm_store_visit_alerts_vendor_id (vendor_id),
    INDEX ix_crm_store_visit_alerts_created_at (created_at)
) DEFAULT CHARSET = utf8mb4;

-- ── 3. Check ───────────────────────────────────────────────────────────
SELECT COUNT(*) FROM crm_store_visit_alerts;                                           -- 0 until a visit matches
SELECT * FROM crm_vendor_alert_baselines WHERE source = 'store_visit';                 -- after the app's first scan

-- ── Undo (only before the new code is deployed) ────────────────────────
-- DROP TABLE crm_store_visit_alerts;
-- DELETE FROM crm_vendor_alert_baselines WHERE source = 'store_visit';
