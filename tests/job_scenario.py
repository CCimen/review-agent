from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import psycopg

from review_agent.domain.model_connections import SHARED_CONNECTION_ID
from review_agent.domain.review import ReviewPurpose, resolve_review_subject
from review_agent.postgres import jobs, registry, review_runs as postgres_review_runs
from review_agent.postgres.runtime import PostgreSQLRuntime
from review_agent.review import contract as review_contract, runs as review_runs
from tests.review_scenario import TEST_REVIEW_CONTRACT

ACTIVE_JOB_LIMIT = 100
PRIORITY_AGING_INTERVAL = timedelta(minutes=15)


@dataclass(frozen=True, slots=True)
class JobScenario:
    runtime: PostgreSQLRuntime
    contract: review_contract.ReviewContract = TEST_REVIEW_CONTRACT

    def pull_request(
        self, *, provider_id: int, number: int, full_name: str | None = None,
    ) -> registry.PullRequest:
        with self.runtime.transaction() as connection:
            repository = registry.ensure_repository(
                connection,
                registry.RepositoryDefinition(
                    provider="github",
                    provider_repository_id=provider_id,
                    full_name=full_name or f"team/service-{provider_id}",
                ),
            )
            return registry.ensure_pull_request(connection, repository.id, number)

    def subject(
        self,
        pull_request: registry.PullRequest,
        *,
        head_character: str,
        purpose: ReviewPurpose = ReviewPurpose.CODE,
        model_route: review_contract.ModelRoute | None = None,
    ) -> registry.ReviewSubject:
        definition = resolve_review_subject(
            base_sha="b" * 40,
            head_sha=head_character * 40,
            policy_revision="profile@1",
            resolved_config_schema_version=2,
            resolved_config=review_contract.resolved_config(
                self.contract, model_route=model_route
            ),
            purpose=purpose,
        )
        with self.runtime.transaction() as connection:
            return registry.create_or_get_subject(
                connection, pull_request.id, definition
            )

    def accept_job(
        self,
        pull_request: registry.PullRequest,
        subject: registry.ReviewSubject,
        *,
        request_key: str,
        priority: int = 0,
        max_attempts: int = 3,
    ) -> tuple[postgres_review_runs.RunStart, jobs.JobEnqueue]:
        with self.runtime.transaction() as connection:
            run = review_runs.start_run_in_transaction(
                connection,
                pull_request_id=pull_request.id,
                review_subject_id=subject.id,
                request_key=request_key,
            )
            job = jobs.enqueue_run(
                connection,
                review_run_id=run.run.id,
                priority=priority,
                max_attempts=max_attempts,
                active_job_limit=ACTIVE_JOB_LIMIT,
            )
        return run, job

    def queued_job(self, *, suffix: int) -> jobs.ReviewJob:
        pull = self.pull_request(
            provider_id=9000 + suffix, number=suffix, full_name=f"team/run-actions-{suffix}",
        )
        subject = self.subject(pull, head_character="c")
        _, enqueued = self.accept_job(pull, subject, request_key=f"github:manual:run-actions-{suffix}")
        assert isinstance(enqueued, jobs.EnqueuedJob)
        return enqueued.job

    @staticmethod
    def claim_job(
        connection: psycopg.Connection[tuple[object, ...]],
        *,
        lease_owner: str,
        lease_duration: timedelta,
    ) -> jobs.ReviewJob | None:
        return jobs.claim_next_job(
            connection,
            lease_owner=lease_owner,
            lease_duration=lease_duration,
            priority_aging_interval=PRIORITY_AGING_INTERVAL,
        )

    @staticmethod
    def shared_reservations(connection: psycopg.Connection[tuple[object, ...]]) -> int:
        row = connection.execute(
            """SELECT count(*) FROM review_agent.model_executions
               WHERE connection_id = %s AND finished_at IS NULL""",
            (SHARED_CONNECTION_ID,),
        ).fetchone()
        assert row is not None and isinstance(row[0], int)
        return row[0]
