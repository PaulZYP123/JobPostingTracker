ALTER TABLE jobs ADD COLUMN IF NOT EXISTS employment_type VARCHAR(100);

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS locations TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS qualifications TEXT;
UPDATE jobs SET locations=string_to_array(location, ' | ')
 WHERE location IS NOT NULL AND location <> '' AND cardinality(locations)=0;

-- Keep workflow data with jobs so staging and task intent share one transaction.
CREATE TABLE IF NOT EXISTS blueprints (
    blueprint_id BIGSERIAL PRIMARY KEY,
    company_id VARCHAR(120) NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    blueprint_json JSONB NOT NULL CHECK (jsonb_typeof(blueprint_json) = 'object'),
    status TEXT NOT NULL CHECK (status IN ('candidate','active','inactive','failed')),
    fail_count INTEGER NOT NULL DEFAULT 0 CHECK (fail_count >= 0),
    UNIQUE (company_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_blueprint ON blueprints(company_id)
    WHERE status = 'active';

ALTER TABLE crawl_runs
    ADD COLUMN IF NOT EXISTS blueprint_version INTEGER,
    ADD COLUMN IF NOT EXISTS batch_number INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS checkpoint JSONB,
    ADD COLUMN IF NOT EXISTS verification_status TEXT
        CHECK (verification_status IN ('COMPLETE','PARTIAL','INVALID','CONFIRMED_EMPTY')),
    ADD COLUMN IF NOT EXISTS reconciled_at BIGINT;

-- The run already contains the outcome, count and timestamp needed by the site DB.
CREATE TABLE IF NOT EXISTS pending_site_metadata (
    sequence_id BIGSERIAL PRIMARY KEY,
    run_id VARCHAR(36) UNIQUE NOT NULL REFERENCES crawl_runs(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS crawl_run_company ON crawl_runs(company_id, id);

CREATE TABLE IF NOT EXISTS company_leases (
    company_id VARCHAR(120) PRIMARY KEY,
    run_id VARCHAR(36) NOT NULL,
    owner UUID UNIQUE NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    FOREIGN KEY (company_id,run_id) REFERENCES crawl_runs(company_id,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS staged_jobs (
    run_id VARCHAR(36) REFERENCES crawl_runs(id) ON DELETE CASCADE,
    canonical_url VARCHAR(2048) NOT NULL CHECK (btrim(canonical_url) <> ''),
    payload JSONB NOT NULL,
    PRIMARY KEY (run_id, canonical_url)
);
CREATE TABLE IF NOT EXISTS pending_work (
    operation_id VARCHAR(36) REFERENCES crawl_runs(id) ON DELETE CASCADE,
    batch_number INTEGER NOT NULL,
    request JSONB NOT NULL,
    submitted_at TIMESTAMPTZ,
    PRIMARY KEY (operation_id, batch_number)
);
