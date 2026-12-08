-- CRM MySQL migration: branch -> vendor rules with dates, edited by admins in the CRM
-- (app/services/assignment_rules.py, API /api/v1/assignment-rules/branch-vendor-rules). Do not run against
-- the read-only Spin workflow PostgreSQL database. Run ONCE on the shared CRM database, with or after the
-- new code. Needs crm_assignment_rule_log (migrations/2026-12-03_assignment_rules.sql, or the app's
-- create_all(); on production it existed, empty, on 2026-12-04). Only creates one table and adds rows: no
-- existing table or row changes (crm_branches.vendor_id stays as it is: the fallback where no rule applies).
--
--   crm_branch_vendor_rules   a spin lead from `branch_id` whose received date (workflow created_at, or the
--                             upload's Created) is in [active_from, active_to) has `vendor_id` as its branch
--                             vendor. Times: UTC. active_from NULL = from the beginning, active_to NULL = no
--                             end. One rule per branch at any time. Service conditions still apply
--                             (Phodeo / OHP: photography, videography; RJ: also not interested), and
--                             partner rules (Kraftyz) still add their vendor.
--
-- Seed (production checked on 2026-12-04: every branch has its vendor set on the Branches page):
--   until 5 Dec 2026 00:00 India time (= 2026-12-04 18:30:00 UTC): today's mapping
--     1 Chamrajpet RJ · 2 HSR Layout, 3 Hoodi(whitefield), 4 Jayanagar, 5 Bommasandra, 6 Sahakar Nagar
--     Phodeo · 7 Hyderabad - Kondhapur, 8 Visakhapatnam, 9 Hubballi, 10 Mysore, 11 Chitradurga,
--     12 Banjara Hills Hyderabad OHP
--   from 5 Dec 2026 00:00 India time: Bommasandra, Hoodi, Jayanagar -> Phodeo; HSR Layout, Sahakar Nagar
--     -> OHP; Chamrajpet -> RJ (RJ: no other branch); every other branch keeps its vendor.
--   So: HSR Layout and Sahakar Nagar get two rows (Phodeo until 5 Dec, OHP from 5 Dec); every other
--   branch one open-ended row with its vendor. Leads received before 5 Dec keep their vendors (checked on
--   production data: all 2,153 spin leads get the same vendors with these rows as today).
-- Safe to run before or after 5 Dec: the rows are dated. While the table has no rows the app uses the
-- Branches page vendors (today's behaviour), so the 5 Dec change happens only once this has run.

-- ── 1. Preview (read only) ─────────────────────────────────────────────
SELECT b.id, b.name, b.is_active, v.name AS vendor
FROM crm_branches b LEFT JOIN crm_vendors v ON v.id = b.vendor_id
ORDER BY b.id;
--   expect 1 Chamrajpet RJ · 2 HSR Layout, 3 Hoodi(whitefield), 4 Jayanagar, 5 Bommasandra, 6 Sahakar Nagar
--   Phodeo · 7-12 OHP. A branch of 1, 3, 4, 5 whose vendor differs from the list above is NOT seeded
--   (step 3a), and step 4 shows it: give it rules in the CRM instead.
SELECT id, name, is_active FROM crm_vendors WHERE name IN ('Phodeo', 'OHP', 'RJ');   -- all 3, active
SELECT table_name FROM information_schema.tables
WHERE table_schema = DATABASE() AND table_name IN ('crm_branch_vendor_rules', 'crm_assignment_rule_log');

-- ── 2. Table ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crm_branch_vendor_rules (
    id INTEGER NOT NULL AUTO_INCREMENT,
    branch_id INTEGER NOT NULL,
    vendor_id INTEGER NOT NULL,
    active_from DATETIME,                       -- UTC, included; NULL = from the beginning
    active_to DATETIME,                         -- UTC, excluded; NULL = no end
    created_by INTEGER,                         -- user id (NULL: this migration); no FK: logins can be deleted
    created_at DATETIME NOT NULL,
    updated_by INTEGER,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    INDEX ix_crm_branch_vendor_rules_branch_from (branch_id, active_from),
    INDEX ix_crm_branch_vendor_rules_vendor_id (vendor_id),
    CONSTRAINT fk_crm_branch_vendor_rules_branch FOREIGN KEY (branch_id) REFERENCES crm_branches (id),
    CONSTRAINT fk_crm_branch_vendor_rules_vendor FOREIGN KEY (vendor_id) REFERENCES crm_vendors (id)
) DEFAULT CHARSET = utf8mb4;

-- ── 3. Seed (only branches without rules: running it twice adds nothing) ─
-- 3a. Chamrajpet (RJ), Hoodi, Jayanagar, Bommasandra (Phodeo): their vendor before and after 5 Dec,
--     one open-ended row; only when the branch's vendor is that one today.
INSERT INTO crm_branch_vendor_rules (branch_id, vendor_id, active_from, active_to, created_by, created_at, updated_by, updated_at)
SELECT b.id, b.vendor_id, NULL, NULL, NULL, UTC_TIMESTAMP(), NULL, UTC_TIMESTAMP()
FROM crm_branches b
JOIN crm_vendors v ON v.id = b.vendor_id
WHERE ((b.id = 1 AND v.name = 'RJ') OR (b.id IN (3, 4, 5) AND v.name = 'Phodeo'))
  AND NOT EXISTS (SELECT 1 FROM crm_branch_vendor_rules r WHERE r.branch_id = b.id);

-- 3b. Every other branch with a vendor, except HSR Layout (2) and Sahakar Nagar (6): keeps its vendor,
--     one open-ended row.
INSERT INTO crm_branch_vendor_rules (branch_id, vendor_id, active_from, active_to, created_by, created_at, updated_by, updated_at)
SELECT b.id, b.vendor_id, NULL, NULL, NULL, UTC_TIMESTAMP(), NULL, UTC_TIMESTAMP()
FROM crm_branches b
WHERE b.vendor_id IS NOT NULL
  AND b.id NOT IN (1, 2, 3, 4, 5, 6)
  AND NOT EXISTS (SELECT 1 FROM crm_branch_vendor_rules r WHERE r.branch_id = b.id);

-- 3c. HSR Layout (2) and Sahakar Nagar (6): today's vendor until 5 Dec 00:00 India time ...
INSERT INTO crm_branch_vendor_rules (branch_id, vendor_id, active_from, active_to, created_by, created_at, updated_by, updated_at)
SELECT b.id, b.vendor_id, NULL, '2026-12-04 18:30:00', NULL, UTC_TIMESTAMP(), NULL, UTC_TIMESTAMP()
FROM crm_branches b
WHERE b.id IN (2, 6) AND b.vendor_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM crm_branch_vendor_rules r WHERE r.branch_id = b.id);

-- ... and OHP from then on (only where the row above was added)
INSERT INTO crm_branch_vendor_rules (branch_id, vendor_id, active_from, active_to, created_by, created_at, updated_by, updated_at)
SELECT b.id, v.id, '2026-12-04 18:30:00', NULL, NULL, UTC_TIMESTAMP(), NULL, UTC_TIMESTAMP()
FROM crm_branches b
JOIN crm_vendors v ON v.name = 'OHP'
WHERE b.id IN (2, 6)
  AND EXISTS (SELECT 1 FROM crm_branch_vendor_rules r WHERE r.branch_id = b.id
              AND r.active_from IS NULL AND r.active_to = '2026-12-04 18:30:00')
  AND NOT EXISTS (SELECT 1 FROM crm_branch_vendor_rules r WHERE r.branch_id = b.id
                  AND r.active_from = '2026-12-04 18:30:00');

-- 3d. The log (kind branch_vendor, by "migration")
INSERT INTO crm_assignment_rule_log (kind, rule_id, vendor_id, action, `before`, `after`, actor_user_id, actor_name, created_at)
SELECT 'branch_vendor', r.id, r.vendor_id, 'created', NULL,
       JSON_OBJECT('branch_id', r.branch_id, 'vendor_id', r.vendor_id,
                   'active_from', IF(r.active_from IS NULL, NULL, '2026-12-05T00:00:00+05:30'),
                   'active_to', IF(r.active_to IS NULL, NULL, '2026-12-05T00:00:00+05:30')),
       NULL, 'migration', UTC_TIMESTAMP()
FROM crm_branch_vendor_rules r
WHERE r.created_by IS NULL
  AND NOT EXISTS (SELECT 1 FROM crm_assignment_rule_log l WHERE l.kind = 'branch_vendor' AND l.rule_id = r.id);

-- ── 4. Check ───────────────────────────────────────────────────────────
--   SELECT r.id, b.name, v.name, r.active_from, r.active_to
--   FROM crm_branch_vendor_rules r JOIN crm_branches b ON b.id = r.branch_id JOIN crm_vendors v ON v.id = r.vendor_id
--   ORDER BY r.branch_id, r.active_from IS NOT NULL, r.active_from;
--     -> 14 rows: one per branch with NULL / NULL, except
--        HSR Layout     Phodeo  NULL                 2026-12-04 18:30:00
--        HSR Layout     OHP     2026-12-04 18:30:00  NULL
--        Sahakar Nagar  Phodeo  NULL                 2026-12-04 18:30:00
--        Sahakar Nagar  OHP     2026-12-04 18:30:00  NULL
--   SELECT b.id, b.name FROM crm_branches b
--   WHERE NOT EXISTS (SELECT 1 FROM crm_branch_vendor_rules r WHERE r.branch_id = b.id);   -> no rows
--   SELECT COUNT(*) FROM crm_assignment_rule_log WHERE kind = 'branch_vendor';             -> 14
--   GET /api/v1/branches -> HSR Layout / Sahakar Nagar: vendor Phodeo (until 5 Dec), next_vendor_change OHP
--   from 2026-12-05T00:00:00+05:30; from 5 Dec: vendor OHP

-- ── Rollback (back to the Branches page vendors for every lead) ────────
--   DELETE FROM crm_assignment_rule_log WHERE kind = 'branch_vendor';
--   DROP TABLE crm_branch_vendor_rules;
