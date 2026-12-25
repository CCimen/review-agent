from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = ROOT / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.domain import failure_codes  # noqa: E402
from review_agent.operations import inspection  # noqa: E402
from review_agent.review import (  # noqa: E402
    contract as review_contract,
    diff_cache,
    parts as review_parts,
    runs as review_runs,
    source_initialization as review_source_initialization,
    tool_runtime,
)
from review_agent.github.source import ReviewSourceBytes  # noqa: E402
from review_agent.domain.model_execution import ModelWindow  # noqa: E402
from review_agent.tools import parts as part_tools, source as source_tools  # noqa: E402
from review_agent.review.tool_runtime import GatewaySourceSession  # noqa: E402
from review_agent.domain.review import (  # noqa: E402
    ReviewPartPlan,
    ReviewPhase,
    ReviewPurpose,
    ReviewRunId,
    ReviewStatus,
    resolve_review_subject,
)
from review_agent.postgres import (  # noqa: E402
    github_app,
    jobs,
    registry,
    reporting,
    review_runs as postgres_review_runs,
)
from review_agent.postgres.runtime import (  # noqa: E402
    PostgreSQLRuntime,
    PostgreSQLRuntimeRole,
)
from review_agent.postgres.migrations import runner  # noqa: E402
from review_agent.settings import PostgresDatabaseUrl  # noqa: E402
from review_agent.hermes.chat import HermesChatClient  # noqa: E402
from review_agent.review.turn import ReviewTurnError  # noqa: E402
from review_agent.cli.worker import (  # noqa: E402
    ReviewWorker,
    WorkerPolicy,
)
from tests import support  # noqa: E402


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")
ACTIVE_JOB_LIMIT = 100
PRIORITY_AGING_INTERVAL = timedelta(minutes=15)
TEST_REVIEW_CONTRACT = review_contract.ReviewContract(
    profile="team-standard",
    hermes_image="hermes@test",
    model_provider="openai-codex",
    model="gpt-test",
    reasoning_effort="high",
    plugin_result_max_chars=160_000,
    profile_bundle_sha256="1" * 64,
    managed_config_sha256="2" * 64,
    engine_bundle_sha256="3" * 64,
    sha256="4" * 64,
)


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class PostgreSQLJobTests(unittest.TestCase):
    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)
        self.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        self.runtime.open()
        self.addCleanup(self.runtime.close)

    def documentation_worker(self, number: int):
        pull = self.pull_request(provider_id=935, number=number)
        subject = self.subject(pull, head_character="a", purpose=ReviewPurpose.DOCUMENTATION)
        self.accept_job(pull, subject, request_key=f"docs:preflight:{number}")
        source = Mock()
        client = Mock(spec=HermesChatClient)
        stop = threading.Event()
        worker = ReviewWorker(
            self.runtime, client, WorkerPolicy(
                lease_duration=timedelta(seconds=30), heartbeat_interval=timedelta(seconds=5),
                retry_delay=timedelta(seconds=1), poll_interval=timedelta(milliseconds=10),
                request_timeout=timedelta(seconds=10), recovery_interval=timedelta(seconds=30),
                recovery_batch_size=10, priority_aging_interval=PRIORITY_AGING_INTERVAL,
            ), lease_owner="docs-preflight", stop_event=stop, source_client=source,
        )
        claimed = worker._claim()
        self.assertIsNotNone(claimed)
        return worker, claimed, source, client, stop

    def test_overlong_documentation_path_fails_only_its_job(self) -> None:
        worker, claimed, source, client, stop = self.documentation_worker(1)
        source.get_review_pull.return_value = SimpleNamespace(
            repository=claimed.repository, pr_number=claimed.pr_number,
            payload={"state": "open", "base": {"sha": "b" * 40}, "head": {"sha": "a" * 40},
                     "changed_files": 1},
        )
        path = ("d" * 199 + "/") * 2 + "x" * 101
        source.get_changed_files_page.return_value = ReviewSourceBytes(
            state="ok", truncated=False, headers={},
            body=json.dumps([{"filename": path, "status": "modified"}]).encode(),
        )
        pull = self.pull_request(provider_id=935, number=2)
        following, _ = self.accept_job(
            pull, self.subject(pull, head_character="a"), request_key="code:next"
        )
        with (
            patch.object(review_contract, "load_installed_contract", return_value=TEST_REVIEW_CONTRACT),
            patch.object(github_app, "authorize_documentation_review"),
        ):
            worker._execute(claimed)
        source.get_changed_files_page.assert_called_once()
        client.review.assert_not_called()
        self.assertFalse(stop.is_set())
        with self.runtime.transaction() as connection:
            job = jobs.get_job(connection, claimed.job.id)
            self.assertEqual(job.status, jobs.ReviewJobStatus.FAILED)
            diagnostics = reporting.run_diagnostics(connection, run_id=job.review_run_id)
            self.assertEqual(diagnostics.run.status, "failed")
            self.assertEqual(diagnostics.attempts[0].failure_code, "preflight_rejected")
        next_claim = worker._claim()
        self.assertIsNotNone(next_claim)
        self.assertEqual(next_claim.job.review_run_id, following.run.id)

    def test_documentation_cancel_during_preflight_preserves_worker_and_terminal_state(self) -> None:
        for number, status in enumerate((ReviewStatus.FAILED, ReviewStatus.SUPERSEDED), start=1):
            with self.subTest(status=status):
                worker, claimed, source, client, stop = self.documentation_worker(number)
                run_id = claimed.job.review_run_id

                def cancel_during_source(**_kwargs: object) -> SimpleNamespace:
                    with self.runtime.transaction() as connection:
                        if status is ReviewStatus.SUPERSEDED:
                            terminal = postgres_review_runs.mark_superseded(connection, run_id)
                        else:
                            terminal = postgres_review_runs.fail_run(connection, run_id,
                                failure_code=failure_codes.DOCUMENTATION_DISABLED)
                        jobs.reconcile_run_jobs(connection, run_ids=(run_id,), status=terminal.status)
                    return SimpleNamespace(repository="team/service-935", pr_number=number,
                        payload={"state": "open"})

                source.get_review_pull.side_effect = cancel_during_source
                with (
                    patch.object(review_contract, "load_installed_contract", return_value=TEST_REVIEW_CONTRACT),
                    patch.object(github_app, "authorize_documentation_review"),
                ):
                    worker._execute(claimed)
                self.assertFalse(stop.is_set())
                client.review.assert_not_called()
                with self.runtime.transaction() as connection:
                    self.assertEqual(postgres_review_runs.get_run(connection, run_id).status, status)
                    self.assertEqual(jobs.get_job(connection, claimed.job.id).status,
                                     jobs.ReviewJobStatus.FAILED if status is ReviewStatus.FAILED
                                     else jobs.ReviewJobStatus.SUPERSEDED)

    @staticmethod
    def shared_reservations(connection: psycopg.Connection) -> int:
        return connection.execute(
            """SELECT count(*) FROM review_agent.model_executions
               WHERE connection_id = %s AND finished_at IS NULL""",
            (review_contract.SHARED_CONNECTION_ID,),
        ).fetchone()[0]

    def test_remote_execution_keeps_account_busy_after_worker_lease_expires(
        self,
    ) -> None:
        pr = self.pull_request(provider_id=934, number=1)
        subject = self.subject(pr, head_character="a")
        run, _ = self.accept_job(pr, subject, request_key="remote-execution")
        newer = self.subject(pr, head_character="c")
        instance = uuid4()
        with self.runtime.transaction() as connection:
            claimed = self.claim_job(
                connection, lease_owner="worker", lease_duration=timedelta(minutes=2)
            )
            self.assertIsNotNone(claimed)
            session = jobs.WorkerLeaseSession(claimed.id, claimed.lease_generation)
        with self.runtime.transaction() as connection:
            jobs.begin_model_execution(
                connection,
                session=session,
                runtime_key="shared",
                runtime_instance=instance,
                provider="openai-codex",
                model="gpt-test",
                reasoning_effort="high",
                identity_sha256="a" * 64,
                quota=None,
            )
            # Supersession cannot release the lease while the reservation is
            # invisible to a worker using a different model connection.
            with (
                self.assertRaises(psycopg.errors.LockNotAvailable),
                self.runtime.transaction() as push,
            ):
                push.execute("SET LOCAL lock_timeout = '50ms'")
                review_runs.start_run_in_transaction(
                    push,
                    pull_request_id=pr.id,
                    review_subject_id=newer.id,
                    request_key="new-head",
                )
            connection.execute(
                "UPDATE review_agent.review_jobs SET last_heartbeat_at = started_at, lease_expires_at = statement_timestamp() WHERE id = %s",
                (claimed.id,),
            )
        with self.runtime.transaction() as connection:
            jobs.recover_expired_leases(connection, limit=10)
            self.assertEqual(self.shared_reservations(connection), 1)
            self.assertIsNone(
                self.claim_job(
                    connection, lease_owner="retry", lease_duration=timedelta(minutes=2)
                )
            )
            jobs.finish_model_execution(
                connection, session=session, runtime_instance=instance
            )
            self.assertEqual(self.shared_reservations(connection), 0)
            retry = self.claim_job(
                connection, lease_owner="retry", lease_duration=timedelta(minutes=2)
            )
            self.assertEqual(retry.review_run_id if retry else None, run.run.id)
        with self.runtime.transaction() as connection:
            with self.assertRaises(jobs.ReviewJobError):
                jobs.begin_model_execution(
                    connection,
                    session=jobs.WorkerLeaseSession(retry.id, retry.lease_generation),
                    runtime_key="shared",
                    runtime_instance=instance,
                    provider="openai-codex",
                    model="gpt-test",
                    reasoning_effort="high",
                    identity_sha256="b" * 64,
                    quota=None,
                )

    def pull_request(self, *, provider_id: int, number: int) -> registry.PullRequest:
        with self.runtime.transaction() as connection:
            repository = registry.ensure_repository(
                connection,
                registry.RepositoryDefinition(
                    provider="github",
                    provider_repository_id=provider_id,
                    full_name=f"team/service-{provider_id}",
                ),
            )
            return registry.ensure_pull_request(connection, repository.id, number)

    def subject(
        self,
        pull_request: registry.PullRequest,
        *,
        head_character: str,
        purpose: ReviewPurpose = ReviewPurpose.CODE,
    ) -> registry.ReviewSubject:
        definition = resolve_review_subject(
            base_sha="b" * 40,
            head_sha=head_character * 40,
            policy_revision="profile@1",
            resolved_config_schema_version=2,
            resolved_config=review_contract.resolved_config(TEST_REVIEW_CONTRACT),
            purpose=purpose,
        )
        with self.runtime.transaction() as connection:
            return registry.create_or_get_subject(
                connection, pull_request.id, definition
            )

    def start_run(
        self,
        pull_request: registry.PullRequest,
        subject: registry.ReviewSubject,
        *,
        request_key: str,
    ) -> postgres_review_runs.RunStart:
        with self.runtime.transaction() as connection:
            return postgres_review_runs.start_run(
                connection,
                pull_request_id=pull_request.id,
                review_subject_id=subject.id,
                request_key=request_key,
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

    def claim_job(
        self,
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
    def admission_request(
        *, provider_id: int, pr_number: int, request_key: str, head: str
    ) -> review_runs.RunRequest:
        return review_runs.RunRequest(
            provider="github",
            provider_repository_id=provider_id,
            repository=f"team/service-{provider_id}",
            pr_number=pr_number,
            base_sha="b" * 40,
            head_sha=head * 40,
            policy_revision="profile@1",
            resolved_config_schema_version=1,
            resolved_config={"profile": "team-standard"},
            request_key=request_key,
        )

    def test_run_identity_makes_concurrent_enqueue_idempotent(self) -> None:
        pull_request = self.pull_request(provider_id=1001, number=11)
        subject = self.subject(pull_request, head_character="a")
        start = Barrier(2)

        def accept_once(_: int) -> tuple[postgres_review_runs.RunStart, jobs.JobEnqueue]:
            start.wait(timeout=5)
            return self.accept_job(
                pull_request,
                subject,
                request_key="github:issue-comment:7001",
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            concurrent = tuple(executor.map(accept_once, range(2)))
        enqueued = next(
            job for _, job in concurrent if isinstance(job, jobs.EnqueuedJob)
        )
        duplicate = next(
            job for _, job in concurrent if isinstance(job, jobs.DuplicateJob)
        )
        _, same_subject = self.accept_job(
            pull_request,
            subject,
            request_key="github:issue-comment:7002",
        )

        assert isinstance(enqueued, jobs.EnqueuedJob)
        self.assertEqual(enqueued.job.status, jobs.ReviewJobStatus.QUEUED)
        self.assertEqual(duplicate, jobs.DuplicateJob(enqueued.job))
        self.assertEqual(same_subject, jobs.DuplicateJob(enqueued.job))
        with self.runtime.transaction() as connection:
            counts = connection.execute(
                "SELECT "
                "(SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
        self.assertEqual(counts, (1, 1))

    def test_database_rejects_an_unfenced_lease(self) -> None:
        pull_request = self.pull_request(provider_id=1006, number=16)
        subject = self.subject(pull_request, head_character="a")
        started = self.start_run(
            pull_request,
            subject,
            request_key="github:issue-comment:invalid-lease",
        )

        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.runtime.transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO review_agent.review_jobs (
                        review_run_id, status, priority, available_at,
                        attempt_count, max_attempts, lease_owner,
                        lease_generation, lease_expires_at, last_heartbeat_at,
                        created_at, started_at
                    ) VALUES (
                        %s, 'leased', 0, statement_timestamp(), 1, 3,
                        'worker', 0, statement_timestamp() + INTERVAL '2 minutes',
                        statement_timestamp(), statement_timestamp(),
                        statement_timestamp()
                    )
                    """,
                    (started.run.id,),
                )

    def test_unstarted_requeue_is_attempt_neutral_and_keeps_lease_fencing(
        self,
    ) -> None:
        pull_request = self.pull_request(provider_id=1011, number=21)
        subject = self.subject(pull_request, head_character="a")
        _, accepted = self.accept_job(
            pull_request,
            subject,
            request_key="github:manual:requeue-fence",
            max_attempts=1,
        )
        assert isinstance(accepted, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            first_lease = self.claim_job(
                connection,
                lease_owner="worker-one",
                lease_duration=timedelta(minutes=2),
            )
        assert first_lease is not None

        with self.runtime.transaction() as connection:
            requeued = jobs.requeue_unstarted_job(
                connection,
                job_id=first_lease.id,
                lease_owner="worker-one",
                lease_generation=first_lease.lease_generation,
            )
            second_lease = self.claim_job(
                connection,
                lease_owner="worker-two",
                lease_duration=timedelta(minutes=2),
            )

        assert second_lease is not None
        self.assertEqual(requeued.status, jobs.ReviewJobStatus.QUEUED)
        self.assertEqual(requeued.attempt_count, 0)
        self.assertIsNone(requeued.started_at)
        self.assertEqual(first_lease.lease_generation, 1)
        self.assertEqual(second_lease.lease_generation, 2)
        self.assertEqual(second_lease.attempt_count, 1)

    def test_new_subject_supersedes_queued_run_and_job(self) -> None:
        pull_request = self.pull_request(provider_id=1002, number=12)
        old_subject = self.subject(pull_request, head_character="a")
        new_subject = self.subject(pull_request, head_character="c")
        old_run, first = self.accept_job(
            pull_request,
            old_subject,
            request_key="github:issue-comment:7101",
        )
        assert isinstance(first, jobs.EnqueuedJob)

        new_run, second = self.accept_job(
            pull_request,
            new_subject,
            request_key="github:issue-comment:7102",
        )
        assert isinstance(new_run, postgres_review_runs.StartedRun)
        assert isinstance(second, jobs.EnqueuedJob)

        with self.runtime.transaction() as connection:
            prior_run = postgres_review_runs.get_run(connection, old_run.run.id)
            prior_job = jobs.get_job(connection, first.job.id)
            current_job = jobs.get_job(connection, second.job.id)
        self.assertEqual(prior_run.status.value, "superseded")
        self.assertEqual(prior_job.status, jobs.ReviewJobStatus.SUPERSEDED)
        self.assertIsNotNone(prior_job.completed_at)
        self.assertEqual(current_job.status, jobs.ReviewJobStatus.QUEUED)

    def test_new_subject_terminalizes_a_leased_old_head_job(self) -> None:
        pull_request = self.pull_request(provider_id=1003, number=13)
        old_subject = self.subject(pull_request, head_character="a")
        new_subject = self.subject(pull_request, head_character="c")
        _, first = self.accept_job(
            pull_request,
            old_subject,
            request_key="github:issue-comment:7201",
        )
        assert isinstance(first, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            leased = self.claim_job(
                connection,
                lease_owner="worker-one",
                lease_duration=timedelta(minutes=2),
            )
        assert leased is not None

        _, second = self.accept_job(
            pull_request,
            new_subject,
            request_key="github:issue-comment:7202",
        )
        assert isinstance(second, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            retained = jobs.get_job(connection, first.job.id)
            queued = jobs.get_job(connection, second.job.id)

        self.assertEqual(retained.status, jobs.ReviewJobStatus.SUPERSEDED)
        self.assertIsNone(retained.lease_owner)
        self.assertIsNone(retained.lease_expires_at)
        self.assertEqual(retained.lease_generation, 1)
        self.assertIsNotNone(retained.completed_at)
        self.assertEqual(queued.status, jobs.ReviewJobStatus.QUEUED)

        with self.runtime.transaction() as connection:
            with self.assertRaises(jobs.ReviewJobLeaseLost) as caught:
                jobs.heartbeat_job(
                    connection,
                    job_id=retained.id,
                    lease_owner="worker-one",
                    lease_generation=1,
                    lease_duration=timedelta(minutes=2),
                )
        self.assertEqual(
            caught.exception.current_job.status, jobs.ReviewJobStatus.SUPERSEDED
        )

    def test_new_subject_supersedes_requeued_job_without_resetting_fence(
        self,
    ) -> None:
        pull_request = self.pull_request(provider_id=1014, number=24)
        old_subject = self.subject(pull_request, head_character="a")
        new_subject = self.subject(pull_request, head_character="c")
        _, first = self.accept_job(
            pull_request,
            old_subject,
            request_key="github:manual:requeued-old-head",
        )
        assert isinstance(first, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            leased = self.claim_job(
                connection,
                lease_owner="worker-requeue",
                lease_duration=timedelta(minutes=2),
            )
            connection.execute(
                """
                UPDATE review_agent.review_jobs
                SET status = 'queued', lease_owner = NULL,
                    lease_expires_at = NULL, last_heartbeat_at = NULL
                WHERE id = %s
                """,
                (first.job.id,),
            )
        assert leased is not None

        _, second = self.accept_job(
            pull_request,
            new_subject,
            request_key="github:manual:new-head-after-requeue",
        )
        assert isinstance(second, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            superseded = jobs.get_job(connection, first.job.id)

        self.assertEqual(superseded.status, jobs.ReviewJobStatus.SUPERSEDED)
        self.assertEqual(superseded.lease_generation, 1)
        self.assertEqual(superseded.started_at, leased.started_at)
        self.assertIsNone(superseded.lease_owner)

    def test_request_key_cannot_be_reused_for_another_subject(self) -> None:
        pull_request = self.pull_request(provider_id=1004, number=14)
        first_subject = self.subject(pull_request, head_character="a")
        second_subject = self.subject(pull_request, head_character="c")
        self.accept_job(
            pull_request,
            first_subject,
            request_key="github:issue-comment:7301",
        )

        with self.assertRaises(postgres_review_runs.DuplicateReviewRequest):
            self.accept_job(
                pull_request,
                second_subject,
                request_key="github:issue-comment:7301",
            )

    def test_terminal_run_is_not_claimed(self) -> None:
        pull_request = self.pull_request(provider_id=1012, number=22)
        subject = self.subject(pull_request, head_character="a")
        started, accepted = self.accept_job(
            pull_request,
            subject,
            request_key="github:manual:terminal-run",
        )
        assert isinstance(accepted, jobs.EnqueuedJob)

        with self.runtime.transaction() as connection:
            review_runs.fail_run_in_transaction(
                connection,
                started.run.id,
                failure_code="stale_timeout",
            )
        with self.runtime.transaction() as connection:
            claimed = self.claim_job(
                connection,
                lease_owner="worker-terminal",
                lease_duration=timedelta(minutes=2),
            )
            retained = jobs.get_job(connection, accepted.job.id)
            repeated = jobs.enqueue_run(
                connection,
                review_run_id=started.run.id,
                priority=0,
                max_attempts=3,
                active_job_limit=ACTIVE_JOB_LIMIT,
            )

        self.assertIsNone(claimed)
        self.assertEqual(retained.status, jobs.ReviewJobStatus.FAILED)
        self.assertEqual(retained.failure_code, failure_codes.JOB_RUN_FAILED)
        self.assertIsInstance(repeated, jobs.DuplicateJob)
        self.assertEqual(repeated.job.id, retained.id)

    def test_heartbeat_extends_only_a_live_exact_lease(self) -> None:
        pull_request = self.pull_request(provider_id=1015, number=25)
        subject = self.subject(pull_request, head_character="a")
        _, accepted = self.accept_job(
            pull_request,
            subject,
            request_key="github:manual:heartbeat",
        )
        assert isinstance(accepted, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            leased = self.claim_job(
                connection,
                lease_owner="worker-heartbeat",
                lease_duration=timedelta(minutes=2),
            )
        assert leased is not None

        with self.runtime.transaction() as connection:
            heartbeated = jobs.heartbeat_job(
                connection,
                job_id=leased.id,
                lease_owner="worker-heartbeat",
                lease_generation=leased.lease_generation,
                lease_duration=timedelta(minutes=3),
            )
        assert heartbeated.lease_expires_at is not None
        assert leased.lease_expires_at is not None
        self.assertGreater(heartbeated.lease_expires_at, leased.lease_expires_at)

        for owner, generation in (
            ("another-worker", leased.lease_generation),
            ("worker-heartbeat", leased.lease_generation + 1),
        ):
            with self.runtime.transaction() as connection:
                with self.assertRaises(jobs.ReviewJobLeaseLost) as caught:
                    jobs.heartbeat_job(
                        connection,
                        job_id=leased.id,
                        lease_owner=owner,
                        lease_generation=generation,
                        lease_duration=timedelta(minutes=3),
                    )
            self.assertEqual(
                caught.exception.current_job.lease_generation,
                leased.lease_generation,
            )

        with self.runtime.transaction() as connection:
            connection.execute(
                """
                UPDATE review_agent.review_jobs
                SET last_heartbeat_at = started_at,
                    lease_expires_at = statement_timestamp()
                WHERE id = %s
                """,
                (leased.id,),
            )
            with self.assertRaises(jobs.ReviewJobLeaseLost) as caught:
                jobs.heartbeat_job(
                    connection,
                    job_id=leased.id,
                    lease_owner="worker-heartbeat",
                    lease_generation=leased.lease_generation,
                    lease_duration=timedelta(minutes=3),
                )
            usable = connection.execute("SELECT 1").fetchone()
        self.assertEqual(usable, (1,))
        self.assertEqual(
            caught.exception.current_job.status, jobs.ReviewJobStatus.LEASED
        )

    def test_retry_and_terminal_failure_release_the_run_deterministically(self) -> None:
        pull_request = self.pull_request(provider_id=1016, number=26)
        subject = self.subject(pull_request, head_character="a")
        started, accepted = self.accept_job(
            pull_request,
            subject,
            request_key="github:manual:retry-then-terminal",
        )
        assert isinstance(accepted, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            first = self.claim_job(
                connection,
                lease_owner="worker-retry",
                lease_duration=timedelta(minutes=2),
            )
        assert first is not None

        with self.runtime.transaction() as connection:
            retried = review_runs.fail_claimed_job_in_transaction(
                connection,
                job_id=first.id,
                lease_owner="worker-retry",
                lease_generation=first.lease_generation,
                failure_code=failure_codes.JOB_RETRYABLE_EXECUTION,
                retryable=True,
                retry_delay=timedelta(seconds=1),
                attempt_failure_code="hermes_unreachable",
            )
            connection.execute(
                "UPDATE review_agent.review_jobs SET available_at = statement_timestamp() "
                "WHERE id = %s",
                (first.id,),
            )
            second = self.claim_job(
                connection,
                lease_owner="worker-terminal",
                lease_duration=timedelta(minutes=2),
            )
        self.assertEqual(retried.job.status, jobs.ReviewJobStatus.QUEUED)
        assert second is not None
        self.assertEqual(second.attempt_count, 2)

        with self.runtime.transaction() as connection:
            terminal = review_runs.fail_claimed_job_in_transaction(
                connection,
                job_id=second.id,
                lease_owner="worker-terminal",
                lease_generation=second.lease_generation,
                failure_code=failure_codes.JOB_TERMINAL_EXECUTION,
                retryable=False,
                retry_delay=None,
                attempt_failure_code="hermes_agent_error",
                # A maximum-length cause still fits the composed run detail.
                attempt_failure_detail="overloaded " * 40,
            )
            run = postgres_review_runs.get_run(connection, started.run.id)
            diagnostics = reporting.run_diagnostics(connection, run_id=started.run.id)
        self.assertEqual(terminal.job.status, jobs.ReviewJobStatus.FAILED)
        self.assertEqual(run.status, ReviewStatus.FAILED)
        self.assertEqual(run.failure_code, failure_codes.JOB_EXECUTION_FAILED)
        # Each attempt keeps its own cause after the next claim reset the job.
        self.assertEqual(
            [(item.lease_generation, item.failure_code) for item in diagnostics.attempts],
            [(2, "hermes_agent_error"), (1, "hermes_unreachable")],
        )
        self.assertEqual(
            (diagnostics.attempts_total, diagnostics.attempts_truncated), (2, False)
        )
        self.assertEqual(len(diagnostics.attempts[0].failure_detail or ""), 300)
        detail = diagnostics.run.failure_detail or ""
        self.assertTrue(detail.startswith("hermes_agent_error: overloaded"))
        self.assertEqual(len(detail), 300)
        self.assertEqual(
            (diagnostics.usage.started_attempts, diagnostics.usage.reported_attempts,
             diagnostics.usage.total_tokens),
            (2, 0, None),
        )

    def test_worker_tool_fence_requires_the_current_live_generation(self) -> None:
        pull_request = self.pull_request(provider_id=1024, number=34)
        subject = self.subject(pull_request, head_character="a")
        started, accepted = self.accept_job(
            pull_request,
            subject,
            request_key="github:manual:worker-tool-fence",
        )
        assert isinstance(accepted, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            leased = self.claim_job(
                connection,
                lease_owner="worker-tool-fence",
                lease_duration=timedelta(minutes=2),
            )
            assert leased is not None
            current = jobs.require_live_lease(
                connection,
                job_id=leased.id,
                review_run_id=started.run.id,
                lease_generation=leased.lease_generation,
            )
        self.assertEqual(current.id, leased.id)

        with self.runtime.transaction() as connection:
            with self.assertRaises(jobs.ReviewJobLeaseLost):
                jobs.require_live_lease(
                    connection,
                    job_id=leased.id,
                    review_run_id=started.run.id,
                    lease_generation=leased.lease_generation + 1,
                )

        session = jobs.WorkerLeaseSession(
            job_id=leased.id,
            lease_generation=leased.lease_generation,
        )
        self.assertEqual(
            jobs.WorkerLeaseSession.parse(session.encode()),
            session,
        )
        self.assertIsNone(jobs.WorkerLeaseSession.parse("manual-session"))
        with self.assertRaisesRegex(jobs.ReviewJobError, "malformed"):
            jobs.WorkerLeaseSession.parse("review-agent-job-invalid")

    def test_worker_stop_does_not_claim_another_job(self) -> None:
        first_pull = self.pull_request(provider_id=1025, number=35)
        first_subject = self.subject(first_pull, head_character="a")
        first_run, _ = self.accept_job(
            first_pull,
            first_subject,
            request_key="github:manual:stop-first",
            priority=10,
        )
        second_pull = self.pull_request(provider_id=1026, number=36)
        second_subject = self.subject(second_pull, head_character="c")
        second_run, second_job = self.accept_job(
            second_pull,
            second_subject,
            request_key="github:manual:stop-second",
        )
        stop = threading.Event()
        client = Mock(spec=HermesChatClient)

        def stop_during_first(*_args: object, **_kwargs: object) -> None:
            stop.set()
            raise ReviewTurnError("stop probe", retryable=False)

        client.review.side_effect = stop_during_first
        worker = ReviewWorker(
            self.runtime,
            client,
            WorkerPolicy(
                lease_duration=timedelta(seconds=5),
                heartbeat_interval=timedelta(seconds=1),
                retry_delay=timedelta(seconds=1),
                poll_interval=timedelta(milliseconds=10),
                request_timeout=timedelta(seconds=2),
                recovery_interval=timedelta(seconds=30),
                recovery_batch_size=10,
                priority_aging_interval=PRIORITY_AGING_INTERVAL,
            ),
            lease_owner="worker-stop-probe",
            stop_event=stop,
        )

        with patch.object(
            review_contract,
            "load_installed_contract",
            return_value=TEST_REVIEW_CONTRACT,
        ):
            worker.run()

        with self.runtime.transaction() as connection:
            first = postgres_review_runs.get_run(connection, first_run.run.id)
            second = jobs.get_job(connection, second_job.job.id)
        self.assertEqual(first.status, ReviewStatus.FAILED)
        self.assertEqual(second.review_run_id, second_run.run.id)
        self.assertEqual(second.status, jobs.ReviewJobStatus.QUEUED)
        client.review.assert_called_once()

    def test_worker_executes_only_its_bounded_cross_repository_slots(self) -> None:
        accepted = []
        for offset in range(4):
            pull_request = self.pull_request(
                provider_id=1100 + offset, number=40 + offset
            )
            subject = self.subject(pull_request, head_character=chr(ord("c") + offset))
            accepted.append(
                self.accept_job(
                    pull_request,
                    subject,
                    request_key=f"github:manual:concurrent-worker-{offset}",
                )
            )

        worker_runtime = PostgreSQLRuntime(
            PostgresDatabaseUrl(DSN),
            role=PostgreSQLRuntimeRole.WORKER,
            worker_concurrency=4,
        )
        worker_runtime.open()
        self.addCleanup(worker_runtime.close)
        stop = threading.Event()
        all_started = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        active = 0
        maximum_active = 0
        errors: list[BaseException] = []
        client = Mock(spec=HermesChatClient)

        def review(*_args: object, **_kwargs: object) -> None:
            nonlocal active, maximum_active
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
                if active == 4:
                    all_started.set()
            release.wait(timeout=5)
            with lock:
                active -= 1
            raise ReviewTurnError("concurrency probe", retryable=False)

        client.review.side_effect = review
        worker = ReviewWorker(
            worker_runtime,
            client,
            WorkerPolicy(
                lease_duration=timedelta(seconds=5),
                heartbeat_interval=timedelta(seconds=1),
                retry_delay=timedelta(seconds=1),
                poll_interval=timedelta(milliseconds=10),
                request_timeout=timedelta(seconds=5),
                recovery_interval=timedelta(seconds=30),
                recovery_batch_size=10,
                priority_aging_interval=PRIORITY_AGING_INTERVAL,
                concurrency=4,
            ),
            lease_owner="worker-concurrency-probe",
            stop_event=stop,
        )

        def run_worker() -> None:
            try:
                worker.run()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        with patch.object(
            review_contract,
            "load_installed_contract",
            return_value=TEST_REVIEW_CONTRACT,
        ):
            runner = threading.Thread(target=run_worker)
            runner.start()
            self.assertTrue(all_started.wait(timeout=5))
            with self.runtime.transaction() as connection:
                leased = connection.execute(
                    "SELECT count(*) FROM review_agent.review_jobs "
                    "WHERE status = 'leased'"
                ).fetchone()
            self.assertEqual(leased, (4,))
            metrics = worker_runtime.pool_metrics()
            self.assertEqual(metrics.waiting_requests, 0)
            self.assertLessEqual(metrics.size, 5)
            stop.set()
            release.set()
            runner.join(timeout=5)

        self.assertFalse(runner.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(maximum_active, 4)
        self.assertEqual(client.review.call_count, 4)
        with self.runtime.transaction() as connection:
            statuses = tuple(
                jobs.get_job(connection, enqueued.job.id).status
                for _, enqueued in accepted
            )
        self.assertEqual(statuses, (jobs.ReviewJobStatus.FAILED,) * 4)

    def test_exhausted_retry_dead_letters_and_releases_the_active_run(self) -> None:
        pull_request = self.pull_request(provider_id=1017, number=27)
        subject = self.subject(pull_request, head_character="a")
        started, _ = self.accept_job(
            pull_request,
            subject,
            request_key="github:manual:dead-letter",
            max_attempts=1,
        )
        with self.runtime.transaction() as connection:
            leased = self.claim_job(
                connection,
                lease_owner="worker-last-attempt",
                lease_duration=timedelta(minutes=2),
            )
        assert leased is not None

        with self.runtime.transaction() as connection:
            outcome = review_runs.fail_claimed_job_in_transaction(
                connection,
                job_id=leased.id,
                lease_owner="worker-last-attempt",
                lease_generation=leased.lease_generation,
                failure_code=failure_codes.JOB_RETRYABLE_EXECUTION,
                retryable=True,
                retry_delay=timedelta(seconds=1),
            )
            run = postgres_review_runs.get_run(connection, started.run.id)
            failure_status = postgres_review_runs.failure_status_target(
                connection, started.run.id
            )
        self.assertEqual(outcome.job.status, jobs.ReviewJobStatus.DEAD_LETTER)
        self.assertEqual(run.status, ReviewStatus.FAILED)
        self.assertEqual(run.failure_code, failure_codes.JOB_RETRY_EXHAUSTED)
        self.assertEqual(failure_status.delivery_status, "pending")

    def test_claimed_failure_reports_lease_loss_after_run_terminalization(self) -> None:
        pull_request = self.pull_request(provider_id=1023, number=33)
        subject = self.subject(pull_request, head_character="a")
        started, _ = self.accept_job(
            pull_request,
            subject,
            request_key="github:manual:terminal-before-job-failure",
        )
        with self.runtime.transaction() as connection:
            leased = self.claim_job(
                connection,
                lease_owner="worker-terminal-run",
                lease_duration=timedelta(minutes=2),
            )
            assert leased is not None
            postgres_review_runs.mark_superseded(connection, started.run.id)
            with self.assertRaises(jobs.ReviewJobLeaseLost) as caught:
                review_runs.fail_claimed_job_in_transaction(
                    connection,
                    job_id=leased.id,
                    lease_owner="worker-terminal-run",
                    lease_generation=leased.lease_generation,
                    failure_code=failure_codes.JOB_TERMINAL_EXECUTION,
                    retryable=False,
                    retry_delay=None,
                )

        self.assertEqual(
            caught.exception.current_job.status,
            jobs.ReviewJobStatus.SUPERSEDED,
        )
        self.assertIsNone(caught.exception.current_job.lease_owner)

    def test_expiry_recovery_consumes_attempts_and_reconciles_terminal_runs(
        self,
    ) -> None:
        retry_pull = self.pull_request(provider_id=1018, number=28)
        retry_subject = self.subject(retry_pull, head_character="a")
        retry_run, _ = self.accept_job(
            retry_pull,
            retry_subject,
            request_key="github:manual:expiry-retry",
            max_attempts=2,
        )
        terminal_pull = self.pull_request(provider_id=1019, number=29)
        terminal_subject = self.subject(terminal_pull, head_character="c")
        terminal_run, _ = self.accept_job(
            terminal_pull,
            terminal_subject,
            request_key="github:manual:expiry-terminal-run",
        )
        with self.runtime.transaction() as connection:
            first = self.claim_job(
                connection,
                lease_owner="worker-expiry-one",
                lease_duration=timedelta(minutes=2),
            )
            second = self.claim_job(
                connection,
                lease_owner="worker-expiry-two",
                lease_duration=timedelta(minutes=2),
            )
            connection.execute(
                """
                UPDATE review_agent.review_jobs
                SET last_heartbeat_at = started_at,
                    lease_expires_at = statement_timestamp()
                WHERE id IN (%s, %s)
                """,
                (first.id if first else 0, second.id if second else 0),
            )
            review_runs.fail_run_in_transaction(
                connection,
                terminal_run.run.id,
                failure_code=failure_codes.REVIEW_FAILED,
            )
            recovered = review_runs.recover_expired_jobs_in_transaction(
                connection,
                limit=10,
            )
        self.assertEqual(len(recovered.jobs), 1)
        requeued = recovered.jobs[0]
        self.assertEqual(requeued.review_run_id, retry_run.run.id)
        self.assertEqual(requeued.status, jobs.ReviewJobStatus.QUEUED)
        self.assertEqual(requeued.failure_code, failure_codes.JOB_LEASE_EXPIRED)

        with self.runtime.transaction() as connection:
            terminal_job = connection.execute(
                "SELECT status, failure_code FROM review_agent.review_jobs "
                "WHERE review_run_id = %s",
                (terminal_run.run.id,),
            ).fetchone()
            connection.execute(
                "UPDATE review_agent.review_jobs SET available_at = statement_timestamp() "
                "WHERE id = %s",
                (requeued.id,),
            )
            reclaimed = self.claim_job(
                connection,
                lease_owner="worker-expiry-three",
                lease_duration=timedelta(minutes=2),
            )
        self.assertEqual(terminal_job, ("failed", failure_codes.JOB_RUN_FAILED))
        assert reclaimed is not None
        self.assertEqual(reclaimed.attempt_count, 2)

        with self.runtime.transaction() as connection:
            connection.execute(
                """
                UPDATE review_agent.review_jobs
                SET last_heartbeat_at = started_at,
                    lease_expires_at = statement_timestamp()
                WHERE id = %s
                """,
                (reclaimed.id,),
            )
            exhausted = review_runs.recover_expired_jobs_in_transaction(
                connection,
                limit=1,
            )
            diagnostics = reporting.run_diagnostics(connection, run_id=retry_run.run.id)
        self.assertEqual(exhausted.jobs[0].status, jobs.ReviewJobStatus.DEAD_LETTER)
        self.assertEqual(diagnostics.run.status, ReviewStatus.FAILED)
        self.assertEqual(diagnostics.run.failure_code, failure_codes.JOB_RETRY_EXHAUSTED)
        self.assertEqual(diagnostics.run.failure_detail, failure_codes.JOB_LEASE_EXPIRED)
        self.assertEqual(
            [(item.lease_generation, item.failure_code) for item in diagnostics.attempts],
            [(2, failure_codes.JOB_LEASE_EXPIRED), (1, failure_codes.JOB_LEASE_EXPIRED)],
        )

    def test_completed_run_atomically_succeeds_its_leased_job(self) -> None:
        pull_request = self.pull_request(provider_id=1020, number=30)
        subject = self.subject(pull_request, head_character="a")
        started, _ = self.accept_job(
            pull_request,
            subject,
            request_key="github:manual:run-completes-job",
        )
        with self.runtime.transaction() as connection:
            leased = self.claim_job(
                connection,
                lease_owner="worker-complete",
                lease_duration=timedelta(minutes=2),
            )
            for phase in (
                ReviewPhase.FETCHING_PR,
                ReviewPhase.COLLECTING_DIFF,
                ReviewPhase.REVIEWING,
                ReviewPhase.RENDERING,
                ReviewPhase.PUBLISHING,
            ):
                postgres_review_runs.advance_phase(connection, started.run.id, phase)
            review_runs.complete_run_in_transaction(
                connection,
                started.run.id,
                findings_count=0,
            )
            job = jobs.get_job(connection, leased.id if leased else 0)
        self.assertEqual(job.status, jobs.ReviewJobStatus.SUCCEEDED)
        self.assertIsNone(job.lease_owner)
        self.assertIsNone(job.failure_code)

    def test_stale_sweep_leaves_job_recovery_to_the_job_owner(self) -> None:
        queued_pull = self.pull_request(provider_id=1021, number=31)
        queued_subject = self.subject(queued_pull, head_character="a")
        queued_run, queued_accepted = self.accept_job(
            queued_pull,
            queued_subject,
            request_key="github:manual:queued-stale",
        )
        leased_pull = self.pull_request(provider_id=1022, number=32)
        leased_subject = self.subject(leased_pull, head_character="c")
        leased_run, _ = self.accept_job(
            leased_pull,
            leased_subject,
            request_key="github:manual:leased-live",
            priority=10,
        )
        with self.runtime.transaction() as connection:
            leased = self.claim_job(
                connection,
                lease_owner="worker-live",
                lease_duration=timedelta(minutes=5),
            )
            assert leased is not None
            stale_at = datetime(2026, 8, 20, tzinfo=timezone.utc)
            connection.execute(
                "UPDATE review_agent.review_runs SET started_at = %s, "
                "last_heartbeat_at = %s WHERE id IN (%s, %s)",
                (stale_at, stale_at, queued_run.run.id, leased_run.run.id),
            )
            connection.execute(
                "UPDATE review_agent.review_jobs "
                "SET started_at = created_at, last_heartbeat_at = created_at, "
                "lease_expires_at = created_at + INTERVAL '1 microsecond' "
                "WHERE id = %s",
                (leased.id,),
            )
            failed = review_runs.mark_stale_runs_failed_in_transaction(
                connection,
                cutoff=datetime(2026, 8, 24, tzinfo=timezone.utc),
                repository=None,
                pr_number=None,
            )
            queued_job = jobs.get_job(connection, queued_accepted.job.id)
            expired_job = jobs.get_job(connection, leased.id)
            recovered = review_runs.recover_expired_jobs_in_transaction(
                connection,
                limit=1,
            )
            recovered_job = jobs.get_job(connection, leased.id)
        self.assertEqual(failed, ())
        self.assertEqual(queued_job.status, jobs.ReviewJobStatus.QUEUED)
        self.assertEqual(expired_job.status, jobs.ReviewJobStatus.LEASED)
        self.assertEqual(recovered.jobs[0].id, leased.id)
        self.assertEqual(recovered_job.status, jobs.ReviewJobStatus.QUEUED)

    def test_enqueue_translates_pull_request_lock_timeout(self) -> None:
        pull_request = self.pull_request(provider_id=1005, number=15)
        subject = self.subject(pull_request, head_character="a")
        started = self.start_run(
            pull_request,
            subject,
            request_key="github:issue-comment:7401",
        )

        with psycopg.connect(DSN) as lock_holder:
            with lock_holder.transaction():
                lock_holder.execute(
                    "SELECT id FROM review_agent.pull_requests "
                    "WHERE id = %s FOR NO KEY UPDATE",
                    (pull_request.id,),
                )
                with self.assertRaises(jobs.ReviewJobBusy):
                    with self.runtime.transaction() as connection:
                        jobs.enqueue_run(
                            connection,
                            review_run_id=started.run.id,
                            priority=0,
                            max_attempts=3,
                            active_job_limit=ACTIVE_JOB_LIMIT,
                        )

    def test_enqueue_translates_review_run_lock_timeout(self) -> None:
        pull_request = self.pull_request(provider_id=1013, number=23)
        subject = self.subject(pull_request, head_character="a")
        started = self.start_run(
            pull_request,
            subject,
            request_key="github:issue-comment:locked-run",
        )

        with psycopg.connect(DSN) as lock_holder:
            with lock_holder.transaction():
                lock_holder.execute(
                    "SELECT id FROM review_agent.review_runs WHERE id = %s FOR UPDATE",
                    (started.run.id,),
                )
                with self.assertRaises(jobs.ReviewJobBusy):
                    with self.runtime.transaction() as connection:
                        jobs.enqueue_run(
                            connection,
                            review_run_id=started.run.id,
                            priority=0,
                            max_attempts=3,
                            active_job_limit=ACTIVE_JOB_LIMIT,
                        )

    def test_concurrent_claimers_receive_distinct_fenced_leases(self) -> None:
        first_pull = self.pull_request(provider_id=1007, number=17)
        second_pull = self.pull_request(provider_id=1008, number=18)
        first_subject = self.subject(first_pull, head_character="a")
        second_subject = self.subject(second_pull, head_character="c")
        self.accept_job(first_pull, first_subject, request_key="github:manual:7501")
        self.accept_job(second_pull, second_subject, request_key="github:manual:7502")
        start = Barrier(2)

        def claim(worker: str) -> jobs.ReviewJob | None:
            with self.runtime.transaction() as connection:
                start.wait(timeout=5)
                return self.claim_job(
                    connection,
                    lease_owner=worker,
                    lease_duration=timedelta(minutes=2),
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            claimed = tuple(executor.map(claim, ("worker-one", "worker-two")))

        self.assertNotIn(None, claimed)
        concrete = tuple(item for item in claimed if item is not None)
        self.assertEqual(len({item.id for item in concrete}), 2)
        self.assertEqual(
            {item.status for item in concrete},
            {jobs.ReviewJobStatus.LEASED},
        )
        self.assertEqual({item.lease_generation for item in concrete}, {1})
        self.assertEqual({item.attempt_count for item in concrete}, {1})
        self.assertEqual(
            {item.lease_owner for item in concrete},
            {"worker-one", "worker-two"},
        )

        with self.runtime.transaction() as connection:
            self.assertIsNone(
                self.claim_job(
                    connection,
                    lease_owner="worker-three",
                    lease_duration=timedelta(minutes=2),
                )
            )

    def test_higher_priority_ready_job_is_claimed_first(self) -> None:
        first_pull = self.pull_request(provider_id=1009, number=19)
        second_pull = self.pull_request(provider_id=1010, number=20)
        first_subject = self.subject(first_pull, head_character="a")
        second_subject = self.subject(second_pull, head_character="c")
        _, lower = self.accept_job(
            first_pull,
            first_subject,
            request_key="github:manual:7601",
            priority=1,
        )
        _, higher = self.accept_job(
            second_pull,
            second_subject,
            request_key="github:manual:7602",
            priority=5,
        )
        assert isinstance(lower, jobs.EnqueuedJob)
        assert isinstance(higher, jobs.EnqueuedJob)

        with self.runtime.transaction() as connection:
            claimed = self.claim_job(
                connection,
                lease_owner="worker-priority",
                lease_duration=timedelta(minutes=2),
            )

        assert claimed is not None
        self.assertEqual(claimed.id, higher.job.id)

    def test_capacity_admission_is_exact_across_concurrent_requests(self) -> None:
        start = Barrier(2)

        def admit(index: int) -> review_runs.AdmittedReview | str:
            start.wait(timeout=5)
            try:
                with self.runtime.transaction() as connection:
                    return review_runs.admit_review_in_transaction(
                        connection,
                        self.admission_request(
                            provider_id=1100 + index,
                            pr_number=50 + index,
                            request_key=f"github:manual:capacity-{index}",
                            head="a" if index == 0 else "c",
                        ),
                        priority=0,
                        max_attempts=3,
                        active_job_limit=1,
                    )
            except jobs.ReviewQueueFull:
                return "full"

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = tuple(executor.map(admit, range(2)))

        self.assertEqual(sum(item == "full" for item in outcomes), 1)
        with self.runtime.transaction() as connection:
            counts = connection.execute(
                "SELECT "
                "(SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
        self.assertEqual(counts, (1, 1))

    def test_one_repository_cannot_hold_two_live_leases(self) -> None:
        first_pull = self.pull_request(provider_id=1200, number=61)
        second_pull = self.pull_request(provider_id=1200, number=62)
        self.accept_job(
            first_pull,
            self.subject(first_pull, head_character="a"),
            request_key="github:manual:repo-fairness-one",
        )
        self.accept_job(
            second_pull,
            self.subject(second_pull, head_character="c"),
            request_key="github:manual:repo-fairness-two",
        )
        start = Barrier(2)

        def claim(worker: str) -> jobs.ReviewJob | None:
            with self.runtime.transaction() as connection:
                start.wait(timeout=5)
                return self.claim_job(
                    connection,
                    lease_owner=worker,
                    lease_duration=timedelta(minutes=2),
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            claimed = tuple(executor.map(claim, ("worker-fair-one", "worker-fair-two")))

        self.assertEqual(sum(item is not None for item in claimed), 1)

    def split_into_parts(
        self,
        pull_request: registry.PullRequest,
        *,
        request_key: str,
        parts: int,
        max_attempts: int = 3,
    ) -> tuple[postgres_review_runs.RunStart, tuple[jobs.ReviewJob, ...]]:
        run, _ = self.accept_job(
            pull_request,
            self.subject(pull_request, head_character="a"),
            request_key=request_key,
            max_attempts=max_attempts,
        )
        with self.runtime.transaction() as connection:
            main = self.claim_job(
                connection, lease_owner="planner", lease_duration=timedelta(minutes=2)
            )
            assert main is not None and main.part == 0
            part_jobs = jobs.enqueue_part_jobs(connection, main=main, parts=parts)
            jobs.requeue_unstarted_job(
                connection,
                job_id=main.id,
                lease_owner="planner",
                lease_generation=main.lease_generation,
            )
        return run, part_jobs

    def test_waiting_reviews_get_a_turn_after_a_part_reports_or_retries(self) -> None:
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.model_connections SET max_concurrency = 1"
            )
        run, _ = self.split_into_parts(
            self.pull_request(provider_id=1320, number=80),
            request_key="github:manual:large", parts=12,
        )
        first, _ = self.claim_lease("large")
        pull = self.pull_request(provider_id=1321, number=81)
        other, _ = self.accept_job(
            pull, self.subject(pull, head_character="c"), request_key="github:manual:small"
        )
        with self.runtime.transaction() as connection:
            review_runs.fail_claimed_job_in_transaction(
                connection, job_id=first.id, lease_owner="large",
                lease_generation=first.lease_generation,
                failure_code=failure_codes.JOB_RETRYABLE_EXECUTION,
                retryable=True, retry_delay=timedelta(hours=1),
            )
        small, _ = self.claim_lease("small")
        self.assertEqual(small.review_run_id, other.run.id)

        # The returned lease goes behind the waiting parts. The delayed
        # retry neither blocks its siblings nor moves them an hour back.
        with self.runtime.transaction() as connection:
            jobs.requeue_unstarted_job(
                connection, job_id=small.id, lease_owner="small",
                lease_generation=small.lease_generation,
            )
        second, _ = self.claim_lease("large")
        self.assertEqual((second.review_run_id, second.part), (run.run.id, 2))
        with self.runtime.transaction() as connection:
            jobs.succeed_part_job(
                connection, job_id=second.id, review_run_id=second.review_run_id,
                lease_generation=second.lease_generation,
            )
        resumed, _ = self.claim_lease("small")
        self.assertEqual(resumed.id, small.id)

    def test_expired_parts_yield_but_returning_an_unstarted_retry_does_not(self) -> None:
        run, _ = self.split_into_parts(
            self.pull_request(provider_id=1322, number=82),
            request_key="github:manual:expiry", parts=3,
        )
        self.claim_lease("first")
        self.claim_lease("second")

        def enqueue(number: int) -> ReviewRunId:
            pull = self.pull_request(provider_id=1300 + number, number=number)
            other, _ = self.accept_job(
                pull, self.subject(pull, head_character="c"),
                request_key=f"github:manual:other:{number}",
            )
            return other.run.id

        waiting = enqueue(83)
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_jobs SET last_heartbeat_at = started_at, "
                "lease_expires_at = statement_timestamp() "
                "WHERE review_run_id = %s AND status = 'leased'", (run.run.id,),
            )
            review_runs.recover_expired_jobs_in_transaction(connection, limit=10)
        # The third part never held a lease. Its own due time still predates
        # the waiting review, but its siblings have used the review's turn.
        self.assertEqual(self.claim_lease("waiting")[0].review_run_id, waiting)
        self.assertEqual(self.claim_lease("third")[0].part, 3)

        retry, _ = self.claim_lease("retry")
        self.assertEqual(retry.part, 1)
        later = enqueue(84)
        with self.runtime.transaction() as connection:
            jobs.requeue_unstarted_job(
                connection, job_id=retry.id, lease_owner="retry",
                lease_generation=retry.lease_generation,
            )
        self.assertEqual(self.claim_lease("next")[0].part, 2)
        self.assertEqual(self.claim_lease("later")[0].review_run_id, later)

        with self.runtime.transaction() as connection:
            diagnostics = reporting.run_diagnostics(connection, run_id=run.run.id)
        self.assertCountEqual(
            [(item.part, item.lease_generation, item.failure_code) for item in diagnostics.attempts],
            [(part, 1, failure_codes.JOB_LEASE_EXPIRED) for part in (1, 2)],
        )

    def test_review_parts_run_side_by_side_while_the_main_job_waits(self) -> None:
        run, part_jobs = self.split_into_parts(
            self.pull_request(provider_id=1300, number=70),
            request_key="github:manual:parts",
            parts=4,
        )
        self.assertEqual([job.part for job in part_jobs], [1, 2, 3, 4])
        other_pull = self.pull_request(provider_id=1301, number=71)
        other_run, _ = self.accept_job(
            other_pull,
            self.subject(other_pull, head_character="c"),
            request_key="github:manual:beside-parts",
        )

        def claim(owner: str) -> jobs.ReviewJob | None:
            with self.runtime.transaction() as connection:
                return self.claim_job(
                    connection, lease_owner=owner, lease_duration=timedelta(minutes=2)
                )

        def succeed(job: jobs.ReviewJob) -> None:
            with self.runtime.transaction() as connection:
                jobs.succeed_part_job(
                    connection,
                    job_id=job.id,
                    review_run_id=job.review_run_id,
                    lease_generation=job.lease_generation,
                )

        first = [claim(f"worker-{index}") for index in range(3)]
        self.assertEqual([job.part if job else None for job in first], [1, 2, 3])
        # The fourth part waits for the per-review limit and the main job waits
        # for its parts, so the free slot goes to another repository's review.
        beside = claim("worker-beside")
        self.assertEqual(beside.review_run_id if beside else None, other_run.run.id)
        self.assertIsNone(claim("worker-full"))

        for job in first:
            assert job is not None
            succeed(job)
        last = claim("worker-last-part")
        self.assertEqual((last.review_run_id, last.part) if last else None, (run.run.id, 4))
        self.assertIsNone(claim("worker-before-last-report"))
        assert last is not None
        succeed(last)
        final = claim("worker-final")
        self.assertEqual((final.review_run_id, final.part) if final else None, (run.run.id, 0))

    def test_a_split_review_leaves_a_slot_to_other_reviews_during_its_handoff(self) -> None:
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.model_connections SET max_concurrency = 2"
            )
        pull = self.pull_request(provider_id=1310, number=80)
        run, _ = self.accept_job(
            pull, self.subject(pull, head_character="a"), request_key="github:manual:handoff"
        )
        instance = uuid4()
        with self.runtime.transaction() as connection:
            main = self.claim_job(
                connection, lease_owner="planner", lease_duration=timedelta(minutes=2)
            )
            assert main is not None
            session = jobs.WorkerLeaseSession(main.id, main.lease_generation)
            jobs.begin_model_execution(
                connection,
                session=session,
                runtime_key="shared",
                runtime_instance=instance,
                provider="openai-codex",
                model="gpt-test",
                reasoning_effort="high",
                identity_sha256="a" * 64,
                quota=None,
            )
            jobs.enqueue_part_jobs(connection, main=main, parts=2)
            jobs.requeue_unstarted_job(
                connection,
                job_id=main.id,
                lease_owner="planner",
                lease_generation=main.lease_generation,
            )
        other_pull = self.pull_request(provider_id=1311, number=81)
        other_run, _ = self.accept_job(
            other_pull,
            self.subject(other_pull, head_character="c"),
            request_key="github:manual:beside-handoff",
        )
        with self.runtime.transaction() as connection:
            # The planning session still runs, so the second slot is not a part's.
            beside = self.claim_job(
                connection, lease_owner="beside", lease_duration=timedelta(minutes=2)
            )
            jobs.finish_model_execution(
                connection, session=session, runtime_instance=instance
            )
            part = self.claim_job(
                connection, lease_owner="part", lease_duration=timedelta(minutes=2)
            )
        self.assertEqual(beside.review_run_id if beside else None, other_run.run.id)
        self.assertEqual((part.review_run_id, part.part) if part else None, (run.run.id, 1))

    def test_a_part_out_of_attempts_fails_the_review_and_every_job_of_it(self) -> None:
        for number, expire in enumerate((False, True), start=73):
            with self.subTest(expired_lease=expire):
                run, _ = self.split_into_parts(
                    self.pull_request(provider_id=1300 + number, number=number),
                    request_key=f"github:manual:part-dead:{number}",
                    parts=2,
                    max_attempts=1,
                )
                with self.runtime.transaction() as connection:
                    part = self.claim_job(
                        connection,
                        lease_owner="worker-last-attempt",
                        lease_duration=timedelta(minutes=2),
                    )
                    assert part is not None and part.part == 1
                    if expire:
                        connection.execute(
                            "UPDATE review_agent.review_jobs SET "
                            "last_heartbeat_at = started_at, "
                            "lease_expires_at = statement_timestamp() WHERE id = %s",
                            (part.id,),
                        )
                        review_runs.recover_expired_jobs_in_transaction(
                            connection, limit=10
                        )
                    else:
                        review_runs.fail_claimed_job_in_transaction(
                            connection,
                            job_id=part.id,
                            lease_owner="worker-last-attempt",
                            lease_generation=part.lease_generation,
                            failure_code=failure_codes.JOB_RETRYABLE_EXECUTION,
                            retryable=True,
                            retry_delay=timedelta(seconds=1),
                        )
                    statuses = connection.execute(
                        "SELECT part, status FROM review_agent.review_jobs "
                        "WHERE review_run_id = %s ORDER BY part",
                        (run.run.id,),
                    ).fetchall()
                    failed = postgres_review_runs.get_run(connection, run.run.id)
                self.assertEqual(failed.status, ReviewStatus.FAILED)
                self.assertEqual(
                    statuses, [(0, "failed"), (1, "dead_letter"), (2, "failed")]
                )

    PART_FILES = (("api/a.py", "api/b.py"), ("web/c.py",))

    def planned_review(
        self, *, provider_id: int
    ) -> tuple[ReviewRunId, jobs.WorkerLeaseSession, review_runs.RunSubject]:
        """A leased main job whose changed files are registered and not yet split."""
        pull = self.pull_request(provider_id=provider_id, number=90)
        run, _ = self.accept_job(
            pull,
            self.subject(pull, head_character="a"),
            request_key=f"github:manual:split:{provider_id}",
        )
        support.register_changed_files(
            self.runtime,
            run_id=run.run.id,
            files=tuple(
                review_runs.RunChangedFile(path=path, change_status="modified")
                for part in self.PART_FILES
                for path in part
            ),
            changed_files_reported=3,
            registration_complete=True,
        )
        with self.runtime.transaction() as connection:
            main = self.claim_job(
                connection, lease_owner="planner", lease_duration=timedelta(minutes=2)
            )
            assert main is not None
            postgres_review_runs.advance_phase(connection, run.run.id, ReviewPhase.FETCHING_PR)
        return (
            run.run.id,
            jobs.WorkerLeaseSession(main.id, main.lease_generation),
            review_runs.RunSubject(
                repository=f"team/service-{provider_id}", pr_number=90, run_id=int(run.run.id)
            ),
        )

    def claim_lease(self, owner: str) -> tuple[jobs.ReviewJob, jobs.WorkerLeaseSession]:
        with self.runtime.transaction() as connection:
            job = self.claim_job(
                connection, lease_owner=owner, lease_duration=timedelta(minutes=2)
            )
        assert job is not None
        return job, jobs.WorkerLeaseSession(job.id, job.lease_generation)

    def test_splitting_a_review_commits_parts_and_releases_the_main_job_together(
        self,
    ) -> None:
        run_id, lease, _ = self.planned_review(provider_id=1320)
        plan = ReviewPartPlan(parts=self.PART_FILES, unassigned=())

        created = review_parts.split_review(
            self.runtime, run_id=run_id, lease=lease, plan=plan
        )

        with self.runtime.transaction() as connection:
            queue = connection.execute(
                "SELECT part, status, attempt_count FROM review_agent.review_jobs "
                "WHERE review_run_id = %s ORDER BY part",
                (run_id,),
            ).fetchall()
            owners = connection.execute(
                "SELECT path, part FROM review_agent.review_run_files "
                "WHERE review_run_id = %s ORDER BY path",
                (run_id,),
            ).fetchall()
            phase = postgres_review_runs.get_run(connection, run_id).phase
        self.assertEqual(created, 2)
        self.assertEqual(queue, [(0, "queued", 0), (1, "queued", 0), (2, "queued", 0)])
        self.assertEqual(owners, [("api/a.py", 1), ("api/b.py", 1), ("web/c.py", 2)])
        self.assertEqual(phase, ReviewPhase.COLLECTING_DIFF)
        # The released planning lease cannot split the review a second time.
        with self.assertRaises(jobs.ReviewJobLeaseLost):
            review_parts.split_review(
                self.runtime, run_id=run_id, lease=lease, plan=plan
            )

    def test_beginning_a_large_review_splits_it_from_the_changed_files_it_registers(
        self,
    ) -> None:
        pull = self.pull_request(provider_id=1330, number=91)
        run, _ = self.accept_job(
            pull, self.subject(pull, head_character="a"), request_key="github:manual:begin-split"
        )
        _, lease = self.claim_lease("main")
        client = Mock()
        client.get_review_pull.return_value = SimpleNamespace(
            repository="team/service-1330",
            pr_number=91,
            payload={
                "state": "open",
                "base": {"sha": "b" * 40},
                "head": {"sha": "a" * 40},
                "changed_files": 3,
            },
        )
        client.get_changed_files_page.return_value = ReviewSourceBytes(
            state="ok", truncated=False, headers={},
            body=json.dumps([
                {"filename": f"src/{name}.py", "status": "modified", "sha": "c" * 40,
                 "additions": 1, "deletions": 1, "changes": 2,
                 "patch": "@@ -1 +1 @@\n-old\n+" + "x" * 300_000}
                for name in "abc"
            ]).encode(),
        )

        def initialize(
            session: jobs.WorkerLeaseSession, *, window: ModelWindow | None
        ) -> object:
            return review_source_initialization.initialize_review(
                GatewaySourceSession(run_id=int(run.run.id), lease=session, client=client),
                self.runtime,
                TEST_REVIEW_CONTRACT,
                split_window=window,
            )

        split = initialize(
            lease,
            window=ModelWindow(
                context_tokens=500_000,
                result_chars=100_000,
                turn_chars=200_000,
                compaction_tokens=400_000,
            ),
        )

        with self.runtime.transaction() as connection:
            queue = connection.execute(
                "SELECT part, status FROM review_agent.review_jobs "
                "WHERE review_run_id = %s ORDER BY part",
                (run.run.id,),
            ).fetchall()
            owners = connection.execute(
                "SELECT path, part FROM review_agent.review_run_files "
                "WHERE review_run_id = %s ORDER BY path",
                (run.run.id,),
            ).fetchall()
        # A 500K-token window prefers parts of about 372,000 diff characters, so
        # each 300,000-character diff is one part.
        self.assertEqual(split.parts_planned, 3)
        self.assertEqual(
            queue, [(0, "queued"), (1, "queued"), (2, "queued"), (3, "queued")]
        )
        self.assertEqual(owners, [("src/a.py", 1), ("src/b.py", 2), ("src/c.py", 3)])
        # A part session initializes the same review without planning it again.
        part, part_lease = self.claim_lease("part")
        resumed = initialize(part_lease, window=None)
        self.assertEqual((part.part, resumed.parts, resumed.parts_planned), (1, 3, 0))
        self.assertEqual(resumed.phase, "collecting_diff")

    def test_truncated_listing_replays_one_page_before_the_first_gap(self) -> None:
        self._check_diff_resume(split=True)

    def test_a_reclaimed_main_job_must_read_a_truncated_path_from_zero(self) -> None:
        self._check_diff_resume(split=False)

    def _check_diff_resume(self, *, split: bool) -> None:
        run_id, lease, subject = self.planned_review(provider_id=1331)
        if split:
            review_parts.split_review(
                self.runtime, run_id=run_id, lease=lease,
                plan=ReviewPartPlan(parts=self.PART_FILES, unassigned=()),
            )
            _, lease = self.claim_lease("reader")
            review_parts.begin_part(self.runtime, run_id=run_id, lease=lease)
        client = Mock()
        client.get_review_pull.return_value = SimpleNamespace(
            repository=subject.repository, pr_number=subject.pr_number,
            payload={"state": "open", "base": {"sha": "b" * 40}, "head": {"sha": "a" * 40},
                     "changed_files": 3},
        )
        window = ModelWindow(500_000, 160_000, 200_000, 400_000)
        size = source_tools.capacity.for_window(window).text_page_max_chars
        text = "diff --git a/api/a.py b/api/a.py\n@@ -1 +1 @@\n-old\n+" + "å" * (4 * size) + "\n"
        client.get_review_diff.return_value = ReviewSourceBytes("ok", text.encode(), False, {})

        def bind():
            tool_runtime.register_execution_window(lease.job_id, lease.lease_generation, window)
            self.addCleanup(tool_runtime.release_execution_window, lease.job_id, lease.lease_generation)
            return GatewaySourceSession(run_id=run_id, lease=lease, client=client)

        def read(offset: int):
            return json.loads(source_tools.pr_diff(
                {"run_id": run_id, "path": "api/a.py", "start_char": offset},
                session_id=lease.encode(),
            ))

        def truncated():
            return json.loads(source_tools.pr_files(
                {"run_id": run_id, "diff_state": "truncated"}, session_id=lease.encode()
            ))["items"]

        with (
            patch.object(source_tools, "gateway_source_session", return_value=bind()) as gateway,
            patch.object(source_tools, "postgres_runtime", return_value=self.runtime),
            patch.object(tool_runtime, "postgres_runtime", return_value=self.runtime),
            patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache()),
        ):
            read(3 * size)
            self.assertEqual(truncated()[0]["resume_start_char"], 0)
            read(0)
            read(size)  # Lost before compression. The next gap starts at 2 * size.
            entry, = truncated()
            self.assertEqual(truncated(), [entry])
            self.assertEqual(entry["resume_start_char"], size)
            if not split:
                with self.runtime.transaction() as connection:
                    connection.execute(
                        "UPDATE review_agent.review_jobs SET last_heartbeat_at = started_at, "
                        "lease_expires_at = statement_timestamp() WHERE id = %s",
                        (lease.job_id,),
                    )
                    review_runs.recover_expired_jobs_in_transaction(connection, limit=1)
                prior = lease
                _, lease = self.claim_lease("retry")
                self.assertEqual(lease.job_id, prior.job_id)
                self.assertEqual(lease.lease_generation, prior.lease_generation + 1)
                gateway.return_value = bind()
                self.assertEqual(truncated()[0].get("resume_start_char", 0), 0)
                return
            page = read(entry["resume_start_char"])
            self.assertEqual(page["diff"], text[size:2 * size])
            self.assertEqual(read(size), page)
            for index in range(2, 5):
                self.assertEqual(page["next_start_char"], index * size)
                page = read(page["next_start_char"])
            self.assertIsNone(page["next_start_char"])
            self.assertEqual(truncated(), [])
            summary = review_runs.summarize_coverage(self.runtime, run_id)
            self.assertEqual(summary.changed_paths_with_complete_diff, 1)

    def test_a_part_reports_only_after_its_own_attempt_read_its_files(self) -> None:
        run_id, lease, subject = self.planned_review(provider_id=1321)
        review_parts.split_review(
            self.runtime,
            run_id=run_id,
            lease=lease,
            plan=ReviewPartPlan(parts=self.PART_FILES, unassigned=()),
        )
        part, part_lease = self.claim_lease("first-attempt")
        briefing = review_parts.begin_part(
            self.runtime, run_id=run_id, lease=part_lease
        )
        self.assertEqual(
            (briefing.part, briefing.parts, briefing.assigned_files, briefing.earlier),
            (1, 2, 2, ()),
        )
        # One own file, and a file the other part owns.
        review_runs.record_live_diff_result(
            self.runtime,
            subject,
            review_runs.DiffExposure(exposed_paths=("api/a.py", "web/c.py")),
            part=1,
        )
        with self.assertRaises(review_parts.PartReadingIncomplete) as incomplete:
            review_parts.stage_report(
                self.runtime, run_id=run_id, lease=part_lease, report={"findings": [], "notes": []}
            )
        self.assertEqual((incomplete.exception.unread, incomplete.exception.assigned), (1, 2))

        # The session is lost. Its retry is a new reviewer that has read nothing.
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_jobs SET last_heartbeat_at = started_at, "
                "lease_expires_at = statement_timestamp() WHERE id = %s",
                (part.id,),
            )
            review_runs.recover_expired_jobs_in_transaction(connection, limit=10)
        # The other part has waited longer and is claimed first.
        self.assertEqual(self.claim_lease("other-part")[0].part, 2)
        retry, retry_lease = self.claim_lease("second-attempt")
        self.assertEqual((retry.id, retry.lease_generation), (part.id, 2))

        def states() -> list[tuple[object, ...]]:
            with self.runtime.transaction() as connection:
                return connection.execute(
                    "SELECT path, diff_state FROM review_agent.review_run_files "
                    "WHERE review_run_id = %s ORDER BY path",
                    (run_id,),
                ).fetchall()

        # Even a retry that skips review_agent_begin cannot hand in what its
        # predecessor read.
        self.assertEqual(states()[0], ("api/a.py", "complete"))
        with self.assertRaises(review_parts.PartReadingIncomplete) as inherited:
            review_parts.stage_report(
                self.runtime, run_id=run_id, lease=retry_lease, report={"findings": [], "notes": []}
            )
        self.assertEqual((inherited.exception.unread, inherited.exception.assigned), (2, 2))
        self.assertEqual(
            states(), [("api/a.py", "unseen"), ("api/b.py", "unseen"), ("web/c.py", "unseen")]
        )
        review_runs.record_live_diff_result(
            self.runtime,
            subject,
            review_runs.DiffExposure(exposed_paths=("api/a.py", "api/b.py")),
            part=1,
        )
        # Beginning again in the same attempt keeps what it has read.
        review_parts.begin_part(self.runtime, run_id=run_id, lease=retry_lease)
        self.assertEqual(
            states(), [("api/a.py", "complete"), ("api/b.py", "complete"), ("web/c.py", "unseen")]
        )
        report = {"findings": [], "notes": ["save() can now return None"]}
        self.assertEqual(
            review_parts.stage_report(
                self.runtime, run_id=run_id, lease=retry_lease, report=report
            ),
            1,
        )
        with self.runtime.transaction() as connection:
            self.assertEqual(jobs.get_job(connection, part.id).status, jobs.ReviewJobStatus.SUCCEEDED)

    def test_the_final_session_is_told_which_part_reports_it_has_not_received(self) -> None:
        run_id, lease, subject = self.planned_review(provider_id=1322)
        review_parts.split_review(
            self.runtime,
            run_id=run_id,
            lease=lease,
            plan=ReviewPartPlan(parts=self.PART_FILES, unassigned=()),
        )
        # Both reports fit in 7,000 characters, but the spare share does not.
        notes = ["n" * 300] * 8
        earlier: list[tuple[int, ...]] = []
        for number, paths in enumerate(self.PART_FILES, start=1):
            _, part_lease = self.claim_lease(f"part-{number}")
            briefing = review_parts.begin_part(
                self.runtime, run_id=run_id, lease=part_lease
            )
            earlier.append(tuple(report.part for report in briefing.earlier))
            review_runs.record_live_diff_result(
                self.runtime,
                subject,
                review_runs.DiffExposure(exposed_paths=paths),
                part=number,
            )
            review_parts.stage_report(
                self.runtime,
                run_id=run_id,
                lease=part_lease,
                report={"findings": [], "notes": [f"note from part {number}", *notes]},
            )
        # A part that starts after another has reported is told what it found.
        self.assertEqual(earlier, [(), (1,)])

        final, final_lease = self.claim_lease("final")
        self.assertEqual(final.part, 0)
        self.assertEqual(
            review_parts.unread_reports(self.runtime, run_id=run_id, lease=final_lease),
            (1, 2),
        )
        # A correct return value can still hide a full transfer on every read.
        report_rows: list[int] = []
        execute = psycopg.Cursor.execute

        def count_reports(cursor, *args, **kwargs):
            result = execute(cursor, *args, **kwargs)
            if any(column.name == "report" for column in cursor.description or ()):
                report_rows.append(cursor.rowcount)
            return result

        with patch.object(psycopg.Cursor, "execute", count_reports):
            self.assertEqual(
                review_parts.load_report(self.runtime, run_id=run_id, part=1),
                (2, {"findings": [], "notes": ["note from part 1", *notes]}),
            )
            with self.assertRaisesRegex(review_parts.ReviewPartError, "no report"):
                review_parts.load_report(self.runtime, run_id=run_id, part=3)
        self.assertEqual(report_rows, [1, 0])
        review_parts.confirm_report_read(
            self.runtime, run_id=run_id, lease=final_lease, part=1
        )
        self.assertEqual(
            review_parts.unread_reports(self.runtime, run_id=run_id, lease=final_lease),
            (2,),
        )

        # A retry cannot use the previous final session's receipt as proof
        # that the reports fit its own smaller response window.
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_jobs SET last_heartbeat_at = started_at, "
                "lease_expires_at = statement_timestamp() WHERE id = %s", (final.id,),
            )
            review_runs.recover_expired_jobs_in_transaction(connection, limit=1)
        retry, lease = self.claim_lease("retry")
        self.assertEqual((retry.id, retry.lease_generation), (final.id, final.lease_generation + 1))
        window = ModelWindow(128_000, 7_000, 7_000, 102_400)
        tool_runtime.register_execution_window(lease.job_id, lease.lease_generation, window)
        self.addCleanup(tool_runtime.release_execution_window, lease.job_id, lease.lease_generation)
        source = GatewaySourceSession(run_id=run_id, lease=lease, client=Mock())
        with (
            patch.object(part_tools, "gateway_source_session", return_value=source),
            patch.object(part_tools, "postgres_runtime", return_value=self.runtime),
            patch.object(tool_runtime, "postgres_runtime", return_value=self.runtime),
        ):
            result = json.loads(part_tools.review_part_report(
                {"run_id": run_id, "part": 2}, session_id=lease.encode()
            ))
        self.assertIn("response budget", result.get("error", ""))
        self.assertEqual(
            review_parts.unread_reports(self.runtime, run_id=run_id, lease=lease), (1, 2)
        )

    def test_priority_aging_prevents_an_old_ready_job_from_starving(self) -> None:
        old_pull = self.pull_request(provider_id=1300, number=71)
        new_pull = self.pull_request(provider_id=1301, number=72)
        _, old_job = self.accept_job(
            old_pull,
            self.subject(old_pull, head_character="a"),
            request_key="github:manual:aging-old",
            priority=0,
        )
        self.accept_job(
            new_pull,
            self.subject(new_pull, head_character="c"),
            request_key="github:manual:aging-new",
            priority=5,
        )
        assert isinstance(old_job, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_jobs "
                "SET created_at = statement_timestamp() - INTERVAL '2 hours', "
                "available_at = statement_timestamp() - INTERVAL '2 hours' "
                "WHERE id = %s",
                (old_job.job.id,),
            )
            claimed = self.claim_job(
                connection,
                lease_owner="worker-aging",
                lease_duration=timedelta(minutes=2),
            )

        assert claimed is not None
        self.assertEqual(claimed.id, old_job.job.id)

    def test_operator_can_inspect_release_and_cancel_active_work(self) -> None:
        pull_request = self.pull_request(provider_id=1400, number=81)
        started, accepted = self.accept_job(
            pull_request,
            self.subject(pull_request, head_character="a"),
            request_key="github:manual:operator-control",
        )
        assert isinstance(accepted, jobs.EnqueuedJob)
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_jobs "
                "SET available_at = statement_timestamp() + INTERVAL '1 hour' "
                "WHERE id = %s",
                (accepted.job.id,),
            )

        reports = inspection.list_review_jobs(self.runtime, limit=10)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].repository, "team/service-1400")
        released = inspection.retry_review_job(
            self.runtime, job_id=accepted.job.id
        )
        self.assertLess(
            released.available_at, accepted.job.available_at + timedelta(hours=1)
        )

        cancelled = inspection.cancel_review_job(
            self.runtime, job_id=accepted.job.id
        )
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, started.run.id)
        self.assertEqual(cancelled.status, jobs.ReviewJobStatus.FAILED)
        self.assertEqual(run.status, ReviewStatus.FAILED)
        self.assertEqual(run.failure_code, failure_codes.OPERATOR_CANCELLED)


if __name__ == "__main__":
    unittest.main()
