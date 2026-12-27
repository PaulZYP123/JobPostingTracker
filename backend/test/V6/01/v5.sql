-- Synthetic V5 snapshot. All identifiers and addresses are fictitious.
INSERT INTO users (id,email,is_active,target_titles,locations,last_notified_at,created_at,updated_at)
VALUES ('u1','one@example.invalid',true,'["Engineer"]','["Toronto"]',1700000100,1,2),
       ('u2','two@example.invalid',false,'[]','[]',NULL,1,2);
INSERT INTO companies (id,name,career_url,human_review_needed,created_at,updated_at)
VALUES ('c1','Example','https://example.invalid/jobs',true,1,2);
INSERT INTO subscriptions (id,user_id,company_id,target_jobs,is_active,subscribed_at,updated_at)
VALUES ('s1','u1','c1','["Engineer"]',true,1,2), ('s2','u2','c1','[]',false,1,2);
INSERT INTO jobs (company_id,company_name,target_job,unique_key,canonical_url,title,employment_type,
                  details_json,content_hash,extraction_method,first_seen_at,last_seen_at,content_updated_at)
VALUES ('c1','["Example"]','[]','j1','https://example.invalid/1','Engineer','Full-time',
        '{}',repeat('a',64),'feed',1,2,2);
INSERT INTO notification_digests (id,user_id,scheduled_for,status,provider_message_id,created_at,sent_at)
VALUES ('d1','u1','slot1','sent','accepted-1',1,1700000100);
INSERT INTO notification_digest_jobs VALUES ('d1','c1','j1');
INSERT INTO crawl_tasks (task_key,company_id,schedule_date,payload_json,available_at,created_at,updated_at)
VALUES ('crawl1','c1','2026-12-01','{}',1,1,1);
INSERT INTO notification_tasks (task_key,user_id,digest_key,digest_id,payload_json,available_at,created_at,updated_at)
VALUES ('notify2','u1','slot2','d2','{}',1,1,1);
