-- CRM MySQL migration: the "already with KOC" upload check (app/services/already_with_koc.py).
-- Do not run against the read-only Spin workflow PostgreSQL database. Run ONCE on the shared CRM
-- database before starting the new code. Only creates two new tables: no existing table or row changes.
--
--   crm_kwik_contacts         the Kwik Engage campaign sheet (KWIK_SHEET_ID, tab Sheet1), one row per
--                             phone (last 10 digits), copied by app/services/kwik_sync.py in the
--                             background every KWIK_SYNC_MINUTES (only new / changed phones are
--                             upserted; one process at a time via GET_LOCK('crm_kwik_sync'); runs are
--                             logged in the existing crm_sheet_sync_runs with source 'kwik')
--   crm_upload_already_known  every new Vendor -> KOC / Dhruva -> KOC lead not saved because KOC already
--                             had the phone (read by GET /api/v1/already-with-koc/...)
--
-- The app's create_all() would also create the tables on startup; they are here for review.
-- The first Kwik sync after deploy inserts about 53,000 rows (one per phone; ~118,000 sheet rows).

-- ── 1. Preview (read only) ─────────────────────────────────────────────
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE() AND table_name IN ('crm_kwik_contacts', 'crm_upload_already_known');

-- ── 2. Apply ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crm_kwik_contacts (
    id INTEGER NOT NULL AUTO_INCREMENT,
    phone VARCHAR(10) NOT NULL,                -- last 10 digits
    name VARCHAR(200),                         -- name, status, campaign, source: of the latest send
    status VARCHAR(30),
    campaign VARCHAR(300),
    source VARCHAR(100),
    statuses JSON,                             -- {status: {"at": earliest Sent At (UTC), "campaign": ...}}
    first_seen_at DATETIME,                    -- earliest Sent At (UTC)
    last_seen_at DATETIME,                     -- latest Sent / Delivered / Seen At (UTC)
    sheet_rows INTEGER NOT NULL,
    row_hash VARCHAR(40) NOT NULL,
    synced_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_crm_kwik_contacts_phone (phone)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE IF NOT EXISTS crm_upload_already_known (
    id INTEGER NOT NULL AUTO_INCREMENT,
    uploaded_by INTEGER NOT NULL,              -- user id; no foreign key: logins can be deleted
    flow VARCHAR(20) NOT NULL,                 -- vendor_to_koc | dhruva
    vendor_id INTEGER,                         -- vendor_to_koc: the uploading vendor; dhruva: NULL
    entry VARCHAR(10) NOT NULL,                -- bulk | manual
    uploaded_at DATETIME NOT NULL,             -- UTC
    name VARCHAR(200),
    phone VARCHAR(10) NOT NULL,                -- the matched number, last 10 digits
    raw_values JSON,                           -- the lead as sent
    matched_source VARCHAR(20) NOT NULL,       -- kwik | spin | whatsapp | wedding | wedding_planner
    matched_ref VARCHAR(100),                  -- contact id / workflow lead id or crm-<id> / sheet key / Plan ID
    koc_first_seen_at DATETIME,                -- UTC
    campaign VARCHAR(300),                     -- kwik matches: the campaign of that send
    PRIMARY KEY (id),
    INDEX ix_crm_upload_already_known_uploaded_by (uploaded_by),
    INDEX ix_crm_upload_already_known_uploaded_at (uploaded_at),
    INDEX ix_crm_upload_already_known_phone (phone),
    INDEX ix_crm_upload_already_known_matched_source (matched_source),
    INDEX ix_crm_upload_already_known_flow_vendor_at (flow, vendor_id, uploaded_at)
) DEFAULT CHARSET = utf8mb4;

-- ── 3. Check ───────────────────────────────────────────────────────────
--   SHOW CREATE TABLE crm_kwik_contacts;
--   SHOW CREATE TABLE crm_upload_already_known;
--   After the first sync:
--   SELECT status, finished_at, rows_read, inserted, updated, error FROM crm_sheet_sync_runs
--   WHERE source = 'kwik' ORDER BY id DESC LIMIT 5;
--   SELECT COUNT(*) FROM crm_kwik_contacts;            -- about 53,000

-- ── Rollback (drops only the new tables) ───────────────────────────────
--   DROP TABLE crm_upload_already_known;
--   DROP TABLE crm_kwik_contacts;
