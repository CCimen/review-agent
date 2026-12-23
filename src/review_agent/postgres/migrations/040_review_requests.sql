-- A run keeps its original trigger. Several explicit commands can share it.
CREATE TABLE review_agent.review_requests (
    request_key TEXT PRIMARY KEY CHECK (btrim(request_key) <> '' AND char_length(request_key) <= 500),
    review_run_id BIGINT NOT NULL REFERENCES review_agent.review_runs(id)
);

INSERT INTO review_agent.review_requests (request_key, review_run_id)
SELECT request_key, id FROM review_agent.review_runs;

-- A retained promotion is the only historical record linking an additional
-- comment to a run. Keep direct triggers authoritative and skip ambiguous data.
INSERT INTO review_agent.review_requests (request_key, review_run_id)
SELECT 'github:issue-comment:' || (promotion_json ->> 'comment_id'), min(review_run_id)
FROM review_agent.documentation_admissions
WHERE trigger_kind = 'automatic'
  AND promotion_json ->> 'event' = 'issue_comment'
  AND jsonb_typeof(promotion_json -> 'comment_id') = 'number'
  AND (promotion_json ->> 'comment_id') ~ '^[1-9][0-9]{0,18}$'
GROUP BY promotion_json ->> 'comment_id'
HAVING count(*) = 1
ON CONFLICT (request_key) DO NOTHING;
