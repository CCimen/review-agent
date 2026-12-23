-- Older readers reject unknown settings JSON keys. Keep dispatch policy on
-- the same revision and default earlier revisions and older writers to one.
ALTER TABLE review_agent.deployment_settings
    ADD COLUMN repository_concurrency SMALLINT NOT NULL DEFAULT 1
        CHECK (repository_concurrency IN (1, 2));
