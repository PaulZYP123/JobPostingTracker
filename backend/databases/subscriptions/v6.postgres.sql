ALTER TABLE companies ADD COLUMN IF NOT EXISTS last_crawled_at BIGINT,
                      ADD COLUMN IF NOT EXISTS last_successful_job_count INTEGER,
                      ADD COLUMN IF NOT EXISTS last_crawl_status VARCHAR(32);
