-- CRM MySQL migration: spin partner rules and vendor service conditions, edited by admins in the CRM
-- (app/services/assignment_rules.py, API /api/v1/assignment-rules). Do not run against the read-only
-- Spin workflow PostgreSQL database. Run ONCE on the shared CRM database, before or with the new code.
-- Only creates three tables and seeds today's behaviour: no existing table or row changes.
--
--   crm_partner_rules               a spin lead whose Other wedding services contain `keyword` (any case)
--                                   and whose received date is in [active_from, active_to) also goes to
--                                   `vendor_id` (a partner, next to its main vendor). Times: UTC.
--   crm_vendor_service_conditions   a vendor with an active row gets spin leads automatically only when
--                                   one of the lead's services names one of `keywords` (whole words)
--   crm_assignment_rule_log         every change to either
--
-- Seed = exactly today's settings (checked on production on 2026-12-03: all 2,123 spin leads get the
-- same vendors as with the settings):
--   WEDDING_GIFTS_VENDOR_NAME=Kraftyz, WEDDING_GIFTS_FROM=2026-11-21 00:00 India time (= 2026-11-20
--   18:30 UTC), open-ended, for "Wedding Gifts & Return Gifts"
--   SPIN_VENDOR_SERVICES: Phodeo / OHP: photography, videography; RJ: photography, videography, not interested
-- While a table has no rows, the app uses those settings instead (the fallback), so the code may be
-- deployed before or after this migration. The app's create_all() would also create (not seed) the tables.

-- ── 1. Preview (read only) ─────────────────────────────────────────────
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE()
  AND table_name IN ('crm_partner_rules', 'crm_vendor_service_conditions', 'crm_assignment_rule_log');
SELECT id, name, is_active FROM crm_vendors WHERE name IN ('Kraftyz', 'Phodeo', 'OHP', 'RJ');   -- all 4, active

