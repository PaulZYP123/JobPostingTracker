CREATE TABLE IF NOT EXISTS crawl_runs (
    id VARCHAR(36) PRIMARY KEY,
    company_id VARCHAR(120) NOT NULL,
    company_name TEXT NOT NULL,
    career_url VARCHAR(2048) NOT NULL,
    strategy_used VARCHAR(100) NULL,
    status VARCHAR(16) NOT NULL CHECK (status IN ('running', 'completed', 'partial', 'failed')),
    started_at BIGINT NOT NULL,
    finished_at BIGINT NULL,
    discovered_count INT NOT NULL DEFAULT 0,
    created_count INT NOT NULL DEFAULT 0,
    updated_count INT NOT NULL DEFAULT 0,
    unchanged_count INT NOT NULL DEFAULT 0,
    deactivated_count INT NOT NULL DEFAULT 0,
    extraction_failed_count INT NOT NULL DEFAULT 0,
    error_message TEXT NULL
);

CREATE INDEX IF NOT EXISTS idx_crawl_runs_company_started
    ON crawl_runs (company_id, started_at);

CREATE TABLE IF NOT EXISTS raw_snapshots (
    id BIGSERIAL PRIMARY KEY,
    company_id VARCHAR(120) NOT NULL,
    company_name TEXT NOT NULL,
    unique_key VARCHAR(512) NOT NULL,
    source_job_id VARCHAR(200) NULL,
    canonical_url VARCHAR(2048) NOT NULL,
    content_type VARCHAR(16) NOT NULL CHECK (content_type IN ('json', 'html')),
    content_hash CHAR(64) NOT NULL,
    raw_content TEXT NOT NULL,
    fetched_at BIGINT NOT NULL,
    extraction_status VARCHAR(16) NOT NULL CHECK (extraction_status IN ('pending', 'succeeded', 'failed')),
    extraction_method VARCHAR(100) NULL,
    extraction_error TEXT NULL,
    last_crawl_run_id VARCHAR(36) NULL,
    CONSTRAINT uq_raw_snapshots_company_key UNIQUE (company_id, unique_key),
    CONSTRAINT fk_raw_snapshots_crawl_run
        FOREIGN KEY (last_crawl_run_id) REFERENCES crawl_runs(id)
        ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_raw_snapshots_failed
    ON raw_snapshots (extraction_status, company_id);

CREATE TABLE IF NOT EXISTS jobs (
    id BIGSERIAL PRIMARY KEY,
    company_id VARCHAR(120) NOT NULL,
    company_name TEXT NOT NULL,
    target_job TEXT NOT NULL,
    unique_key VARCHAR(512) NOT NULL,
    source_job_id VARCHAR(200) NULL,
    canonical_url VARCHAR(2048) NOT NULL,
    title VARCHAR(300) NOT NULL,
    location VARCHAR(300) NULL,
    department VARCHAR(200) NULL,
    employment_type VARCHAR(100) NULL,
    description_snippet TEXT NULL,
    details_json TEXT NOT NULL,
    content_hash CHAR(64) NOT NULL,
    extraction_method VARCHAR(100) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    posted_at BIGINT NULL,
    first_seen_at BIGINT NOT NULL,
    last_seen_at BIGINT NOT NULL,
    content_updated_at BIGINT NOT NULL,
    last_crawl_run_id VARCHAR(36) NULL,
    CONSTRAINT uq_jobs_company_key UNIQUE (company_id, unique_key),
    CONSTRAINT fk_jobs_crawl_run
        FOREIGN KEY (last_crawl_run_id) REFERENCES crawl_runs(id)
        ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_company_active
    ON jobs (company_id, is_active);

CREATE INDEX IF NOT EXISTS idx_jobs_first_seen
    ON jobs (first_seen_at);
