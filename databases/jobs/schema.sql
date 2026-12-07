CREATE TABLE IF NOT EXISTS crawl_runs (
    id VARCHAR(36) PRIMARY KEY,
    company_id VARCHAR(120) NOT NULL,
    company_name TEXT NOT NULL,
    career_url VARCHAR(2048) NOT NULL,
    strategy_used VARCHAR(100) NULL,
    status ENUM('running', 'completed', 'partial', 'failed') NOT NULL,
    started_at VARCHAR(40) NOT NULL,
    finished_at VARCHAR(40) NULL,
    discovered_count INT NOT NULL DEFAULT 0,
    created_count INT NOT NULL DEFAULT 0,
    updated_count INT NOT NULL DEFAULT 0,
    unchanged_count INT NOT NULL DEFAULT 0,
    deactivated_count INT NOT NULL DEFAULT 0,
    extraction_failed_count INT NOT NULL DEFAULT 0,
    error_message TEXT NULL,
    INDEX idx_crawl_runs_company_started (company_id, started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS raw_snapshots (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    company_id VARCHAR(120) NOT NULL,
    company_name TEXT NOT NULL,
    unique_key VARCHAR(512) NOT NULL,
    source_job_id VARCHAR(200) NULL,
    canonical_url VARCHAR(2048) NOT NULL,
    content_type ENUM('json', 'html') NOT NULL,
    content_hash CHAR(64) NOT NULL,
    raw_content MEDIUMTEXT NOT NULL,
    fetched_at VARCHAR(40) NOT NULL,
    extraction_status ENUM('pending', 'succeeded', 'failed') NOT NULL,
    extraction_method VARCHAR(100) NULL,
    extraction_error TEXT NULL,
    last_crawl_run_id VARCHAR(36) NULL,
    UNIQUE KEY uq_raw_snapshots_company_key (company_id, unique_key),
    INDEX idx_raw_snapshots_failed (extraction_status, company_id),
    CONSTRAINT fk_raw_snapshots_crawl_run
        FOREIGN KEY (last_crawl_run_id) REFERENCES crawl_runs(id)
        ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS jobs (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    company_id VARCHAR(120) NOT NULL,
    company_name TEXT NOT NULL COMMENT 'JSON array of company names',
    target_job TEXT NOT NULL COMMENT 'JSON array of target job roles/titles',
    unique_key VARCHAR(512) NOT NULL,
    source_job_id VARCHAR(200) NULL,
    canonical_url VARCHAR(2048) NOT NULL,
    title VARCHAR(300) NOT NULL,
    location VARCHAR(300) NULL,
    department VARCHAR(200) NULL,
    employment_type VARCHAR(100) NULL,
    description_snippet TEXT NULL,
    details_json LONGTEXT NOT NULL,
    content_hash CHAR(64) NOT NULL,
    extraction_method VARCHAR(100) NOT NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    posted_at VARCHAR(100) NULL,
    first_seen_at VARCHAR(40) NOT NULL,
    last_seen_at VARCHAR(40) NOT NULL,
    content_updated_at VARCHAR(40) NOT NULL,
    last_crawl_run_id VARCHAR(36) NULL,
    UNIQUE KEY uq_jobs_company_key (company_id, unique_key),
    INDEX idx_jobs_company_active (company_id, is_active),
    INDEX idx_jobs_first_seen (first_seen_at),
    CONSTRAINT fk_jobs_crawl_run
        FOREIGN KEY (last_crawl_run_id) REFERENCES crawl_runs(id)
        ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