-- ── 2. Tables ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crm_partner_rules (
    id INTEGER NOT NULL AUTO_INCREMENT,
    keyword VARCHAR(200) NOT NULL,              -- matched in otherWeddingServices, any case
    vendor_id INTEGER NOT NULL,
    active_from DATETIME NOT NULL,              -- UTC, included
    active_to DATETIME,                         -- UTC, excluded; NULL = no end
    created_by INTEGER,                         -- user id (NULL: this migration); no FK: logins can be deleted
    created_at DATETIME NOT NULL,
    updated_by INTEGER,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    INDEX ix_crm_partner_rules_vendor_keyword (vendor_id, keyword),
    CONSTRAINT fk_crm_partner_rules_vendor FOREIGN KEY (vendor_id) REFERENCES crm_vendors (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE IF NOT EXISTS crm_vendor_service_conditions (
    id INTEGER NOT NULL AUTO_INCREMENT,
    vendor_id INTEGER NOT NULL,
    keywords JSON,                              -- ["photography", "videography"]; [] = never automatically
    is_active BOOL NOT NULL,                    -- 0: condition removed (no condition; the row stays)
    created_by INTEGER,
    created_at DATETIME NOT NULL,
    updated_by INTEGER,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_crm_vendor_service_conditions_vendor (vendor_id),
    CONSTRAINT fk_crm_vendor_service_conditions_vendor FOREIGN KEY (vendor_id) REFERENCES crm_vendors (id)
) DEFAULT CHARSET = utf8mb4;

CREATE TABLE IF NOT EXISTS crm_assignment_rule_log (
    id INTEGER NOT NULL AUTO_INCREMENT,
    kind VARCHAR(20) NOT NULL,                  -- partner_rule | service_condition
    rule_id INTEGER,
    vendor_id INTEGER,
    action VARCHAR(20) NOT NULL,                -- created | updated | ended | set | removed
    `before` JSON,
    `after` JSON,
    actor_user_id INTEGER,
    actor_name VARCHAR(100) NOT NULL,
    created_at DATETIME NOT NULL,               -- UTC
    PRIMARY KEY (id),
    INDEX ix_crm_assignment_rule_log_kind (kind),
    INDEX ix_crm_assignment_rule_log_rule_id (rule_id),
    INDEX ix_crm_assignment_rule_log_vendor_id (vendor_id),
    INDEX ix_crm_assignment_rule_log_created_at (created_at)
) DEFAULT CHARSET = utf8mb4;

-- ── 3. Seed today's behaviour (each insert only once) ──────────────────
INSERT INTO crm_partner_rules (keyword, vendor_id, active_from, active_to, created_by, created_at, updated_by, updated_at)
SELECT 'Wedding Gifts & Return Gifts', v.id, '2026-11-20 18:30:00', NULL, NULL, UTC_TIMESTAMP(), NULL, UTC_TIMESTAMP()
FROM crm_vendors v
WHERE v.name = 'Kraftyz'
  AND NOT EXISTS (SELECT 1 FROM crm_partner_rules r WHERE r.vendor_id = v.id
                  AND LOWER(r.keyword) = 'wedding gifts & return gifts');

INSERT INTO crm_vendor_service_conditions (vendor_id, keywords, is_active, created_by, created_at, updated_by, updated_at)
SELECT v.id,
       CASE v.name WHEN 'RJ' THEN JSON_ARRAY('photography', 'videography', 'not interested')
                   ELSE JSON_ARRAY('photography', 'videography') END,
       1, NULL, UTC_TIMESTAMP(), NULL, UTC_TIMESTAMP()
FROM crm_vendors v
WHERE v.name IN ('Phodeo', 'OHP', 'RJ')
  AND NOT EXISTS (SELECT 1 FROM crm_vendor_service_conditions c WHERE c.vendor_id = v.id);

INSERT INTO crm_assignment_rule_log (kind, rule_id, vendor_id, action, `before`, `after`, actor_user_id, actor_name, created_at)
SELECT 'partner_rule', r.id, r.vendor_id, 'created', NULL,
       JSON_OBJECT('keyword', r.keyword, 'vendor_id', r.vendor_id, 'active_from', '2026-11-21T00:00:00+05:30',
                   'active_to', NULL),
       NULL, 'migration', UTC_TIMESTAMP()
FROM crm_partner_rules r
WHERE NOT EXISTS (SELECT 1 FROM crm_assignment_rule_log l WHERE l.kind = 'partner_rule' AND l.rule_id = r.id);

INSERT INTO crm_assignment_rule_log (kind, rule_id, vendor_id, action, `before`, `after`, actor_user_id, actor_name, created_at)
SELECT 'service_condition', c.id, c.vendor_id, 'set', NULL, JSON_OBJECT('keywords', c.keywords), NULL, 'migration',
       UTC_TIMESTAMP()
FROM crm_vendor_service_conditions c
WHERE NOT EXISTS (SELECT 1 FROM crm_assignment_rule_log l WHERE l.kind = 'service_condition' AND l.rule_id = c.id);

-- ── 4. Check ───────────────────────────────────────────────────────────
--   SELECT r.id, r.keyword, v.name, r.active_from, r.active_to FROM crm_partner_rules r JOIN crm_vendors v ON v.id = r.vendor_id;
--     -> 1 row: Wedding Gifts & Return Gifts | Kraftyz | 2026-11-20 18:30:00 | NULL
--   SELECT v.name, c.keywords, c.is_active FROM crm_vendor_service_conditions c JOIN crm_vendors v ON v.id = c.vendor_id;
--     -> Phodeo / OHP ["photography", "videography"], RJ [..., "not interested"], all active
--   GET /api/v1/assignment-rules -> "fallback": {"partner_rules": false, "service_conditions": false}

-- ── Rollback (drops only the new tables; the app falls back to the settings) ─
--   DROP TABLE crm_assignment_rule_log;
--   DROP TABLE crm_vendor_service_conditions;
--   DROP TABLE crm_partner_rules;
