CREATE TABLE IF NOT EXISTS crawl_tasks (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    task_key VARCHAR(255) NOT NULL,
    company_id VARCHAR(120) NOT NULL,
    schedule_date VARCHAR(20) NOT NULL,
    payload_json LONGTEXT NOT NULL,
    status ENUM('pending', 'processing', 'completed', 'failed') NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    available_at VARCHAR(40) NOT NULL,
    lease_until VARCHAR(40) NULL,
    worker_id VARCHAR(120) NULL,
    crawl_run_id VARCHAR(36) NULL,
    crawl_status VARCHAR(32) NULL,
    last_error TEXT NULL,
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    completed_at VARCHAR(40) NULL,
    UNIQUE KEY uq_crawl_task_key (task_key),
    INDEX idx_crawl_tasks_claim (status, available_at),
    INDEX idx_crawl_tasks_lease (status, lease_until)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS notification_tasks (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    task_key VARCHAR(255) NOT NULL,
    user_id VARCHAR(64) NOT NULL,
    digest_key VARCHAR(64) NOT NULL,
    digest_id VARCHAR(128) NOT NULL,
    payload_json LONGTEXT NOT NULL,
    status ENUM('pending', 'processing', 'completed', 'failed') NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL DEFAULT 3,
    available_at VARCHAR(40) NOT NULL,
    lease_until VARCHAR(40) NULL,
    worker_id VARCHAR(120) NULL,
    delivery_status VARCHAR(64) NULL,
    last_error TEXT NULL,
    created_at VARCHAR(40) NOT NULL,
    updated_at VARCHAR(40) NOT NULL,
    completed_at VARCHAR(40) NULL,
    UNIQUE KEY uq_notification_task_key (task_key),
    INDEX idx_notification_tasks_claim (status, available_at),
    INDEX idx_notification_tasks_lease (status, lease_until)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS schedule_triggers (
    trigger_key VARCHAR(128) PRIMARY KEY,
    trigger_type ENUM('crawl', 'digest') NOT NULL,
    schedule_date VARCHAR(20) NOT NULL,
    timezone VARCHAR(64) NOT NULL,
    enqueued_count INT NOT NULL DEFAULT 0,
    triggered_at VARCHAR(40) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
