CREATE TABLE IF NOT EXISTS users (
    id VARCHAR(64) PRIMARY KEY,
    email VARCHAR(320) NOT NULL UNIQUE,
    display_name VARCHAR(200) NULL,
    timezone VARCHAR(64) NOT NULL DEFAULT 'America/New_York',
    digest_hour TINYINT NOT NULL DEFAULT 10,
    new_subscriber_policy ENUM('only_new', 'include_existing') NOT NULL DEFAULT 'only_new',
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    last_notified_at BIGINT NULL,
    target_titles TEXT NULL,
    locations TEXT NULL,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    INDEX idx_users_active (is_active)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS notification_digests (
    id VARCHAR(64) PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL,
    scheduled_for VARCHAR(40) NOT NULL,
    status ENUM('pending', 'sent', 'failed', 'ambiguous') NOT NULL DEFAULT 'pending',
    provider_message_id VARCHAR(255) NULL,
    error_message TEXT NULL,
    created_at BIGINT NOT NULL,
    sent_at BIGINT NULL,
    INDEX idx_digests_user_status (user_id, status),
    CONSTRAINT fk_digests_user
        FOREIGN KEY (user_id) REFERENCES users(id)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS notification_digest_jobs (
    digest_id VARCHAR(64) NOT NULL,
    company_id VARCHAR(120) NOT NULL,
    job_unique_key VARCHAR(512) NOT NULL,
    PRIMARY KEY (digest_id, company_id, job_unique_key),
    CONSTRAINT fk_digest_jobs_digest
        FOREIGN KEY (digest_id) REFERENCES notification_digests(id)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS auth_google_identities (
    subject_hash CHAR(64) PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL UNIQUE,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS auth_google_logins (
    credential_hash CHAR(64) PRIMARY KEY,
    expires_at BIGINT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
