-- Rerun scheduling and authorization both need to detect ambiguous owners.
CREATE INDEX publication_parts_check_run_idx
    ON review_agent.publication_parts (external_id)
    WHERE part_type = 'check_run' AND external_id IS NOT NULL;
