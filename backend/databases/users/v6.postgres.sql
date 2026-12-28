ALTER TABLE users ADD COLUMN IF NOT EXISTS target_employment_type TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE users ADD COLUMN IF NOT EXISTS notification_turned_on BOOLEAN;
UPDATE users SET notification_turned_on = is_active WHERE notification_turned_on IS NULL;
ALTER TABLE users ALTER COLUMN notification_turned_on SET DEFAULT TRUE,
                  ALTER COLUMN notification_turned_on SET NOT NULL;

CREATE TABLE IF NOT EXISTS stream_write_receipts (
    key_hash TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response JSONB NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '24 hours')
);
CREATE INDEX IF NOT EXISTS idx_stream_write_expiry ON stream_write_receipts (expires_at);
