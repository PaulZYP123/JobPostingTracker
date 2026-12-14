CREATE TABLE IF NOT EXISTS users (
    id VARCHAR(64) PRIMARY KEY,
    email VARCHAR(320) NOT NULL UNIQUE,
    display_name VARCHAR(200) NULL,
    timezone VARCHAR(64) NOT NULL DEFAULT 'America/New_York',
    digest_hour SMALLINT NOT NULL DEFAULT 10 CHECK (digest_hour >= 0 AND digest_hour <= 23),
    new_subscriber_policy VARCHAR(32) NOT NULL DEFAULT 'only_new'
        CHECK (new_subscriber_policy IN ('only_new', 'include_existing')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_notified_at BIGINT NULL,
    target_titles TEXT NULL,
    locations TEXT NULL,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL
);

ALTER TABLE users ADD COLUMN IF NOT EXISTS target_titles TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS locations TEXT;

CREATE INDEX IF NOT EXISTS idx_users_active
    ON users (is_active);

CREATE TABLE IF NOT EXISTS notification_digests (
    id VARCHAR(64) PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL,
    scheduled_for VARCHAR(40) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sent', 'failed', 'ambiguous')),
    provider_message_id VARCHAR(255) NULL,
    error_message TEXT NULL,
    created_at BIGINT NOT NULL,
    sent_at BIGINT NULL,
    CONSTRAINT fk_digests_user
        FOREIGN KEY (user_id) REFERENCES users(id)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_digests_user_status
    ON notification_digests (user_id, status);

CREATE TABLE IF NOT EXISTS notification_digest_jobs (
    digest_id VARCHAR(64) NOT NULL,
    company_id VARCHAR(120) NOT NULL,
    job_unique_key VARCHAR(512) NOT NULL,
    PRIMARY KEY (digest_id, company_id, job_unique_key),
    CONSTRAINT fk_digest_jobs_digest
        FOREIGN KEY (digest_id) REFERENCES notification_digests(id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS auth_google_identities (
    subject_hash CHAR(64) PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL UNIQUE,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS auth_google_logins (
    credential_hash CHAR(64) PRIMARY KEY,
    expires_at BIGINT NOT NULL
);
