CREATE TABLE IF NOT EXISTS crawl_tasks (
    id BIGSERIAL PRIMARY KEY,
    task_key VARCHAR(255) NOT NULL,
    company_id VARCHAR(120) NOT NULL,
    schedule_date VARCHAR(20) NOT NULL,
    payload_json TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    available_at BIGINT NOT NULL,
    lease_until BIGINT NULL,
    worker_id VARCHAR(120) NULL,
    crawl_run_id VARCHAR(36) NULL,
    crawl_status VARCHAR(32) NULL,
    last_error TEXT NULL,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    completed_at BIGINT NULL,
    CONSTRAINT uq_crawl_task_key UNIQUE (task_key)
);

CREATE INDEX IF NOT EXISTS idx_crawl_tasks_claim
    ON crawl_tasks (status, available_at);

CREATE INDEX IF NOT EXISTS idx_crawl_tasks_lease
    ON crawl_tasks (status, lease_until);

CREATE TABLE IF NOT EXISTS notification_tasks (
    id BIGSERIAL PRIMARY KEY,
    task_key VARCHAR(255) NOT NULL,
    user_id VARCHAR(64) NOT NULL,
    digest_key VARCHAR(64) NOT NULL,
    digest_id VARCHAR(128) NOT NULL,
    payload_json TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    available_at BIGINT NOT NULL,
    lease_until BIGINT NULL,
    worker_id VARCHAR(120) NULL,
    delivery_status VARCHAR(64) NULL,
    last_error TEXT NULL,
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    completed_at BIGINT NULL,
    CONSTRAINT uq_notification_task_key UNIQUE (task_key)
);

CREATE INDEX IF NOT EXISTS idx_notification_tasks_claim
    ON notification_tasks (status, available_at);

CREATE INDEX IF NOT EXISTS idx_notification_tasks_lease
    ON notification_tasks (status, lease_until);

CREATE TABLE IF NOT EXISTS schedule_triggers (
    trigger_key VARCHAR(128) PRIMARY KEY,
    trigger_type VARCHAR(16) NOT NULL CHECK (trigger_type IN ('crawl', 'digest')),
    schedule_date VARCHAR(20) NOT NULL,
    timezone VARCHAR(64) NOT NULL,
    enqueued_count INT NOT NULL DEFAULT 0,
    triggered_at BIGINT NOT NULL
);
