ALTER TABLE companies ADD COLUMN IF NOT EXISTS last_crawled_at BIGINT,
                      ADD COLUMN IF NOT EXISTS last_successful_job_count INTEGER,
                      ADD COLUMN IF NOT EXISTS last_crawl_status VARCHAR(32),
                      ADD COLUMN IF NOT EXISTS last_metadata_run_id VARCHAR(36);

CREATE TABLE IF NOT EXISTS stream_write_receipts (
    key_hash TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response JSONB NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '24 hours')
);
CREATE INDEX IF NOT EXISTS idx_stream_write_expiry ON stream_write_receipts (expires_at);
