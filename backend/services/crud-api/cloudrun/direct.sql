CREATE TABLE IF NOT EXISTS crud_replays (
    key text PRIMARY KEY,
    fingerprint text NOT NULL,
    status integer NOT NULL,
    body text NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS crud_replays_expiry ON crud_replays(expires_at);
