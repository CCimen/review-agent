-- Limit the rerun ordering barrier to deliveries whose PR is still unknown.
CREATE INDEX github_webhook_unresolved_review_idx
    ON review_agent.github_webhook_deliveries (
        provider_repository_id, review_purpose, available_at, id
    )
    WHERE status = 'received' AND command_category = 'review'
      AND pr_number IS NULL AND attempt_count < max_attempts;
