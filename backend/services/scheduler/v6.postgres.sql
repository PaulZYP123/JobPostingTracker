-- V6 additive schema extensions for durable Cloud Scheduler dispatch slots.
ALTER TABLE schedule_triggers
    ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'completed',
    ADD COLUMN IF NOT EXISTS scheduled_for_unix BIGINT NULL,
    ADD COLUMN IF NOT EXISTS last_cursor VARCHAR(255) NULL,
    ADD COLUMN IF NOT EXISTS total_considered INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS completed_at BIGINT NULL,
    ADD COLUMN IF NOT EXISTS updated_at BIGINT NULL;

ALTER TABLE schedule_triggers
    DROP CONSTRAINT IF EXISTS schedule_triggers_trigger_type_check;

ALTER TABLE schedule_triggers
    ADD CONSTRAINT schedule_triggers_trigger_type_check
    CHECK (trigger_type IN ('crawl', 'digest', 'recovery'));

CREATE INDEX IF NOT EXISTS idx_schedule_triggers_status
    ON schedule_triggers (status, updated_at);
