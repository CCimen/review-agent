from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import unittest
from functools import cached_property
from uuid import uuid4
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = ROOT / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.operations import inspection
from review_agent.domain import input_checks
from review_agent.review import (
    decisions as review_decisions,
    findings as review_findings,
    runs as review_runs,
)
from review_agent.domain.finding import FindingInput
from review_agent.domain.publication import (
    PublicationFindingInput,
    PublicationFindingOutcome,
    PublicationPartInput,
    PublicationPartType,
    resolve_publication_plan,
)
from review_agent.domain.review import DiffState, ReviewPhase, ReviewPurpose
from review_agent.postgres import (
    publications,
    quality_report,
    registry,
    reporting,
    review_runs as postgres_review_runs,
    webhook_deliveries,
)
from review_agent.postgres.runtime import PostgreSQLRuntime
from review_agent.postgres.migrations import runner
from review_agent.settings import PostgresDatabaseUrl
from tests import support


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class PostgreSQLOperatorReportingTests(unittest.TestCase):
    repository = "example-org/example-repository"
    provider_repository_id = 930
    head_sha = "a" * 40

    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)
        self.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        self.runtime.open()
        self.addCleanup(self.runtime.close)

    @cached_property
    def admin_access(self):
        from review_agent.postgres.team_access import AccessRequest

        user_id = uuid4()
        with self.runtime.transaction() as connection:
            connection.execute(
                "INSERT INTO review_agent.admin_users (id, email, hashed_password, is_superuser, is_platform_owner) VALUES (%s, 'report-test@example.test', 'unused-test-password-hash', true, true)",
                (user_id,),
            )
        return AccessRequest(user_id)

    def register_repository(self) -> None:
        with self.runtime.transaction() as connection:
            registry.ensure_repository(
                connection,
                registry.RepositoryDefinition(
                    provider="github",
                    provider_repository_id=self.provider_repository_id,
                    full_name=self.repository,
                ),
            )

    def register_webhook(self) -> webhook_deliveries.WebhookDelivery:
        with self.runtime.transaction() as connection:
            result = webhook_deliveries.register_delivery(
                connection,
                definition=webhook_deliveries.DeliveryDefinition(
                    delivery_guid=str(uuid4()),
                    event="issue_comment",
                    action="created",
                    payload_sha256="a" * 64,
                    provider_installation_id=7001,
                    provider_repository_id=self.provider_repository_id,
                    repository_full_name=self.repository,
                    command_category=webhook_deliveries.CommandCategory.REVIEW,
                    normalized_schema_version=1,
                    normalized_payload={"command": "review", "pull_request_number": 12},
                ),
                max_attempts=3,
            )
        return result.delivery

    def test_queue_inventory_exposes_waiting_webhook_and_missing_consumer(self) -> None:
        from unittest.mock import Mock
        from review_agent.operations import readiness

        self.register_webhook()
        with self.runtime.transaction() as connection:
            connection.execute(
                """UPDATE review_agent.github_webhook_deliveries
                   SET received_at = statement_timestamp() - interval '10 minutes',
                       available_at = statement_timestamp() - interval '5 minutes'"""
            )
        self.runtime.readiness()
        completed = subprocess.run(
            [sys.executable, "-m", "review_agent.cli.admin", "queues", "inspect"],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(PACKAGE_ROOT), "REVIEW_AGENT_DATABASE_URL": DSN},
            check=True,
            capture_output=True,
            text=True,
        )
        inventory = json.loads(completed.stdout)
        self.assertEqual(inventory["webhooks"]["waiting"], 1)
        self.assertEqual(inventory["webhooks"]["due"], 1)
        self.assertEqual(inventory["webhooks"]["live_workers"], 0)
        self.assertGreaterEqual(inventory["webhooks"]["oldest_due_age_seconds"], 300)
        report = readiness.doctor(
            {}, runtime=self.runtime, gateway=Mock(), hermes_probe=lambda: True
        )
        queue_check = next(check for check in report.checks if check.name == "queues")
        self.assertEqual(queue_check.status, "error")
        self.assertIn("webhook", queue_check.detail)

    def test_queue_report_preserves_cooldowns_and_includes_failure_notice_delivery(self) -> None:
        from unittest.mock import Mock
        from tests.test_postgres_jobs import TEST_REVIEW_CONTRACT
        from review_agent.operations import readiness
        from review_agent.review import contract as review_contract
        from review_agent.postgres import jobs

        self.register_webhook()
        with self.runtime.transaction() as connection:
            leased = webhook_deliveries.claim_next_delivery(
                connection, lease_owner="queue-test", lease_duration=timedelta(minutes=2)
            )
            assert leased is not None
            webhook_deliveries.finish_delivery(
                connection, delivery_id=leased.id, lease_owner="queue-test",
                lease_generation=leased.lease_generation,
                status=webhook_deliveries.TerminalStatus.REJECTED,
                actor="queue-test", failure_code="review_permission_denied",
            )
        delayed = self.register_webhook()
        with self.runtime.transaction() as connection:
            leased = webhook_deliveries.claim_next_delivery(
                connection, lease_owner="queue-test", lease_duration=timedelta(minutes=2)
            )
            assert leased is not None and leased.id == delayed.id
            webhook_deliveries.retry_or_fail_delivery(
                connection, delivery_id=leased.id, lease_owner="queue-test",
                lease_generation=leased.lease_generation, actor="queue-test",
                failure_code="review_waiting_for_capacity", waiting_for_capacity=True,
                retry_delay=timedelta(hours=1),
            )
        queued = self.start(
            pr_number=90, request_suffix="quota-wait",
            resolved_config=review_contract.resolved_config(
                TEST_REVIEW_CONTRACT,
                model_route=review_contract.ModelRoute(None, 1, 1, 1),
            ),
        )
        failed = self.start(pr_number=91, request_suffix="failure-notice-wait")
        reviewed = self.start(pr_number=92, request_suffix="publication-wait")
        publication = self.prepare_publication(
            reviewed, self.record_finding(reviewed, findings=()), key_character="e"
        )
        with self.runtime.transaction() as connection:
            jobs.enqueue_run(
                connection, review_run_id=queued.run.id, priority=0,
                max_attempts=3, active_job_limit=10,
            )
            postgres_review_runs.fail_run(connection, failed.run.id, failure_code="review_failed")
            connection.execute("UPDATE review_agent.model_connections SET state = 'disabled' WHERE id = 1")
            connection.execute(
                """UPDATE review_agent.model_accounts
                   SET quota_wait_until = statement_timestamp() + interval '1 hour'
                   WHERE connection_id = 1 AND provider = 'openai-codex'"""
            )
            connection.execute(
                """UPDATE review_agent.publications
                   SET delivery_available_at = statement_timestamp() + interval '1 hour'
                   WHERE id = %s""", (publication.id,),
            )
            connection.execute(
                """UPDATE review_agent.review_runs
                   SET failure_status_delivery_available_at = statement_timestamp() + interval '1 hour'
                   WHERE id = %s""", (failed.run.id,),
            )
        snapshot = inspection.queue_health(self.runtime)
        queues = {queue.kind: queue for queue in snapshot.progress}
        self.assertEqual(snapshot.publication_queue.pending, 2)
        self.assertEqual(queues["review"].cooldown_waiting, 1)
        self.assertEqual(queues["review"].next_available_at, queues["review"].cooldown_until)
        self.assertEqual(queues["webhook"].last_terminal_reason, "review_permission_denied")
        self.assertEqual(queues["webhook"].capacity_waiting, 1)
        self.assertIsNotNone(queues["webhook"].last_progress_at)
        for kind, delayed_count in (("review", 1), ("publisher", 2), ("webhook", 1)):
            with self.subTest(queue=kind):
                self.assertEqual((queues[kind].due, queues[kind].paused_due), (0, 0))
                self.assertEqual(queues[kind].delayed, delayed_count)
                self.assertIsNone(queues[kind].oldest_due_at)
                self.assertGreater(queues[kind].next_available_at, snapshot.generated_at)
        report = readiness.doctor(
            {}, runtime=self.runtime, gateway=Mock(), hermes_probe=lambda: True
        )
        self.assertEqual(next(check for check in report.checks if check.name == "queues").status, "ready")

    def test_review_history_distinguishes_review_retry_and_expired_worker(self) -> None:
        from review_agent.console import application as console_application
        from review_agent.review import contract as review_contract
        from review_agent.postgres import jobs
        from tests.test_postgres_jobs import TEST_REVIEW_CONTRACT

        run = self.start(
            pr_number=93,
            request_suffix="progress-review",
            resolved_config=review_contract.resolved_config(
                TEST_REVIEW_CONTRACT,
                model_route=review_contract.ModelRoute(None, 1, 1, 1),
            ),
        )
        with self.runtime.transaction() as connection:
            jobs.enqueue_run(connection, review_run_id=run.run.id, priority=0,
                             max_attempts=3, active_job_limit=10)
            connection.execute(
                "UPDATE review_agent.review_jobs SET available_at = statement_timestamp() + interval '1 hour' WHERE review_run_id = %s",
                (run.run.id,),
            )
        waiting = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(run.run.id)
        )
        self.assertEqual(waiting.item.state, "queued")
        self.assertGreater(waiting.item.next_attempt_at, datetime.now(timezone.utc))
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_jobs SET available_at = created_at WHERE review_run_id = %s",
                (run.run.id,),
            )
            claim = jobs.claim_next_job(connection, lease_owner="progress-test",
                                        lease_duration=timedelta(minutes=5),
                                        priority_aging_interval=timedelta(minutes=5))
            self.assertIsNotNone(claim)
        active = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(run.run.id)
        )
        self.assertEqual(active.item.state, "running")
        self.assertIsNone(active.item.next_attempt_at)
        with self.runtime.transaction() as connection:
            connection.execute(
                """UPDATE review_agent.review_jobs
                   SET created_at = created_at - interval '3 minutes',
                       started_at = started_at - interval '3 minutes',
                       last_heartbeat_at = statement_timestamp() - interval '2 minutes',
                       lease_expires_at = statement_timestamp() - interval '1 minute'
                   WHERE review_run_id = %s""", (run.run.id,),
            )
        expired = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(run.run.id)
        )
        self.assertEqual(expired.item.state, "stalled")

    def test_waiting_review_reports_the_earliest_part_and_restricts_connection_status(self) -> None:
        from review_agent.console import application as console_application
        from review_agent.postgres import jobs
        from review_agent.review import contract as review_contract
        from tests.test_postgres_jobs import TEST_REVIEW_CONTRACT

        run = self.start(
            pr_number=95, request_suffix="waiting-parts",
            resolved_config=review_contract.resolved_config(
                TEST_REVIEW_CONTRACT, model_route=review_contract.ModelRoute(None, 1, 1, 1),
            ),
        )
        with self.runtime.transaction() as connection:
            main = jobs.enqueue_run(connection, review_run_id=run.run.id, priority=0,
                                    max_attempts=3, active_job_limit=10)
            jobs.enqueue_part_jobs(connection, main=main.job, parts=2)
            connection.execute(
                "UPDATE review_agent.review_jobs SET available_at = created_at + interval '1 hour' WHERE part = 1"
            )

        def waiting():
            return console_application.history(self.runtime, access=self.admin_access).items[0]

        self.assertIsNone(waiting().next_attempt_at)  # Part 2 is ready now.
        with self.runtime.transaction() as connection:
            earliest = connection.execute(
                "UPDATE review_agent.review_jobs SET available_at = created_at + interval '5 minutes' "
                "WHERE part = 2 RETURNING available_at"
            ).fetchone()[0]
        self.assertEqual(waiting().next_attempt_at, earliest)
        with self.runtime.transaction() as connection:
            connection.execute(
                """UPDATE review_agent.review_jobs SET status = 'dead_letter', attempt_count = max_attempts,
                       completed_at = statement_timestamp(), failure_code = 'review_failed' WHERE part = 1"""
            )
            connection.execute("UPDATE review_agent.model_connections SET state = 'disabled' WHERE id = 1")
        item = waiting()
        self.assertEqual(item.next_attempt_at, earliest)
        self.assertTrue(item.model_connection_paused)
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.admin_users SET is_platform_owner = false WHERE id = %s",
                (self.admin_access.user_id,),
            )
        self.assertTrue(waiting().model_connection_paused)
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.admin_users SET is_superuser = false, is_global_viewer = true WHERE id = %s",
                (self.admin_access.user_id,),
            )
        self.assertIsNone(waiting().model_connection_paused)

    @staticmethod
    def record_model_start(
        connection: psycopg.Connection, job_id: int, generation: int, *, finished: bool
    ) -> None:
        connection.execute(
            "INSERT INTO review_agent.model_executions "
            "(job_id, lease_generation, connection_id, provider, account_revision, "
            "runtime_instance, finished_at) VALUES "
            "(%s, %s, 1, 'openai-codex', 1, %s, CASE WHEN %s THEN statement_timestamp() END)",
            (job_id, generation, uuid4(), finished),
        )

    def test_a_review_split_into_parts_stays_one_request_with_its_activity_and_usage(
        self,
    ) -> None:
        from review_agent.console import application as console_application
        from review_agent.review import contract as review_contract
        from review_agent.postgres import jobs
        from tests.test_postgres_jobs import TEST_REVIEW_CONTRACT

        shared_config = review_contract.resolved_config(
            TEST_REVIEW_CONTRACT, model_route=review_contract.ModelRoute(None, 1, 1, 1),
        )
        run = self.start(pr_number=95, request_suffix="split-review", resolved_config=shared_config)

        def claim(connection: object, owner: str) -> jobs.ReviewJob:
            job = jobs.claim_next_job(
                connection, lease_owner=owner, lease_duration=timedelta(minutes=5),
                priority_aging_interval=timedelta(minutes=5),
            )
            assert job is not None
            return job

        with self.runtime.transaction() as connection:
            jobs.enqueue_run(connection, review_run_id=run.run.id, priority=0,
                             max_attempts=3, active_job_limit=10)
            main = claim(connection, "planner")
            jobs.enqueue_part_jobs(connection, main=main, parts=3)
            jobs.requeue_unstarted_job(
                connection, job_id=main.id, lease_owner="planner",
                lease_generation=main.lease_generation,
            )
            part = claim(connection, "part")
            self.assertEqual(part.part, 1)
            for job in (main, part):
                self.record_model_start(connection, job.id, 1, finished=True)

        def report_tokens(job: jobs.ReviewJob, tokens: int) -> None:
            with self.runtime.transaction() as connection:
                connection.execute(
                    "INSERT INTO review_agent.review_attempt_usage "
                    "(job_id, lease_generation, prompt_tokens, completion_tokens, total_tokens) "
                    "VALUES (%s, 1, %s, 0, %s)",
                    (job.id, tokens, tokens),
                )

        now = datetime.now(timezone.utc)

        def usage():
            return console_application.usage(
                self.runtime, access=self.admin_access, start=now - timedelta(days=1),
                end=now + timedelta(days=1), dimension="repository",
            ).totals

        report_tokens(main, 10)
        # One report cannot cover another job with the same lease generation.
        partial = usage()
        self.assertEqual((partial.model_starts, partial.reported_model_starts), (2, 1))
        report_tokens(part, 30)
        history = console_application.history(self.runtime, access=self.admin_access)
        self.assertEqual([item.id for item in history.items], [run.run.id])
        item = history.items[0]
        # The main job waits in the queue while a part holds the live lease.
        self.assertEqual(item.state, "running")
        self.assertEqual(
            (item.usage.started_attempts, item.usage.reported_attempts, item.usage.total_tokens),
            (2, 2, 40),
        )
        totals = usage()
        self.assertEqual(
            (totals.requests, totals.started_attempts, totals.reported_attempts, totals.total_tokens),
            (1, 2, 2, 40),
        )
        self.assertEqual((totals.model_starts, totals.reported_model_starts), (2, 2))
        with self.runtime.transaction() as connection:
            other_id = connection.execute(
                """INSERT INTO review_agent.model_connections (runtime_key, name, state)
                   VALUES ('other', 'Other', 'enabled') RETURNING id"""
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO review_agent.model_accounts (connection_id, provider) VALUES (%s, %s)",
                (other_id, TEST_REVIEW_CONTRACT.model_provider),
            )
        other = self.start(
            pr_number=96,
            request_suffix="other-connection",
            resolved_config=review_contract.resolved_config(
                TEST_REVIEW_CONTRACT,
                model_route=review_contract.ModelRoute(None, other_id, 1, 1),
            ),
        )
        shared = self.start(pr_number=97, request_suffix="shared-connection", resolved_config=shared_config)
        with self.runtime.transaction() as connection:
            for queued in (other, shared):
                jobs.enqueue_run(connection, review_run_id=queued.run.id, priority=0,
                                 max_attempts=3, active_job_limit=10)

        # Two parts and two independent reviews are due. The waiting planner is not.
        for connection_id, state, paused_due, shared_paused, other_paused in (
            (other_id, "disabled", 1, False, True),
            (1, "disabled", 4, True, True),
            (other_id, "enabled", 3, True, False),
            (1, "enabled", 0, False, False),
        ):
            with self.runtime.transaction() as connection:
                connection.execute(
                    "UPDATE review_agent.model_connections SET state = %s WHERE id = %s",
                    (state, connection_id),
                )
            snapshot = inspection.queue_health(self.runtime)
            self.assertEqual(snapshot.review_queue.active, 3)
            queues = {queue.kind: queue for queue in snapshot.progress}
            review = queues["review"]
            self.assertEqual((review.waiting, review.leased, review.due, review.paused_due), (4, 1, 4, paused_due))
            history = console_application.history(self.runtime, access=self.admin_access)
            self.assertEqual(
                {item.id: item.model_connection_paused for item in history.items},
                {run.run.id: None, shared.run.id: shared_paused, other.run.id: other_paused},
            )

    def test_review_history_keeps_publication_retry_and_recovery_in_delivery(self) -> None:
        from review_agent.console import application as console_application

        run = self.start(pr_number=94, request_suffix="progress-publication")
        publication = self.prepare_publication(
            run, self.record_finding(run, findings=()), key_character="f"
        )
        with self.runtime.transaction() as connection:
            claim = publications.claim_publication(connection, publication.id)
            publications.fail_publication(
                connection, publication_id=publication.id,
                posting_started_at=claim.publication.posting_started_at,
                failure_code="github_rate_limited", retryable=True,
                retry_delay=timedelta(hours=1),
            )
        delayed = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(run.run.id)
        )
        self.assertEqual(delayed.item.state, "publishing")
        self.assertGreater(delayed.item.next_attempt_at, datetime.now(timezone.utc))
        self.assertEqual(delayed.item.publication_failure_code, "github_rate_limited")
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.publications SET delivery_available_at = generated_at WHERE id = %s",
                (publication.id,),
            )
            publications.claim_publication(connection, publication.id)
            connection.execute(
                """UPDATE review_agent.publications
                   SET delivery_last_heartbeat_at = statement_timestamp() - interval '2 minutes',
                       delivery_lease_expires_at = statement_timestamp() - interval '1 minute'
                   WHERE id = %s""", (publication.id,),
            )
        expired = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(run.run.id)
        )
        self.assertEqual(expired.item.state, "stalled")
        self.assertIsNone(expired.markdown)

    @staticmethod
    def finding(**overrides: object) -> FindingInput:
        item = FindingInput(
            rule_id="correctness.boolean-default",
            category="correctness",
            path="src/flags.py",
            line=2,
            symbol="safe",
            anchor="safe default",
            title="Safe mode defaults to disabled",
            severity="High",
            publication_score=9,
            confidence=0.95,
            evidence="The changed default is false.",
            disproof_checks="Checked all callers.",
            impact="Requests can run without the expected guard.",
            smallest_fix="Restore the true default.",
            introduced_by_diff=True,
        )
        return replace(item, **overrides)

    def start(
        self,
        *,
        pr_number: int,
        request_suffix: str,
        head_sha: str | None = None,
        paths: tuple[str, ...] = ("src/flags.py",),
        policy_revision: str = "profile@1",
        resolved_config: dict[str, object] | None = None,
        purpose: ReviewPurpose = ReviewPurpose.CODE,
    ) -> postgres_review_runs.StartedRun:
        selected_head = head_sha or self.head_sha
        result = support.start_review(
            self.runtime,
            review_runs.RunRequest(
                provider="github",
                provider_repository_id=self.provider_repository_id,
                repository=self.repository,
                pr_number=pr_number,
                base_sha="b" * 40,
                head_sha=selected_head,
                policy_revision=policy_revision,
                resolved_config_schema_version=(
                    2 if resolved_config is not None else 1
                ),
                resolved_config=(
                    resolved_config
                    if resolved_config is not None
                    else {"profile": "default-standard"}
                ),
                request_key=f"github:issue-comment:{request_suffix}",
                purpose=purpose,
            ),
        )
        assert isinstance(result, postgres_review_runs.StartedRun)
        support.register_changed_files(
            self.runtime,
            run_id=result.run.id,
            files=tuple(
                review_runs.RunChangedFile(
                    path=path, change_status="modified"
                )
                for path in paths
            ),
            changed_files_reported=len(paths),
            registration_complete=True,
        )
        return result

    def record_finding(
        self,
        run: postgres_review_runs.StartedRun,
        *,
        findings: tuple[FindingInput, ...] | None = None,
        context_hash: str = "c" * 40,
        head_sha: str | None = None,
    ) -> review_findings.FindingBatch:
        selected = findings if findings is not None else (self.finding(),)
        return review_findings.record_run_findings(
            self.runtime,
            run_id=run.run.id,
            head_sha=head_sha or self.head_sha,
            findings=selected,
            changed_files=tuple(
                review_findings.ChangedFileContext(
                    path=path,
                    context_hash=context_hash,
                    context_hash_source="blob",
                )
                for path in dict.fromkeys(item.path for item in selected)
            ),
        )

    def prepare_publication(
        self,
        run: postgres_review_runs.StartedRun,
        batch: review_findings.FindingBatch,
        *,
        key_character: str,
    ) -> publications.Publication:
        for phase in (
            ReviewPhase.FETCHING_PR,
            ReviewPhase.COLLECTING_DIFF,
            ReviewPhase.REVIEWING,
            ReviewPhase.RENDERING,
        ):
            with self.runtime.transaction() as connection:
                postgres_review_runs.advance_phase(connection, run.run.id, phase)
        publication_key = "sha256:" + (key_character * 64)
        plan = resolve_publication_plan(
            publication_key=publication_key,
            rendered_markdown="## Review\n\nExact persisted review.\n",
            rendered_blocks_schema_version=1,
            rendered_blocks=(
                {"kind": "header", "markdown": "## Review"},
                {"kind": "finding", "markdown": "Exact persisted review."},
            ),
            parts=(
                PublicationPartInput(
                    part_type=PublicationPartType.SUMMARY,
                    part_number=1,
                    payload_schema_version=1,
                    payload={
                        "body": (
                            "Exact persisted review.\n\n"
                            "<!-- review-agent:canonical publication="
                            + publication_key
                            + " part=1/1 -->"
                        )
                    },
                ),
            ),
            findings=tuple(
                PublicationFindingInput(
                    finding_id=int(item.finding_id),
                    source_finding_occurrence_id=int(item.occurrence_id),
                    source_review_run_id=int(batch.run_id),
                    local_reference=item.local_reference,
                    outcome=PublicationFindingOutcome.CURRENT,
                )
                for item in batch.items
            ),
        )
        with self.runtime.transaction() as connection:
            return publications.prepare_publication(
                connection, run_id=run.run.id, plan=plan
            )

    def publish_run(
        self,
        run: postgres_review_runs.StartedRun,
        batch: review_findings.FindingBatch,
        *,
        key_character: str,
    ) -> publications.Publication:
        prepared = self.prepare_publication(run, batch, key_character=key_character)
        with self.runtime.transaction() as connection:
            claim = publications.claim_publication(connection, prepared.id)
        assert claim.publication.posting_started_at is not None
        with self.runtime.transaction() as connection:
            publications.acknowledge_part(
                connection,
                publication_id=prepared.id,
                part_type=PublicationPartType.SUMMARY,
                part_number=1,
                external_id=900 + int(run.run.id),
                posting_started_at=claim.publication.posting_started_at,
            )
            posted = publications.complete_publication(
                connection,
                publication_id=prepared.id,
                posting_started_at=claim.publication.posting_started_at,
            )
            postgres_review_runs.advance_phase(connection, run.run.id, ReviewPhase.PUBLISHING)
            postgres_review_runs.complete_run(
                connection, run.run.id, findings_count=len(batch.items)
            )
        return posted

    def test_admin_purpose_filters_keep_counts_and_selected_evidence_separate(
        self,
    ) -> None:
        from review_agent.console import application as console_application
        from review_agent.domain.documentation_scope import (
            ChangedPath,
            DocumentationScope,
        )
        from review_agent.domain.documentation_review import DocumentationOutcome
        from review_agent.postgres import documentation_reviews

        code = self.start(pr_number=17, request_suffix="purpose-code")
        batch = self.record_finding(code, findings=())
        self.publish_run(code, batch, key_character="c")
        docs = self.start(
            pr_number=17,
            request_suffix="purpose-docs",
            purpose=ReviewPurpose.DOCUMENTATION,
        )
        with self.runtime.transaction() as connection:
            documentation_reviews.initialize(
                connection, run_id=docs.run.id, comparison_sha=None
            )
            documentation_reviews.freeze_scope(
                connection,
                run_id=docs.run.id,
                scope=DocumentationScope(
                    base_sha="b" * 40,
                    comparison_sha=None,
                    head_sha=self.head_sha,
                    status="not_configured",
                    active_policy=False,
                    policy_hash=None,
                    proposal_status="unchanged",
                    proposal_detail=None,
                    changed_files=(ChangedPath("modified", "src/flags.py"),),
                    areas=(),
                    documents=(),
                    exclusions=(),
                    unmapped_paths=(),
                    incomplete_reasons=("comparison_unavailable",),
                ),
            )
            documentation_reviews.finalize(
                connection,
                run_id=docs.run.id,
                outcome=DocumentationOutcome.NOT_CONFIGURED,
                semantic_inference_used=False,
            )

        all_requests = console_application.history(self.runtime, access=self.admin_access)
        self.assertEqual(all_requests.total, 2)
        for purpose, expected in (
            (ReviewPurpose.CODE, code),
            (ReviewPurpose.DOCUMENTATION, docs),
        ):
            with self.subTest(purpose=purpose):
                history = console_application.history(
                    self.runtime, access=self.admin_access, purpose=purpose
                )
                self.assertEqual([item.id for item in history.items], [expected.run.id])
                groups = console_application.pull_requests(
                    self.runtime, access=self.admin_access, purpose=purpose
                )
                self.assertEqual(
                    (
                        groups.total,
                        groups.items[0].total_requests,
                        groups.items[0].latest.id,
                    ),
                    (1, 1, expected.run.id),
                )
                overview = console_application.overview(
                    self.runtime, access=self.admin_access, purpose=purpose
                )
                self.assertEqual(overview.window.requests, 1)
                self.assertEqual(
                    overview.active_requests,
                    int(purpose is ReviewPurpose.DOCUMENTATION),
                )
                usage = console_application.usage(
                    self.runtime, access=self.admin_access, purpose=purpose
                )
                self.assertEqual(usage.totals.requests, 1)
                self.assertEqual(
                    usage.totals.published_requests, int(purpose is ReviewPurpose.CODE)
                )
                quality = console_application.quality_report(
                    self.runtime,
                    access=self.admin_access,
                    repository=None,
                    days=30,
                    purpose=purpose,
                )
                self.assertEqual(
                    quality.completed_reviews, int(purpose is ReviewPurpose.CODE)
                )

        detail = console_application.review_detail(
            self.runtime,
            access=self.admin_access,
            run_id=docs.run.id,
            purpose=ReviewPurpose.DOCUMENTATION,
        )
        assert detail is not None and detail.documentation is not None
        self.assertEqual([item.id for item in detail.requests], [docs.run.id])
        self.assertEqual(
            detail.documentation.outcome, DocumentationOutcome.NOT_CONFIGURED
        )
        self.assertFalse(detail.documentation.semantic_inference_used)
        self.assertFalse(detail.documentation.coverage_complete)
        self.assertIsNone(detail.documentation.comparison_sha)
        self.assertEqual(detail.documentation.base_sha, "b" * 40)
        self.assertEqual(detail.documentation.head_sha, self.head_sha)

    def test_admin_counts_requests_separately_and_keeps_recovered_failures(
        self,
    ) -> None:
        from review_agent.console import application as console_application

        failed = self.start(pr_number=17, request_suffix="admin-failed")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, failed.run.id, failure_code="review_failed"
            )
        for suffix, key in (("first", "d"), ("again", "e")):
            run = self.start(
                pr_number=17, request_suffix=f"admin-{suffix}", policy_revision=suffix
            )
            batch = self.record_finding(run, findings=())
            self.publish_run(run, batch, key_character=key)
        active = self.start(pr_number=18, request_suffix="admin-active")
        # Current work must remain visible even when it started before the period.
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_runs SET started_at = started_at - interval '40 days' WHERE id = %s",
                (active.run.id,),
            )
        page = console_application.repositories(
            self.runtime, access=self.admin_access, days=7
        )
        self.assertEqual(len(page.items), 1)
        repo = page.items[0]
        self.assertEqual(
            (repo.prs_reviewed, repo.published_requests, repo.failed_requests),
            (1, 2, 1),
        )
        self.assertEqual((repo.active_requests, repo.latest_failed_prs), (1, 0))
        history = console_application.history(
            self.runtime,
            access=self.admin_access,
            days=7,
            repository=self.repository,
            status="failed",
        )
        self.assertEqual([item.id for item in history.items], [failed.run.id])
        self.assertTrue(history.items[0].recovered)
        self.assertFalse(history.items[0].is_latest)
        first = console_application.history(
            self.runtime, access=self.admin_access, days=7, limit=1
        )
        second = console_application.history(
            self.runtime,
            access=self.admin_access,
            days=7,
            limit=1,
            before_id=first.next_cursor,
        )
        self.assertNotEqual(first.items[0].id, second.items[0].id)
        self.assertEqual(first.items[0].coverage.state.value, "incomplete")
        active_page = console_application.history(
            self.runtime, access=self.admin_access, days=7, status="active"
        )
        self.assertEqual([item.id for item in active_page.items], [active.run.id])

    def test_admin_totals_cover_matching_rows_beyond_the_page(self) -> None:
        from review_agent.console import application as console_application

        self.start(pr_number=81, request_suffix="totals-one")
        self.start(pr_number=82, request_suffix="totals-two")
        with self.runtime.transaction() as connection:
            registry.ensure_repository(
                connection,
                registry.RepositoryDefinition(
                    provider="github",
                    provider_repository_id=931,
                    full_name="another/repository",
                ),
            )
        page = console_application.repositories(
            self.runtime, access=self.admin_access, limit=1
        )
        self.assertEqual(page.total, 2)
        self.assertEqual(page.totals.active_requests, 2)
        self.assertEqual(page.items[0].active_requests, 0)
        beyond = console_application.repositories(
            self.runtime, access=self.admin_access, limit=1, offset=5
        )
        self.assertEqual((beyond.items, beyond.total), ((), 2))
        filtered = console_application.repositories(
            self.runtime, access=self.admin_access, search="example-org"
        )
        self.assertEqual(filtered.total, 1)
        # Keep fixtures away from the exclusive window end across host/DB clocks.
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_runs SET started_at = %s",
                (datetime.now(timezone.utc) - timedelta(seconds=2),),
            )
        first = console_application.history(
            self.runtime, access=self.admin_access, limit=1
        )
        second = console_application.history(
            self.runtime, access=self.admin_access, limit=1, before_id=first.next_cursor
        )
        self.assertEqual((first.total, second.total), (2, 2))
        self.assertNotEqual(first.items[0].id, second.items[0].id)

    def test_admin_groups_requests_before_pagination_and_preserves_commit_context(
        self,
    ) -> None:
        from review_agent.console import application as console_application

        first = None
        last = None
        for index in range(20):
            run = self.start(
                pr_number=91,
                request_suffix=f"group-{index}",
                head_sha=("a" if index < 19 else "b") * 40,
            )
            if first is None:
                first = run
            last = run
            with self.runtime.transaction() as connection:
                postgres_review_runs.fail_run(
                    connection, run.run.id, failure_code="review_failed"
                )
        other = self.start(pr_number=92, request_suffix="group-other")
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_runs SET started_at = %s",
                (datetime.now(timezone.utc) - timedelta(seconds=2),),
            )
        first_page = console_application.pull_requests(
            self.runtime, access=self.admin_access, limit=1
        )
        second_page = console_application.pull_requests(
            self.runtime,
            access=self.admin_access,
            limit=1,
            before_id=first_page.next_cursor,
        )
        self.assertEqual((first_page.total, second_page.total), (2, 2))
        self.assertEqual(first_page.items[0].latest.id, other.run.id)
        group = second_page.items[0]
        self.assertEqual((group.matching_requests, group.total_requests), (20, 20))
        assert first is not None and last is not None
        self.assertEqual(group.latest.id, last.run.id)
        self.assertEqual(group.latest.previous_head_sha, "a" * 40)
        self.assertEqual(group.latest.head_sha, "b" * 40)
        filtered = console_application.pull_requests(
            self.runtime, access=self.admin_access, status="failed"
        )
        self.assertEqual((filtered.total, filtered.items[0].matching_requests), (1, 20))
        older = console_application.history(
            self.runtime,
            access=self.admin_access,
            repository=self.repository,
            pr_number=91,
            before_id=int(last.run.id),
            limit=1,
        )
        self.assertEqual(older.items[0].previous_head_sha, older.items[0].head_sha)
        empty = console_application.pull_requests(
            self.runtime, access=self.admin_access, before_id=1
        )
        self.assertEqual((empty.items, empty.total), ((), 2))

    def test_admin_usage_and_publication_time_are_independent_of_request_time(
        self,
    ) -> None:
        from review_agent.console import application as console_application
        from review_agent.postgres import jobs, operations as postgres_operations
        from review_agent.postgres.telemetry import TokenUsage, record_usage

        run = self.start(pr_number=84, request_suffix="usage-window")
        with self.runtime.transaction() as connection:
            jobs.enqueue_run(
                connection,
                review_run_id=run.run.id,
                priority=0,
                max_attempts=3,
                active_job_limit=10,
            )
            job = jobs.claim_next_job(
                connection,
                lease_owner="usage-worker",
                lease_duration=timedelta(minutes=2),
                priority_aging_interval=timedelta(minutes=15),
            )
        assert job is not None
        for _ in range(2):
            record_usage(
                self.runtime,
                job_id=job.id,
                generation=job.lease_generation,
                usage=TokenUsage(12, 3, 15),
            )
        publication = self.publish_run(
            run, self.record_finding(run, findings=()), key_character="f"
        )
        with self.runtime.transaction() as connection:
            row = connection.execute(
                "SELECT posted_at FROM review_agent.publications WHERE id = %s",
                (publication.id,),
            ).fetchone()
        assert row is not None and row[0] is not None
        posted_at = row[0]
        # Bound the report after the recorded event, independent of host/DB clock skew.
        now = posted_at + timedelta(seconds=1)
        with self.runtime.transaction() as connection:
            report = postgres_operations.overview(
                connection, start=posted_at, end=now, now=now
            )
            excluded = postgres_operations.overview(
                connection, start=run.run.started_at, end=posted_at, now=now
            )
        self.assertEqual(
            (
                report.lifetime.requests,
                report.lifetime.published_reviews,
                report.lifetime.reviewed_prs,
            ),
            (1, 1, 1),
        )
        self.assertEqual(
            (report.window.requests, report.window.published_reviews), (0, 1)
        )
        self.assertEqual(excluded.window.published_reviews, 0)
        self.assertEqual(
            (
                report.lifetime.total_tokens,
                report.reported_attempts,
                report.started_attempts,
            ),
            (15, 1, 1),
        )
        self.assertIsNotNone(report.window.median_publication_seconds)
        history = console_application.history(
            self.runtime,
            access=self.admin_access,
            start=now - timedelta(days=30),
            end=now,
        )
        self.assertEqual(
            (
                history.items[0].usage.reported_attempts,
                history.items[0].usage.total_tokens,
            ),
            (1, 15),
        )
        after_request = console_application.history(
            self.runtime, access=self.admin_access, start=posted_at, end=now
        )
        self.assertEqual((after_request.items, after_request.total), ((), 0))
        unknown = self.start(pr_number=85, request_suffix="usage-unknown")
        self.assertIsNone(
            console_application.history(
                self.runtime,
                access=self.admin_access,
                start=now - timedelta(days=30),
                end=unknown.run.started_at + timedelta(seconds=1),
            )
            .items[0]
            .usage.total_tokens
        )
        self.assertNotEqual(unknown.run.id, run.run.id)

    def test_admin_usage_does_not_prepare_totals_or_page_queries(self) -> None:
        from review_agent.postgres.team_access import resolve_scope
        from review_agent.postgres.usage import usage

        start = self.start(pr_number=184, request_suffix="usage-plan").run.started_at
        end = start + timedelta(days=1)
        prepared = "SELECT name FROM pg_prepared_statements ORDER BY name"
        with psycopg.connect(DSN, prepare_threshold=0) as connection:
            scope = resolve_scope(connection, self.admin_access)
            before = connection.execute(prepared, prepare=False).fetchall()
            usage(
                connection, scope=scope, start=start, end=end, now=end,
                dimension="repository", sort="requests", repository=None,
                search="", offset=0, limit=25,
            )
            after = connection.execute(prepared, prepare=False).fetchall()
            self.assertEqual(after, before)

    def test_admin_usage_attributes_requests_and_all_reported_attempts_without_fanout(
        self,
    ) -> None:
        from review_agent.console import application as console_application
        from review_agent.postgres import jobs
        from review_agent.postgres.team_access import AccessRequest
        from review_agent.review import contract as review_contract
        from tests.test_postgres_jobs import TEST_REVIEW_CONTRACT

        first_repository = self.repository
        original = console_application.create_team(
            self.runtime,
            access=self.admin_access,
            name="Original",
            description="",
            reason="Usage report fixture",
        )
        alice = self.start(
            pr_number=180,
            request_suffix="usage-alice",
            resolved_config=review_contract.resolved_config(
                TEST_REVIEW_CONTRACT,
                model_route=review_contract.ModelRoute(original.id, 1, 1, 1),
            ),
        )
        failed = self.start(pr_number=181, request_suffix="usage-alice-failed")
        self.repository = "other-org/usage-repository"
        self.provider_repository_id = 931
        bob = self.start(pr_number=180, request_suffix="usage-bob")
        unknown = self.start(pr_number=181, request_suffix="usage-unknown-user")
        team = console_application.create_team(
            self.runtime,
            access=self.admin_access,
            name="Platform",
            description="",
            reason="Usage report fixture",
        )
        with self.runtime.transaction() as connection:
            connection.execute(
                "INSERT INTO review_agent.team_repositories (repository_id, team_id, assigned_by) "
                "SELECT id, %s, %s FROM review_agent.repositories WHERE full_name = %s",
                (team.id, self.admin_access.user_id, first_repository),
            )
            # For Alice only generation 2 has both a start and a token report.
            # Bob has historical usage without a corresponding start record.
            for run, requester, attempts, starts, token_pairs in (
                (alice, "Alice", 3, (2, 3), ((12, 3), (20, 5))),
                (failed, "ALICE", 0, (), ()),
                (bob, "bob", 1, (), ((160, 40),)),
                (unknown, None, 2, (2,), ()),
            ):
                connection.execute(
                    "UPDATE review_agent.review_runs SET trigger_user = %s, started_at = %s WHERE id = %s",
                    (requester, datetime(2026, 9, 2, tzinfo=timezone.utc), run.run.id),
                )
                enqueued = jobs.enqueue_run(
                    connection,
                    review_run_id=run.run.id,
                    priority=0,
                    max_attempts=3,
                    active_job_limit=10,
                )
                assert isinstance(enqueued, jobs.EnqueuedJob)
                job = enqueued.job
                connection.execute(
                    "UPDATE review_agent.review_jobs SET lease_generation = %s WHERE id = %s",
                    (attempts, job.id),
                )
                for generation in starts:
                    self.record_model_start(connection, job.id, generation, finished=run is not unknown)
                for generation, (prompt, completion) in enumerate(token_pairs, start=1):
                    connection.execute(
                        "INSERT INTO review_agent.review_attempt_usage "
                        "(job_id, lease_generation, prompt_tokens, completion_tokens, total_tokens) VALUES (%s, %s, %s, %s, %s)",
                        (job.id, generation, prompt, completion, prompt + completion),
                    )
            postgres_review_runs.fail_run(
                connection, failed.run.id, failure_code="review_failed"
            )
        self.publish_run(
            alice, self.record_finding(alice, findings=()), key_character="7"
        )
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        end = datetime(2026, 9, 3, tzinfo=timezone.utc)
        # Usage arrives after this request period. It still belongs to these requests.
        for dimension, groups in (
            ("team", 2),
            ("admission_team", 2),
            ("repository", 2),
            ("requester", 3),
        ):
            report = console_application.usage(
                self.runtime,
                access=self.admin_access,
                start=start,
                end=end,
                dimension=dimension,
            )
            totals = report.totals
            self.assertEqual(
                (
                    totals.groups,
                    totals.requests,
                    totals.published_requests,
                    totals.failed_requests,
                ),
                (groups, 4, 1, 1),
            )
            self.assertEqual(
                (
                    totals.repository_count,
                    totals.requester_count,
                    totals.unknown_requester_requests,
                ),
                (2, 2, 1),
            )
            self.assertEqual(
                (
                    totals.started_attempts,
                    totals.reported_attempts,
                    totals.model_starts,
                    totals.reported_model_starts,
                    totals.prompt_tokens,
                    totals.completion_tokens,
                    totals.total_tokens,
                ),
                (6, 3, 3, 1, 192, 48, 240),
            )
            self.assertEqual(sum(item.requests for item in report.items), 4)
            self.assertEqual(sum(item.total_tokens or 0 for item in report.items), 240)
        ranked = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start,
            end=end,
            dimension="requester",
            sort="total_tokens",
            limit=1,
        )
        self.assertEqual(
            (
                ranked.items[0].requester,
                ranked.items[0].requests,
                ranked.totals.requests,
                ranked.has_more,
            ),
            ("bob", 1, 4, True),
        )
        last = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start,
            end=end,
            dimension="requester",
            sort="total_tokens",
            limit=1,
            offset=2,
        )
        self.assertIsNone(last.items[0].requester)
        self.assertEqual((last.items[0].started_attempts, last.items[0].reported_attempts), (2, 0))
        self.assertIsNone(last.items[0].total_tokens)
        self.assertEqual(
            (last.items[0].model_starts, last.items[0].reported_model_starts), (1, 0)
        )
        self.assertFalse(last.has_more)
        scoped = console_application.usage(
            self.runtime,
            access=AccessRequest(self.admin_access.user_id, team.id),
            start=start,
            end=end,
            dimension="requester",
        )
        self.assertEqual(
            [(item.requester, item.requests) for item in scoped.items], [("alice", 2)]
        )
        self.assertEqual(
            (scoped.items[0].model_starts, scoped.items[0].reported_model_starts), (2, 1)
        )
        filtered = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start,
            end=end,
            repository=self.repository.upper(),
            dimension="requester",
            search="BOB",
        )
        self.assertEqual(
            (
                filtered.totals.groups,
                filtered.totals.requests,
                filtered.items[0].total_tokens,
                filtered.items[0].model_starts,
                filtered.items[0].reported_model_starts,
            ),
            (1, 1, 200, 0, 0),
        )
        # One person's follow-up: every grouping narrows to what they asked for,
        # whatever case the login was recorded in.
        by_requester = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start,
            end=end,
            dimension="repository",
            requester="ALICE",
        )
        self.assertEqual(
            (
                by_requester.totals.groups,
                by_requester.totals.requests,
                by_requester.totals.requester_count,
            ),
            (1, 2, 1),
        )
        unknown_requester = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start,
            end=end,
            dimension="repository",
            requester="nobody",
        )
        self.assertEqual(
            (unknown_requester.totals.requests, unknown_requester.items), (0, ())
        )
        beyond = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start,
            end=end,
            dimension="requester",
            offset=10,
        )
        self.assertEqual(
            (beyond.items, beyond.totals.requests, beyond.has_more), ((), 4, False)
        )
        # Current ownership still limits the cohort. One request had a different
        # team at admission, while the other predates admission metadata.
        historical = console_application.usage(
            self.runtime,
            access=AccessRequest(self.admin_access.user_id, team.id),
            start=start,
            end=end,
            dimension="admission_team",
            sort="total_tokens",
        )
        self.assertEqual(
            [
                (row.team_id, row.label, row.requests, row.total_tokens)
                for row in historical.items
            ],
            [
                (original.id, "Original", 1, 40),
                (None, "Unknown team at admission", 1, None),
            ],
        )
        for row in historical.items:
            self.assertIsNone(row.repository)
            self.assertIsNone(row.requester)
        # The team grouping follows current ownership.
        with self.runtime.transaction() as connection:
            connection.execute(
                "INSERT INTO review_agent.team_repositories (repository_id, team_id, assigned_by) "
                "SELECT id, %s, %s FROM review_agent.repositories WHERE full_name = %s",
                (team.id, self.admin_access.user_id, self.repository),
            )
        transferred = console_application.usage(
            self.runtime,
            access=AccessRequest(self.admin_access.user_id, team.id),
            start=start,
            end=end,
            dimension="team",
        )
        self.assertEqual(
            (transferred.totals.groups, transferred.totals.requests), (1, 4)
        )

    def test_admin_usage_bounds_request_time_and_rechecks_application_authorization(
        self,
    ) -> None:
        from review_agent.console import application as console_application
        from review_agent.postgres.team_access import AccessDenied

        run = self.start(pr_number=183, request_suffix="usage-date-boundary")
        start = run.run.started_at
        included = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start,
            end=start + timedelta(days=1),
            search="%",
        )
        self.assertEqual(
            included.totals.requests, 0
        )  # Search is literal, not a SQL pattern.
        included = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start,
            end=start + timedelta(days=1),
        )
        self.assertEqual(included.totals.requests, 1)
        excluded = console_application.usage(
            self.runtime,
            access=self.admin_access,
            start=start - timedelta(days=1),
            end=start,
        )
        self.assertEqual(excluded.totals.requests, 0)
        self.assertIsNone(excluded.totals.total_tokens)
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.admin_users SET is_platform_owner = false, is_superuser = false, is_global_viewer = true WHERE id = %s",
                (self.admin_access.user_id,),
            )
        with self.assertRaises(AccessDenied):
            console_application.usage(self.runtime, access=self.admin_access)

    def test_admin_reader_returns_exact_published_snapshot_and_excludes_drafts(
        self,
    ) -> None:
        from review_agent.console import application as console_application

        first = self.start(pr_number=94, request_suffix="reader-published")
        published = self.publish_run(
            first, self.record_finding(first, findings=()), key_character="1"
        )
        second = self.start(
            pr_number=94, request_suffix="reader-draft", head_sha="c" * 40
        )
        draft = self.prepare_publication(
            second,
            self.record_finding(second, findings=(), head_sha="c" * 40),
            key_character="2",
        )
        other = self.start(pr_number=95, request_suffix="reader-other")
        with self.runtime.transaction() as connection:
            # Direct URLs must survive the overview's maximum reporting period.
            connection.execute(
                "UPDATE review_agent.review_runs SET started_at = started_at - interval '120 days' WHERE id = %s",
                (first.run.id,),
            )
            claim = publications.claim_publication(connection, draft.id)
            assert claim.publication.posting_started_at is not None
            publications.acknowledge_part(
                connection,
                publication_id=draft.id,
                part_type=PublicationPartType.SUMMARY,
                part_number=1,
                external_id=12345,
                posting_started_at=claim.publication.posting_started_at,
            )
        detail = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(first.run.id)
        )
        assert detail is not None
        self.assertEqual(detail.item.id, first.run.id)
        self.assertEqual(detail.markdown, "## Review\n\nExact persisted review.\n")
        self.assertFalse(detail.content_truncated)
        self.assertEqual(
            detail.publication_links[0].url,
            f"https://github.com/{self.repository}/pull/94#issuecomment-{900 + int(first.run.id)}",
        )
        self.assertEqual(
            [item.id for item in detail.requests], [second.run.id, first.run.id]
        )
        self.assertFalse(detail.item.is_latest)
        self.assertNotIn(other.run.id, [item.id for item in detail.requests])
        pending = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(second.run.id)
        )
        assert pending is not None
        self.assertIsNone(pending.markdown)
        self.assertEqual(pending.publication_links, ())
        self.assertIsNone(
            console_application.review_detail(
                self.runtime, access=self.admin_access, run_id=999999
            )
        )
        with self.runtime.transaction() as connection:
            publications.complete_publication(
                connection,
                publication_id=draft.id,
                posting_started_at=claim.publication.posting_started_at,
            )
        historical = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(first.run.id)
        )
        assert historical is not None
        self.assertTrue(historical.item.publication_superseded)
        self.assertEqual(historical.markdown, detail.markdown)
        self.assertEqual(historical.publication_links, detail.publication_links)
        # The reader bounds content without mutating the frozen publication.
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.publications SET rendered_markdown = repeat('x', 200001) WHERE id = %s",
                (published.id,),
            )
        bounded = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(first.run.id)
        )
        assert bounded is not None and bounded.markdown is not None
        self.assertEqual(len(bounded.markdown), 200000)
        self.assertTrue(bounded.content_truncated)

    def test_admin_reader_pages_pr_history_without_losing_selected_review(self) -> None:
        from review_agent.console import application as console_application

        runs: list[postgres_review_runs.StartedRun] = []
        for index in range(22):
            run = self.start(pr_number=96, request_suffix=f"reader-page-{index}")
            runs.append(run)
            with self.runtime.transaction() as connection:
                postgres_review_runs.fail_run(
                    connection, run.run.id, failure_code="review_failed"
                )
        self.start(pr_number=97, request_suffix="reader-page-other")
        selected = int(runs[0].run.id)
        first = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=selected
        )
        assert first is not None
        self.assertEqual(len(first.requests), 20)
        self.assertEqual(first.item.id, selected)
        second = console_application.review_detail(
            self.runtime,
            access=self.admin_access,
            run_id=selected,
            before_id=first.next_cursor,
        )
        assert second is not None
        self.assertEqual(
            [item.id for item in second.requests], [runs[1].run.id, runs[0].run.id]
        )
        self.assertEqual(second.item.id, selected)
        self.assertIsNone(second.next_cursor)
        self.assertTrue(
            all(item.pr_number == 96 for item in (*first.requests, *second.requests))
        )

    def test_worker_presence_expires_and_events_remain_bounded(self) -> None:
        import threading
        from review_agent.postgres import jobs, operations as postgres_operations
        from review_agent.postgres.telemetry import WorkerTelemetry

        run = self.start(pr_number=86, request_suffix="worker-presence")
        with self.runtime.transaction() as connection:
            jobs.enqueue_run(
                connection,
                review_run_id=run.run.id,
                priority=0,
                max_attempts=3,
                active_job_limit=10,
            )
            job = jobs.claim_next_job(
                connection,
                lease_owner="presence-worker",
                lease_duration=timedelta(minutes=2),
                priority_aging_interval=timedelta(minutes=15),
            )
        assert job is not None
        stop = threading.Event()
        with WorkerTelemetry(
            self.runtime,
            kind="review",
            lease_owner="presence-worker",
            capacity=4,
            stop_event=stop,
        ) as telemetry:
            telemetry.event("review_started", run_id=run.run.id, job_id=job.id)
            with self.runtime.transaction() as connection:
                current = postgres_operations.operations(
                    connection, now=datetime.now(timezone.utc)
                )
                self.assertEqual(
                    (
                        current.workers[0].state,
                        current.workers[0].capacity,
                        current.workers[0].active_leases,
                    ),
                    ("running", 4, 1),
                )
                self.assertEqual(
                    next(queue for queue in current.queues if queue.kind == "review").live_workers,
                    1,
                )
                connection.execute(
                    "UPDATE review_agent.worker_instances SET last_seen_at = statement_timestamp() - interval '91 seconds' WHERE id = %s",
                    (telemetry.id,),
                )
                stale = postgres_operations.operations(
                    connection, now=datetime.now(timezone.utc)
                )
                self.assertEqual(stale.workers[0].state, "unresponsive")
                self.assertEqual(
                    next(queue for queue in stale.queues if queue.kind == "review").live_workers,
                    0,
                )
                connection.execute(
                    "INSERT INTO review_agent.worker_events (worker_id, event) SELECT %s, 'review_started' FROM generate_series(1, 1001)",
                    (telemetry.id,),
                )
            telemetry.event("review_returned", run_id=run.run.id, job_id=job.id)
            with self.runtime.transaction() as connection:
                count = connection.execute(
                    "SELECT count(*) FROM review_agent.worker_events WHERE worker_id = %s",
                    (telemetry.id,),
                ).fetchone()
                self.assertEqual(count, (1000,))
                page = postgres_operations.events(
                    connection, worker_id=telemetry.id, before_id=None, limit=1
                )
                self.assertEqual(page.items[0].event, "review_returned")
                self.assertIsNotNone(page.next_cursor)
            telemetry.refresh("draining")
        with self.runtime.transaction() as connection:
            final = postgres_operations.operations(
                connection, now=datetime.now(timezone.utc)
            )
        self.assertEqual(final.workers[0].state, "stopped")
        with self.runtime.transaction() as connection:
            count = connection.execute(
                "SELECT count(*) FROM review_agent.worker_events WHERE worker_id = %s",
                (telemetry.id,),
            ).fetchone()
        self.assertEqual(count, (1000,))

    def test_unpublished_occurrences_cannot_replace_or_crowd_out_posted_evidence(self) -> None:
        prior = self.start(pr_number=60, request_suffix="prior")
        batch = self.record_finding(
            prior, findings=(self.finding(), self.finding(anchor="other default")),
        )
        self.publish_run(prior, batch, key_character="a")

        paths = ("src/flags.py", *(f"src/unrelated_{i}.py" for i in range(199)))
        abandoned = self.start(
            pr_number=60, request_suffix="abandoned", head_sha="d" * 40, paths=paths,
        )
        self.record_finding(
            abandoned, head_sha="d" * 40,
            findings=tuple(self.finding(path=p, evidence="Unpublished change.") for p in paths),
        )
        retry = self.start(pr_number=60, request_suffix="retry", head_sha="e" * 40)
        query = review_findings.FindingContextQuery(
            repository=self.repository, paths=("src/other.py",), pr_number=60,
        )
        repeats = review_findings.load_live_context(self.runtime, query)["repeat_review_findings"]
        self.assertEqual(
            {item["local_reference"]: item["previous_run_id"] for item in repeats},
            {item.local_reference: prior.run.id for item in batch.items},
        )

        # A posted review with no open items must not revive older observations.
        empty = self.record_finding(retry, findings=(), head_sha="e" * 40)
        self.publish_run(retry, empty, key_character="b")
        self.start(pr_number=60, request_suffix="after-empty", head_sha="f" * 40)
        self.assertEqual(review_findings.load_live_context(self.runtime, query)["repeat_review_findings"], [])

    def test_review_parts_keep_local_history_and_final_pages_each_prior_finding_once(self) -> None:
        from unittest.mock import patch

        from review_agent import capacity
        from review_agent.github.gateway import GitHubGatewayRejected
        from review_agent.github.source import ReviewPullSource
        from review_agent.tools import findings as tools

        paths = tuple(f"src/rate_{i}.py" for i in range(20))
        prior = self.start(pr_number=60, request_suffix="prior", paths=paths)
        batch = self.record_finding(prior, findings=tuple(self.finding(path=p) for p in paths))
        self.publish_run(prior, batch, key_character="a")
        current = self.start(pr_number=60, request_suffix="next", head_sha="d" * 40, paths=paths)

        def read(*, part=0, **args):
            raw = tools.finding_history.__wrapped__(
                dict(run_id=current.run.id, **args), review_part=part,
            )
            self.assertLessEqual(len(raw), capacity.current().result_max_chars)
            return json.loads(raw)

        with (
            patch.object(tools, "postgres_runtime", return_value=self.runtime),
            patch.object(tools, "gateway_source_session") as session,
            capacity.execution(capacity.CapacityLimits(7_000, 1_000, 7_000)),
        ):
            session.return_value.run_id = current.run.id
            client = session.return_value.client
            pull = ReviewPullSource(self.repository, 60, {})
            client.get_review_pull.return_value = pull
            client.get_review_identity.return_value.repository = pull.repository
            client.get_review_identity.return_value.pr_number = pull.pr_number
            local = read(part=1, paths=[paths[0]])
            self.assertEqual(local["repeat_review_findings"], [])
            self.assertEqual([x["path"] for x in local["recent_findings"]], [paths[0]])
            self.assertIn("error", read(part=1, paths=[], scope="prior"))
            self.assertIn("error", read(part=1, paths=[], scope="paths"))

            self.assertIn("error", read(part=1, paths=[]))
            client.reset_mock()
            page = read(paths=[], scope="prior")
            self.assertEqual(page["recent_findings"], [])
            cursor = page["next_cursor"]
            self.assertTrue(cursor)
            self.assertIn("error", read(paths=[paths[0]], scope="paths", cursor=cursor))
            # A copied cursor with a different position must never skip a record.
            forged = cursor.rpartition(":")[0] + ":1"
            self.assertIn("error", read(paths=[], scope="prior", cursor=forged))
            first_cursor = cursor
            received = list(page["repeat_review_findings"])
            while cursor:
                self.assertLess(len(received), len(paths))
                page = read(paths=[], scope="prior", cursor=cursor)
                self.assertTrue(page["repeat_review_findings"])
                received.extend(page["repeat_review_findings"])
                cursor = page["next_cursor"]
            self.assertCountEqual(
                [item["local_reference"] for item in received],
                [item.local_reference for item in batch.items],
            )

            client.get_review_pull.assert_called_once()
            self.assertTrue(client.get_review_identity.called)
            with capacity.execution(capacity.CapacityLimits(100_000, 10_000, 100_000)):
                combined = read(paths=[paths[0]])
                self.assertEqual(combined["repeat_review_findings"], received)
                self.assertEqual(combined["recent_findings"], local["recent_findings"])
                self.assertEqual(read(paths=[paths[0]], scope="paths"), local)
                self.assertEqual(len(read(paths=[])["recent_findings"]), len(paths))

            session.return_value.run_id += 1
            self.assertIn("error", read(paths=[], scope="prior", cursor=first_cursor))
            session.return_value.run_id = current.run.id
            client.get_review_identity.side_effect = GitHubGatewayRejected("repository_not_authorized")
            self.assertIn("no longer enabled", read(paths=[], scope="prior", cursor=first_cursor)["error"])
            client.get_review_identity.side_effect = None
            review_decisions.decide_finding(
                self.runtime,
                review_decisions.DecisionRequest(
                    repository=self.repository,
                    fingerprint=batch.items[0].fingerprint,
                    decision="false_positive",
                    reason="Reassessed while the reviewer was paging.",
                    actor="operator@example.org",
                    occurrence_id=int(batch.items[0].occurrence_id),
                    expires_days=45,
                ),
                now=datetime.now(timezone.utc),
            )
            self.assertIn("error", read(paths=[], scope="prior", cursor=first_cursor))

    def test_oversized_history_entry_does_not_hide_later_findings_or_path_history(self) -> None:
        from review_agent import capacity
        from review_agent.domain.finding import TEXT_LIMITS
        from review_agent.tools.findings import _history_page

        paths = ("a.py", "b.py", "c.py")
        prior = self.start(pr_number=60, request_suffix="escaped", paths=paths)
        # Valid field lengths can still exceed the minimum window after JSON escaping.
        escaped = {key: '"' * length for key, length in TEXT_LIMITS.items()}
        batch = self.record_finding(prior, findings=(
            self.finding(path=paths[0]),
            self.finding(path=paths[1], symbol="x" * 200, anchor="a" * 240, **escaped),
            self.finding(path=paths[2]),
        ))
        self.publish_run(prior, batch, key_character="a")
        current = self.start(pr_number=60, request_suffix="recheck", head_sha="d" * 40, paths=paths)
        history = review_findings.load_live_context(
            self.runtime, review_findings.FindingContextQuery(self.repository, paths, 60),
        )
        with capacity.execution(capacity.CapacityLimits(7_000, 1_000, 7_000)):
            cursor = None
            pages = []
            while True:
                raw = _history_page(history, run_id=current.run.id, cursor=cursor)
                self.assertLessEqual(len(raw), 7_000)
                pages.append(json.loads(raw))
                cursor = pages[-1].get("next_cursor")
                if not cursor:
                    break
                self.assertLess(len(pages), 6)

        for section in ("repeat_review_findings", "recent_findings"):
            self.assertEqual(
                [item for page in pages for item in page[section]],
                [item for item in history[section] if item["path"] != paths[1]],
            )
        markers = [page["oversized_entry"] for page in pages if "oversized_entry" in page]
        self.assertEqual([m["section"] for m in markers], ["repeat_review_findings", "recent_findings"])
        self.assertEqual(markers[0]["local_reference"], batch.items[1].local_reference)
        self.assertEqual(markers[0]["fingerprint"], batch.items[1].fingerprint)
        with capacity.execution(capacity.CapacityLimits(100_000, 10_000, 100_000)):
            raw = _history_page(history, run_id=current.run.id, cursor=None)
            self.assertEqual(json.loads(raw), history)

    def test_live_context_filters_before_limit_and_resolves_repeat_suppression(
        self,
    ) -> None:
        prior = self.start(pr_number=60, request_suffix="4401")
        prior_batch = self.record_finding(
            prior,
            findings=(
                self.finding(),
                self.finding(
                    rule_id="reliability.retry-contract",
                    anchor="retry contract",
                    title="Retry contract can lose a request",
                ),
            ),
        )
        review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.repository,
                fingerprint=prior_batch.items[0].fingerprint,
                decision="false_positive",
                reason="The reviewed context proves this is intentional.",
                actor="operator@example.org",
                occurrence_id=int(prior_batch.items[0].occurrence_id),
                expires_days=45,
            ),
            # The context reader uses the wall clock, so the decision must be
            # recorded inside its own expiry window.
            now=datetime.now(timezone.utc),
        )
        self.start(
            pr_number=60,
            request_suffix="4402",
            head_sha="d" * 40,
        )

        unrelated = tuple(
            self.finding(path=f"src/unrelated_{index:03d}.py") for index in range(200)
        )
        self.record_finding(
            self.start(
                pr_number=61,
                request_suffix="4403",
                paths=tuple(item.path for item in unrelated),
            ),
            findings=unrelated,
        )

        context = review_findings.load_live_context(
            self.runtime,
            review_findings.FindingContextQuery(
                repository=self.repository,
                paths=("src/flags.py",),
                pr_number=60,
            ),
        )

        self.assertEqual(
            {item["fingerprint"] for item in context["recent_findings"]},
            {item.fingerprint for item in prior_batch.items},
        )
        self.assertEqual(
            [item["fingerprint"] for item in context["historical_suppressions"]],
            [prior_batch.items[0].fingerprint],
        )
        self.assertEqual(
            [item["fingerprint"] for item in context["repeat_review_findings"]],
            [prior_batch.items[1].fingerprint],
        )

        repository_context = review_findings.load_live_context(
            self.runtime,
            review_findings.FindingContextQuery(
                repository=self.repository,
                paths=(),
            ),
        )
        self.assertEqual(len(repository_context["recent_findings"]), 30)
        self.assertEqual(
            [
                item["path"]
                for item in repository_context["recent_findings"]
                if not str(item["path"]).startswith("src/unrelated_")
            ],
            [],
        )

    def test_visible_finding_limit_is_applied_after_suppression(self) -> None:
        visible_findings = (
            self.finding(path="src/visible_one.py"),
            self.finding(path="src/visible_two.py"),
        )
        visible = self.record_finding(
            self.start(
                pr_number=62,
                request_suffix="4411",
                paths=tuple(item.path for item in visible_findings),
            ),
            findings=visible_findings,
        )
        suppressed_findings = (
            self.finding(path="src/suppressed_one.py"),
            self.finding(path="src/suppressed_two.py"),
        )
        suppressed = self.record_finding(
            self.start(
                pr_number=63,
                request_suffix="4412",
                paths=tuple(item.path for item in suppressed_findings),
            ),
            findings=suppressed_findings,
        )
        for item in suppressed.items:
            review_decisions.decide_finding(
                self.runtime,
                review_decisions.DecisionRequest(
                    repository=self.repository,
                    fingerprint=item.fingerprint,
                    decision="false_positive",
                    reason="The reviewed context proves this is intentional.",
                    actor="operator@example.org",
                    occurrence_id=int(item.occurrence_id),
                    expires_days=45,
                ),
                now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
            )

        listed = inspection.list_findings(
            self.runtime,
            repository=self.repository,
            limit=2,
            include_suppressed=False,
            now=datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(
            {item.fingerprint for item in listed},
            {item.fingerprint for item in visible.items},
        )

    def test_finding_inspection_decision_stats_and_bounded_export(self) -> None:
        run = self.start(pr_number=31, request_suffix="4101")
        batch = self.record_finding(run)
        fingerprint = batch.items[0].fingerprint

        decision = review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.repository,
                fingerprint=fingerprint[:12],
                decision="false_positive",
                reason="The platform guarantees this precondition.",
                actor="operator@example.org",
                occurrence_id=int(batch.items[0].occurrence_id),
                expires_days=45,
            ),
            now=datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(decision.fingerprint, fingerprint)

        listed = inspection.list_findings(
            self.runtime,
            repository=self.repository,
            limit=20,
            include_suppressed=True,
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].suppressed)
        self.assertEqual(listed[0].latest_decision, decision.decision)

        shown = review_decisions.show_finding(
            self.runtime,
            repository=self.repository,
            fingerprint=fingerprint[:12],
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(shown.finding.fingerprint, fingerprint)
        self.assertEqual(tuple(item.id for item in shown.decisions), (decision.id,))

        stats = inspection.finding_stats(
            self.runtime,
            repository=self.repository,
            expiring_within_days=60,
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(stats.findings_total, 1)
        self.assertEqual(stats.active_suppressions, 1)
        self.assertEqual(stats.active_suppressions_nearing_expiry, 1)

        exported = inspection.export_repository(
            self.runtime,
            repository=self.repository,
            row_limit=1,
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        )
        payload = exported.to_json_obj()
        self.assertEqual(payload["repository"], self.repository)
        observations = payload["finding_observations"]
        decisions = payload["decisions"]
        self.assertIsInstance(observations, list)
        self.assertIsInstance(decisions, list)
        assert isinstance(observations, list)
        assert isinstance(decisions, list)
        self.assertEqual(len(observations), 1)
        self.assertEqual(len(decisions), 1)

        with self.runtime.transaction() as connection:
            scope = reporting.repository_scope(connection, repository=self.repository)
            with self.assertRaisesRegex(reporting.ReportingError, "repeatable-read"):
                reporting.export_repository(
                    connection,
                    scope=scope,
                    row_limit=1,
                    now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
                )

        with self.assertRaises(input_checks.InputError):
            inspection.export_repository(
                self.runtime,
                repository=self.repository,
                row_limit=0,
            )

    def test_run_reporting_and_stale_recovery_are_atomic(self) -> None:
        stale = self.start(pr_number=41, request_suffix="4201")
        completed = self.start(pr_number=42, request_suffix="4202")
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_runs "
                "SET started_at = %s, last_heartbeat_at = %s WHERE id = %s",
                (
                    datetime(2026, 8, 20, tzinfo=timezone.utc),
                    datetime(2026, 8, 20, tzinfo=timezone.utc),
                    stale.run.id,
                ),
            )
            for phase in (
                ReviewPhase.FETCHING_PR,
                ReviewPhase.COLLECTING_DIFF,
                ReviewPhase.REVIEWING,
                ReviewPhase.RENDERING,
                ReviewPhase.PUBLISHING,
            ):
                postgres_review_runs.advance_phase(connection, completed.run.id, phase)
            postgres_review_runs.complete_run(connection, completed.run.id, findings_count=2)

        result = inspection.mark_stalled_runs(
            self.runtime,
            repository=self.repository,
            pr_number=41,
            older_than_minutes=30,
            now=datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(result.failed_count, 1)
        self.assertEqual(result.runs[0].failure_code, "stale_timeout")

        listed = inspection.list_runs(
            self.runtime,
            repository=self.repository,
            limit=20,
        )
        self.assertEqual({item.status for item in listed}, {"completed", "failed"})

        stats = inspection.run_stats(
            self.runtime,
            repository=self.repository,
            days=30,
            stale_after_minutes=30,
            now=datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(stats.total, 2)
        self.assertEqual(
            {item.value: item.count for item in stats.by_status},
            {"completed": 1, "failed": 1},
        )
        self.assertEqual(stats.average_findings_per_completed_run, 2.0)
        self.assertEqual(
            {item.value: item.count for item in stats.by_failure_code},
            {"stale_timeout": 1},
        )
        coverage = inspection.coverage(self.runtime, run_id=int(stale.run.id))
        self.assertEqual(coverage.changed_files_registered, 1)
        self.assertTrue(coverage.coverage_hash.startswith("sha256:"))

    def test_large_coverage_hash_matches_one_ordered_json_array(self) -> None:
        paths = tuple(f"src/räknare-{n:04}.ts" for n in range(2_000))
        started = self.start(pr_number=43, request_suffix="4301", paths=paths[::-1])
        coverage = inspection.coverage(self.runtime, run_id=int(started.run.id))

        material = json.dumps(
            [{"path": path, "diff_state": "unseen", "unavailable_reason": None} for path in paths],
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        self.assertEqual(
            coverage.coverage_hash, "sha256:" + hashlib.sha256(material.encode()).hexdigest()
        )

        unavailable = (paths[0], paths[-2])
        truncated = (paths[1], paths[-1])
        support.record_postgres_diff_observation(
            self.runtime, run_id=started.run.id, paths=unavailable,
            state=DiffState.UNAVAILABLE, unavailable_reason="patch_unavailable",
        )
        support.record_postgres_diff_observation(
            self.runtime, run_id=started.run.id, paths=truncated, state=DiffState.TRUNCATED,
        )
        updated = inspection.coverage(self.runtime, run_id=int(started.run.id))
        self.assertEqual(updated.unavailable_paths, unavailable)
        self.assertEqual(updated.truncated_paths, truncated)

    def test_failure_status_delivery_exhaustion_is_visible_to_operator(self) -> None:
        started = self.start(pr_number=43, request_suffix="4301")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, started.run.id, failure_code="review_deliver_error"
            )
        for attempt in range(3):
            with self.runtime.transaction() as connection:
                claim = postgres_review_runs.claim_failure_status(
                    connection,
                    run_id=started.run.id,
                    lease_owner=f"failed-publisher-{attempt}",
                    lease_duration=timedelta(minutes=1),
                )
                postgres_review_runs.retry_failure_status(
                    connection,
                    run_id=started.run.id,
                    lease_owner=f"failed-publisher-{attempt}",
                    lease_generation=claim.target.delivery_lease_generation,
                    failure_code="github_unreachable",
                    retry_delay=timedelta(0),
                )

        listed = inspection.list_runs(
            self.runtime, repository=self.repository, limit=10, failed_only=True
        )

        report = next(item for item in listed if item.id == started.run.id)
        self.assertEqual(report.failure_status_delivery_status, "failed")
        self.assertEqual(report.failure_status_delivery_attempt_count, 3)
        self.assertEqual(report.failure_status_delivery_max_attempts, 3)
        self.assertEqual(
            report.failure_status_delivery_failure_code, "github_unreachable"
        )

        with self.runtime.transaction() as connection:
            recovered = postgres_review_runs.claim_failure_status(
                connection,
                run_id=started.run.id,
                lease_owner="operator-recovery",
                lease_duration=timedelta(minutes=1),
            )
        self.assertEqual(recovered.target.delivery_status, "posting")
        self.assertEqual(recovered.target.delivery_attempt_count, 1)

    def test_decision_target_modes_are_explicit_and_pr_scoped(self) -> None:
        first = self.start(pr_number=46, request_suffix="4251")
        first_batch = self.record_finding(first)
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(connection, first.run.id, failure_code="test_terminal")
        second = self.start(pr_number=47, request_suffix="4252")
        second_batch = self.record_finding(second)
        fingerprint = first_batch.items[0].fingerprint

        latest = review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.repository,
                fingerprint=fingerprint,
                decision="resolved",
                reason="The latest occurrence is fixed.",
                actor="operator@example.org",
                latest=True,
            ),
            now=datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(latest.occurrence_id, second_batch.items[0].occurrence_id)

        local = review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.repository,
                fingerprint=fingerprint,
                decision="reopen",
                reason="The current PR occurrence needs another review.",
                actor="operator@example.org",
                pr_number=46,
                local_reference=first_batch.items[0].local_reference,
            ),
            now=datetime(2026, 8, 24, 12, 1, tzinfo=timezone.utc),
        )
        self.assertEqual(local.occurrence_id, first_batch.items[0].occurrence_id)
        self.assertNotEqual(local.occurrence_id, latest.occurrence_id)

        with self.assertRaises(input_checks.InputError):
            review_decisions.decide_finding(
                self.runtime,
                review_decisions.DecisionRequest(
                    repository=self.repository,
                    fingerprint=fingerprint,
                    decision="resolved",
                    reason="Ambiguous target must fail before persistence.",
                    actor="operator@example.org",
                    occurrence_id=int(first_batch.items[0].occurrence_id),
                    latest=True,
                ),
                now=datetime(2026, 8, 24, 12, 2, tzinfo=timezone.utc),
            )

    def test_export_truncation_is_observable(self) -> None:
        run = self.start(pr_number=47, request_suffix="4261")
        self.record_finding(
            run,
            findings=(
                self.finding(),
                self.finding(
                    rule_id="reliability.timeout-default",
                    anchor="timeout default",
                    title="Timeout remains disabled",
                ),
            ),
        )
        exported = inspection.export_repository(
            self.runtime,
            repository=self.repository,
            row_limit=1,
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        ).to_json_obj()
        self.assertEqual(exported["schema_version"], 18)
        self.assertEqual(exported["complete"], False)
        truncated = exported["truncated_tables"]
        self.assertIsInstance(truncated, list)
        assert isinstance(truncated, list)
        self.assertIn("findings", truncated)
        self.assertIn("finding_observations", truncated)

    def test_quality_report_has_explicit_zero_denominators(self) -> None:
        self.register_repository()
        now = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)

        report = inspection.quality_report(
            self.runtime,
            repository=self.repository,
            days=30,
            now=now,
        )

        self.assertEqual(report.repository, self.repository)
        self.assertEqual(report.window_days, 30)
        self.assertEqual(report.completed_reviews, 0)
        self.assertEqual(report.published_findings, 0)
        self.assertEqual(report.complete_coverage_reviews, 0)
        self.assertEqual(report.false_positive_signals.count, 0)
        self.assertEqual(report.false_positive_signals.denominator, 0)
        self.assertEqual(
            report.false_positive_signals.denominator_name,
            "published_findings",
        )
        self.assertEqual(report.scope_confusion_signals.denominator, 0)
        self.assertEqual(report.missed_issue_signals.denominator, 0)
        self.assertIsNone(report.oldest_triage_backlog_seconds)
        self.assertEqual(report.cohorts, ())
        with self.assertRaises(reporting.RepositoryNotFound):
            inspection.quality_report(
                self.runtime,
                repository="example-org/not-registered",
                days=30,
                now=now,
            )

    def test_runs_cli_applies_pr_filter_to_listing_and_statistics(self) -> None:
        wanted = self.start(pr_number=12, request_suffix="filtered-run")
        self.start(pr_number=2, request_suffix="unrelated-run")
        for extra in ([], ["--stats"], ["--run-id", str(wanted.run.id)]):
            with self.subTest(options=extra):
                completed = subprocess.run(
                    [
                        sys.executable, "-m", "review_agent.cli.records",
                        "runs", "--repo", self.repository, "--pr", "12", *extra,
                    ],
                    cwd=ROOT,
                    env={**os.environ, "PYTHONPATH": str(PACKAGE_ROOT), "REVIEW_AGENT_DATABASE_URL": DSN},
                    check=True,
                    capture_output=True,
                    text=True,
                )
                result = json.loads(completed.stdout)
                if extra == ["--stats"]:
                    self.assertEqual(result["total"], 1)
                    self.assertEqual(result["by_failure_code"], [])
                    self.assertEqual(result["usage"]["reported_attempts"], 0)
                elif extra:
                    self.assertEqual(result["run"]["id"], wanted.run.id)
                    self.assertEqual(result["coverage"]["changed_files_registered"], 1)
                else:
                    self.assertEqual([row["id"] for row in result], [wanted.run.id])

    def test_quality_cli_renders_json_and_markdown_without_accuracy_claims(
        self,
    ) -> None:
        self.register_repository()
        environment = {**os.environ, "PYTHONPATH": str(PACKAGE_ROOT), "REVIEW_AGENT_DATABASE_URL": DSN}
        outputs: dict[str, str] = {}
        for output_format in ("json", "markdown"):
            completed = subprocess.run(
                [
                    sys.executable, "-m", "review_agent.cli.records",
                    "quality",
                    "--days",
                    "30",
                    "--repo",
                    self.repository,
                    f"--{output_format}",
                ],
                cwd=ROOT,
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )
            outputs[output_format] = completed.stdout

        payload = json.loads(outputs["json"])
        self.assertEqual(payload["completed_reviews"], 0)
        self.assertEqual(
            payload["false_positive_signals"]["denominator_name"],
            "published_findings",
        )
        self.assertIn("# Review quality", outputs["markdown"])
        self.assertIn("False-positive decisions", outputs["markdown"])
        for forbidden in ("accuracy", "precision", "recall"):
            self.assertNotIn(forbidden, outputs["markdown"].casefold())

    def test_quality_report_keeps_rule_counts_consistent_during_a_decision(self) -> None:
        from unittest.mock import patch

        run = self.start(pr_number=71, request_suffix="quality-snapshot")
        finding = self.finding()
        item = self.record_finding(run, findings=(finding,)).items[0]
        with psycopg.connect(DSN) as writer, self.runtime.transaction() as reader:
            reader.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            now = writer.execute("SELECT statement_timestamp()").fetchone()[0]
            review_decisions.decide_finding_in_transaction(
                writer,
                review_decisions.DecisionRequest(
                    repository=self.repository, fingerprint=item.fingerprint,
                    occurrence_id=int(item.occurrence_id), decision="false_positive",
                    reason="The caller checks the flag.", actor="operator",
                ),
                now=now,
            )

            def report() -> quality_report.QualityReport:
                return quality_report.build_report(
                    reader, repository=self.repository, window_days=1,
                    window_started_at=now, window_ended_at=now + timedelta(days=1),
                )

            execute = reader.execute

            def commit_after_totals(*args, **kwargs):
                cursor = execute(*args, **kwargs)
                if writer.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS:
                    writer.commit()
                return cursor

            with patch.object(reader, "execute", commit_after_totals):
                during = report()
            after = report()

        self.assertEqual(during.false_positive_signals.count, 0)
        self.assertEqual(during.noisy_rule_ids, ())
        self.assertEqual(after.false_positive_signals.count, 1)
        self.assertEqual(after.noisy_rule_ids, (quality_report.RankedCount(finding.rule_id, 1),))

    def test_quality_report_uses_explicit_signals_and_stable_cohorts(self) -> None:
        with self.runtime.transaction() as connection:
            clock = connection.execute("SELECT statement_timestamp()").fetchone()
        assert clock is not None and isinstance(clock[0], datetime)
        now = clock[0] + timedelta(minutes=1)
        contract = {
            "sha256": "4" * 64,
            "model_provider": "openai-codex",
            "model": "gpt-5.6-sol",
        }
        resolved_config: dict[str, object] = {
            "profile": "default-standard",
            "review_contract": contract,
        }
        first = self.start(
            pr_number=71,
            request_suffix="4501",
            paths=("src/flags.py", "src/missing.py"),
            resolved_config=resolved_config,
        )
        first_batch = self.record_finding(first)
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.finding_occurrences "
                "SET observed_at = %s WHERE review_run_id = %s",
                (now - timedelta(days=2), first.run.id),
            )
        support.record_postgres_diff_observation(
            self.runtime,
            run_id=first.run.id,
            paths=("src/flags.py",),
            state=DiffState.COMPLETE,
        )
        support.record_postgres_diff_observation(
            self.runtime,
            run_id=first.run.id,
            paths=("src/missing.py",),
            state=DiffState.UNAVAILABLE,
            unavailable_reason="patch_unavailable",
        )
        first_publication = self.publish_run(first, first_batch, key_character="5")
        review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.repository,
                fingerprint=first_batch.items[0].fingerprint,
                decision="false_positive",
                reason="The exact context has a platform-owned guard.",
                actor="github:operator",
                occurrence_id=int(first_batch.items[0].occurrence_id),
                expires_days=45,
            ),
            now=now - timedelta(days=1, hours=2),
        )

        second_findings = (
            self.finding(),
            self.finding(
                rule_id="reliability.retry-contract",
                path="src/retry.py",
                anchor="retry contract",
                title="Retry contract can lose a request",
            ),
        )
        second = self.start(
            pr_number=72,
            request_suffix="4502",
            head_sha="e" * 40,
            paths=tuple(item.path for item in second_findings),
            policy_revision="profile@2",
            resolved_config=resolved_config,
        )
        second_batch = self.record_finding(
            second,
            findings=second_findings,
            context_hash="e" * 40,
            head_sha="e" * 40,
        )
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.finding_occurrences "
                "SET observed_at = %s WHERE review_run_id = %s",
                (now - timedelta(hours=2), second.run.id),
            )
        support.record_postgres_diff_observation(
            self.runtime,
            run_id=second.run.id,
            paths=tuple(item.path for item in second_findings),
            state=DiffState.COMPLETE,
        )
        second_publication = self.publish_run(second, second_batch, key_character="6")
        review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.repository,
                fingerprint=second_batch.items[1].fingerprint,
                decision="false_positive",
                reason="The exact retry context is covered by the queue fence.",
                actor="github:operator",
                occurrence_id=int(second_batch.items[1].occurrence_id),
                expires_days=45,
            ),
            now=now - timedelta(hours=1),
        )

        with self.runtime.transaction() as connection:
            scope_feedback_id = int(
                connection.execute(
                    """
                    INSERT INTO review_agent.review_quality_feedback (
                        pull_request_id, publication_id, local_reference,
                        category, reason, actor_user_id, created_at
                    ) VALUES (%s, %s, %s, 'scope_confusion', %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        second.run.pull_request_id,
                        second_publication.id,
                        second_batch.items[0].local_reference,
                        "This finding is outside the pull request scope.",
                        "developer-1",
                        now - timedelta(hours=4),
                    ),
                ).fetchone()[0]
            )
            missed_rows = connection.execute(
                """
                INSERT INTO review_agent.review_quality_feedback (
                    pull_request_id, publication_id, category, reason,
                    actor_user_id, created_at
                ) VALUES
                    (%s, %s, 'missed_issue', %s, %s, %s),
                    (%s, %s, 'missed_issue', %s, %s, %s)
                RETURNING id
                """,
                (
                    first.run.pull_request_id,
                    first_publication.id,
                    "The review missed unavailable source coverage.",
                    "developer-2",
                    now - timedelta(days=45),
                    second.run.pull_request_id,
                    second_publication.id,
                    "The review missed the repository decision.",
                    "developer-3",
                    now - timedelta(hours=3),
                ),
            ).fetchall()
        self.assertGreater(scope_feedback_id, 0)
        actionable_feedback_id = int(missed_rows[1][0])
        review_decisions.triage_review_feedback(
            self.runtime,
            feedback_id=actionable_feedback_id,
            status="actionable",
            stable_key="review.missed-repository-decision",
            target_owner="repository_decision",
            evidence_reference="https://github.com/example-org/example-repository/issues/9",
            path="src/flags.py",
            category="correctness",
            actor="github:operator",
            reason="A focused regression confirms the missing decision context.",
            now=now - timedelta(hours=2),
        )

        report = inspection.quality_report(
            self.runtime,
            repository=self.repository,
            days=30,
            now=now,
        )

        self.assertEqual(report.completed_reviews, 2)
        self.assertEqual(report.published_findings, 3)
        self.assertEqual(report.complete_coverage_reviews, 1)
        self.assertEqual(report.false_positive_signals.count, 2)
        self.assertEqual(report.false_positive_signals.denominator, 3)
        self.assertEqual(report.scope_confusion_signals.count, 1)
        self.assertEqual(report.scope_confusion_signals.denominator, 2)
        self.assertEqual(report.missed_issue_signals.count, 1)
        self.assertEqual(report.missed_issue_signals.denominator, 2)
        self.assertEqual(report.triage_backlog, 1)
        self.assertEqual(report.oldest_triage_backlog_seconds, 45 * 24 * 60 * 60)
        self.assertEqual(
            tuple(
                (item.value, item.count)
                for item in report.actionable_missed_issues_by_target_owner
            ),
            (("repository_decision", 1),),
        )
        self.assertEqual(report.active_suppressions, 1)
        self.assertEqual(report.suppressions_invalidated_by_context, 1)
        self.assertEqual(report.repeat_findings_after_suppressive_decision, 1)
        self.assertEqual(
            {(item.value, item.count) for item in report.noisy_rule_ids},
            {
                ("correctness.boolean-default", 1),
                ("reliability.retry-contract", 1),
            },
        )
        self.assertEqual(
            tuple((item.value, item.count) for item in report.coverage_failure_codes),
            (("patch_unavailable", 1),),
        )
        self.assertEqual(len(report.cohorts), 2)
        self.assertEqual(
            {item.policy_revision for item in report.cohorts},
            {"profile@1", "profile@2"},
        )
        self.assertTrue(
            all(item.review_contract_hash == "4" * 64 for item in report.cohorts)
        )
        self.assertTrue(
            all(item.model_provider == "openai-codex" for item in report.cohorts)
        )
        markdown = quality_report.render_markdown(report)
        self.assertIn("3 published findings", markdown)
        self.assertIn("profile@2", markdown)
        self.assertIn("Current governed state", markdown)

    def test_publication_listing_reuses_durable_plan(self) -> None:
        run = self.start(pr_number=61, request_suffix="4401")
        self.publish_run(run, self.record_finding(run), key_character="d")

        listed = inspection.list_publications(
            self.runtime,
            repository=self.repository,
            pr_number=61,
            limit=10,
        )
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].comment_ids, (900 + int(run.run.id),))
        self.assertEqual(listed[0].status, "posted")


if __name__ == "__main__":
    unittest.main()
