CREATE TABLE IF NOT EXISTS companies (
    id VARCHAR(120) PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    career_url VARCHAR(2048) NOT NULL,
    human_review_needed BOOLEAN NOT NULL DEFAULT FALSE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_companies_active
    ON companies (is_active);

ALTER TABLE companies ADD COLUMN IF NOT EXISTS human_review_needed BOOLEAN NOT NULL DEFAULT FALSE;

CREATE UNIQUE INDEX IF NOT EXISTS uq_companies_name
    ON companies (LOWER(BTRIM(name)));

CREATE TABLE IF NOT EXISTS subscriptions (
    id VARCHAR(64) PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL,
    company_id VARCHAR(120) NOT NULL,
    target_jobs TEXT NOT NULL,
    target_locations TEXT,
    include_existing_jobs BOOLEAN NOT NULL DEFAULT FALSE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    subscribed_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    CONSTRAINT uq_subscriptions_user_company UNIQUE (user_id, company_id),
    CONSTRAINT fk_subscriptions_company
        FOREIGN KEY (company_id) REFERENCES companies(id)
        ON DELETE CASCADE
);

ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS target_locations TEXT;

CREATE INDEX IF NOT EXISTS idx_subscriptions_company_active
    ON subscriptions (company_id, is_active);

CREATE INDEX IF NOT EXISTS idx_subscriptions_user_active
    ON subscriptions (user_id, is_active);
