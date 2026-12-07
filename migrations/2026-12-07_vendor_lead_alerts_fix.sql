-- CRM MySQL migration: crm_vendor_lead_alerts in the shape the code uses.
-- Do not run against the read-only Spin workflow PostgreSQL database. Run on the shared CRM database
-- AFTER migrations/2026-12-04_vendor_whatsapp.sql. Safe to run again (step 2 does nothing the second time).
--
-- Why: on 2026-12-03 an earlier development version of the code created crm_vendor_lead_alerts at
-- startup (create_all) with other columns (seen_at, queued; no state, how, trigger, message_id,
-- message_count, actor_user_id, created_at, updated_at). 2026-12-04_vendor_whatsapp.sql creates the
-- table only IF NOT EXISTS, so it leaves that one as it is, and create_all() never changes an existing
-- table. The vendor alert scan then fails on its first insert every time, never records a start
-- (crm_vendor_alert_baselines stays empty) and the store visit alerts never start either
-- ("Not started yet" in the settings).
--
-- What it does: renames the old table to crm_vendor_lead_alerts_old_shape (kept: nothing is deleted;
-- in production it has 0 rows) and creates crm_vendor_lead_alerts as the code expects. Only when the
-- table still has the old column `queued`. Nothing else changes.

-- ── 1. Preview (read only) ─────────────────────────────────────────────
SELECT column_name FROM information_schema.columns
WHERE table_schema = DATABASE() AND table_name = 'crm_vendor_lead_alerts'
ORDER BY ordinal_position;          -- old shape: id, source, lead_key, vendor_id, seen_at, queued
SELECT COUNT(*) FROM crm_vendor_lead_alerts;                         -- 0 in production on 2026-12-07

-- ── 2. Move the old table aside (only if it is the old shape) ──────────
SET @old_shape := (SELECT COUNT(*) FROM information_schema.columns
                   WHERE table_schema = DATABASE() AND table_name = 'crm_vendor_lead_alerts'
                     AND column_name = 'queued');
SET @sql := IF(@old_shape = 1,
               'RENAME TABLE crm_vendor_lead_alerts TO crm_vendor_lead_alerts_old_shape',
               'SELECT ''crm_vendor_lead_alerts is already the new shape: nothing to rename'' AS note');
PREPARE stmt FROM @sql;
EXECUTE stmt;
DEALLOCATE PREPARE stmt;

-- ── 3. The table as the code uses it (same as 2026-12-04_vendor_whatsapp.sql) ──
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

-- ── 4. Check ───────────────────────────────────────────────────────────
SELECT column_name FROM information_schema.columns
WHERE table_schema = DATABASE() AND table_name = 'crm_vendor_lead_alerts'
ORDER BY ordinal_position;          -- id, source, lead_key, vendor_id, state, how, trigger, message_id,
                                    -- message_count, actor_user_id, created_at, updated_at
-- After the next scan (VENDOR_ALERT_SCAN_SECONDS, default 120 s, plus 20 s after a restart):
SELECT source, started_at, pairs FROM crm_vendor_alert_baselines;   -- spin, whatsapp, wedding,
                                                                    -- wedding_planner, store_visit

-- ── Undo ───────────────────────────────────────────────────────────────
-- DROP TABLE crm_vendor_lead_alerts;
-- RENAME TABLE crm_vendor_lead_alerts_old_shape TO crm_vendor_lead_alerts;
-- When everything works, the old table can go: DROP TABLE crm_vendor_lead_alerts_old_shape;
