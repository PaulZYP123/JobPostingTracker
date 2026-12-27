ALTER TABLE users ADD COLUMN IF NOT EXISTS target_employment_type TEXT[] NOT NULL DEFAULT '{}';
ALTER TABLE users ADD COLUMN IF NOT EXISTS notification_turned_on BOOLEAN;
UPDATE users SET notification_turned_on = is_active WHERE notification_turned_on IS NULL;
ALTER TABLE users ALTER COLUMN notification_turned_on SET DEFAULT TRUE,
                  ALTER COLUMN notification_turned_on SET NOT NULL;
