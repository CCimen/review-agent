from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from tests import support
from tests.review_scenario import DSN, TEST_REVIEW_CONTRACT, ReportingTestCase

from review_agent.domain import input_checks
from review_agent.domain.review import DiffState, ReviewPhase
from review_agent.operations import inspection, readiness
from review_agent.postgres import (
    jobs,
    operations as postgres_operations,
    reporting,
    review_runs as postgres_review_runs,
    webhook_deliveries,
)
from review_agent.postgres.telemetry import WorkerTelemetry
from review_agent.review import contract as review_contract, decisions as review_decisions


def run_cli(module: str, *args: str) -> str:
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-m", f"review_agent.cli.{module}", *args],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src"), "REVIEW_AGENT_DATABASE_URL": DSN},
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


class PostgreSQLOperatorReportingTests(ReportingTestCase):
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
                    provider_repository_id=self.reviews.provider_repository_id,
                    repository_full_name=self.reviews.repository,
                    command_category=webhook_deliveries.CommandCategory.REVIEW,
                    normalized_schema_version=1,
                    normalized_payload={"command": "review", "pull_request_number": 12},
                ),
                max_attempts=3,
            )
        return result.delivery

    def test_queue_inventory_exposes_waiting_webhook_and_missing_consumer(self) -> None:
        self.register_webhook()
        with self.runtime.transaction() as connection:
            connection.execute(
                """UPDATE review_agent.github_webhook_deliveries
                   SET received_at = statement_timestamp() - interval '10 minutes',
                       available_at = statement_timestamp() - interval '5 minutes'"""
            )
        self.runtime.readiness()
        inventory = json.loads(run_cli("admin", "queues", "inspect"))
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
        queued = self.reviews.start(
            pr_number=90, request_suffix="quota-wait",
            resolved_config=review_contract.resolved_config(
                TEST_REVIEW_CONTRACT,
                model_route=review_contract.ModelRoute(None, 1, 1, 1),
            ),
        )
        failed = self.reviews.start(pr_number=91, request_suffix="failure-notice-wait")
        reviewed = self.reviews.start(pr_number=92, request_suffix="publication-wait")
        publication = self.reviews.prepare_publication(
            reviewed, self.reviews.record_finding(reviewed, findings=()), key_character="e"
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
                available = queues[kind].next_available_at
                assert available is not None
                self.assertGreater(available, snapshot.generated_at)
        report = readiness.doctor(
            {}, runtime=self.runtime, gateway=Mock(), hermes_probe=lambda: True
        )
        self.assertEqual(next(check for check in report.checks if check.name == "queues").status, "ready")

    def test_worker_presence_expires_and_events_remain_bounded(self) -> None:
        run = self.reviews.start(pr_number=86, request_suffix="worker-presence")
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

    def test_finding_inspection_decision_stats_and_bounded_export(self) -> None:
        run = self.reviews.start(pr_number=31, request_suffix="4101")
        batch = self.reviews.record_finding(run)
        fingerprint = batch.items[0].fingerprint

        decision = review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.reviews.repository,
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
            repository=self.reviews.repository,
            limit=20,
            include_suppressed=True,
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].suppressed)
        self.assertEqual(listed[0].latest_decision, decision.decision)

        shown = review_decisions.show_finding(
            self.runtime,
            repository=self.reviews.repository,
            fingerprint=fingerprint[:12],
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(shown.finding.fingerprint, fingerprint)
        self.assertEqual(tuple(item.id for item in shown.decisions), (decision.id,))

        stats = inspection.finding_stats(
            self.runtime,
            repository=self.reviews.repository,
            expiring_within_days=60,
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(stats.findings_total, 1)
        self.assertEqual(stats.active_suppressions, 1)
        self.assertEqual(stats.active_suppressions_nearing_expiry, 1)

        exported = inspection.export_repository(
            self.runtime,
            repository=self.reviews.repository,
            row_limit=1,
            now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
        )
        payload = exported.to_json_obj()
        self.assertEqual(payload["repository"], self.reviews.repository)
        observations = payload["finding_observations"]
        decisions = payload["decisions"]
        self.assertIsInstance(observations, list)
        self.assertIsInstance(decisions, list)
        assert isinstance(observations, list)
        assert isinstance(decisions, list)
        self.assertEqual(len(observations), 1)
        self.assertEqual(len(decisions), 1)

        with self.runtime.transaction() as connection:
            scope = reporting.repository_scope(connection, repository=self.reviews.repository)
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
                repository=self.reviews.repository,
                row_limit=0,
            )

    def test_run_reporting_and_stale_recovery_are_atomic(self) -> None:
        stale = self.reviews.start(pr_number=41, request_suffix="4201")
        completed = self.reviews.start(pr_number=42, request_suffix="4202")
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
            repository=self.reviews.repository,
            pr_number=41,
            older_than_minutes=30,
            now=datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(result.failed_count, 1)
        self.assertEqual(result.runs[0].failure_code, "stale_timeout")

        listed = inspection.list_runs(
            self.runtime,
            repository=self.reviews.repository,
            limit=20,
        )
        self.assertEqual({item.status for item in listed}, {"completed", "failed"})

        stats = inspection.run_stats(
            self.runtime,
            repository=self.reviews.repository,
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
        started = self.reviews.start(pr_number=43, request_suffix="4301", paths=paths[::-1])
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
        started = self.reviews.start(pr_number=43, request_suffix="4301")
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
            self.runtime, repository=self.reviews.repository, limit=10, failed_only=True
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
        first = self.reviews.start(pr_number=46, request_suffix="4251")
        first_batch = self.reviews.record_finding(first)
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(connection, first.run.id, failure_code="test_terminal")
        second = self.reviews.start(pr_number=47, request_suffix="4252")
        second_batch = self.reviews.record_finding(second)
        fingerprint = first_batch.items[0].fingerprint

        latest = review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.reviews.repository,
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
                repository=self.reviews.repository,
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
                    repository=self.reviews.repository,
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
        run = self.reviews.start(pr_number=47, request_suffix="4261")
        self.reviews.record_finding(
            run,
            findings=(
                self.reviews.finding(),
                self.reviews.finding(
                    rule_id="reliability.timeout-default",
                    anchor="timeout default",
                    title="Timeout remains disabled",
                ),
            ),
        )
        exported = inspection.export_repository(
            self.runtime,
            repository=self.reviews.repository,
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

    def test_runs_cli_applies_pr_filter_to_listing_and_statistics(self) -> None:
        wanted = self.reviews.start(pr_number=12, request_suffix="filtered-run")
        self.reviews.start(pr_number=2, request_suffix="unrelated-run")
        for extra in ([], ["--stats"], ["--run-id", str(wanted.run.id)]):
            with self.subTest(options=extra):
                result = json.loads(run_cli(
                    "records", "runs", "--repo", self.reviews.repository, "--pr", "12", *extra,
                ))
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
        self.reviews.register_repository()
        args = ("quality", "--days", "30", "--repo", self.reviews.repository)
        payload = json.loads(run_cli("records", *args, "--json"))
        markdown = run_cli("records", *args, "--markdown")
        self.assertEqual(payload["completed_reviews"], 0)
        self.assertEqual(
            payload["false_positive_signals"]["denominator_name"],
            "published_findings",
        )
        self.assertIn("# Review quality", markdown)
        self.assertIn("False-positive decisions", markdown)
        for forbidden in ("accuracy", "precision", "recall"):
            self.assertNotIn(forbidden, markdown.casefold())

    def test_publication_listing_reuses_durable_plan(self) -> None:
        run = self.reviews.start(pr_number=61, request_suffix="4401")
        self.reviews.publish_run(run, self.reviews.record_finding(run), key_character="d")

        listed = inspection.list_publications(
            self.runtime,
            repository=self.reviews.repository,
            pr_number=61,
            limit=10,
        )
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].comment_ids, (900 + int(run.run.id),))
        self.assertEqual(listed[0].status, "posted")
