CREATE TABLE IF NOT EXISTS companies (
    id VARCHAR(120) PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    career_url VARCHAR(2048) NOT NULL,
    human_review_needed BOOLEAN NOT NULL DEFAULT FALSE,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    UNIQUE KEY uq_companies_name (name),
    INDEX idx_companies_active (is_active)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS subscriptions (
    id VARCHAR(64) PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL,
    company_id VARCHAR(120) NOT NULL,
    target_jobs TEXT NOT NULL COMMENT 'JSON array of target job roles/keywords',
    target_locations TEXT NULL COMMENT 'JSON array of preferred locations',
    include_existing_jobs TINYINT(1) NOT NULL DEFAULT 0 COMMENT '0=only_new after subscribed_at, 1=include existing active jobs',
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    subscribed_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    UNIQUE KEY uq_subscriptions_user_company (user_id, company_id),
    INDEX idx_subscriptions_company_active (company_id, is_active),
    INDEX idx_subscriptions_user_active (user_id, is_active),
    CONSTRAINT fk_subscriptions_company
        FOREIGN KEY (company_id) REFERENCES companies(id)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
