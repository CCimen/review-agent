from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import psycopg
from psycopg.abc import Params, QueryNoTemplate

from tests import support
from tests.review_scenario import DSN, ReportingTestCase

from review_agent.domain.review import DiffState, JsonObject, JsonValue
from review_agent.operations import inspection
from review_agent.postgres import quality_report, reporting
from review_agent.review import decisions as review_decisions


class QualityReportTests(ReportingTestCase):
    def test_quality_report_has_explicit_zero_denominators(self) -> None:
        self.reviews.register_repository()
        now = datetime(2026, 8, 28, 12, 0, tzinfo=timezone.utc)

        report = inspection.quality_report(
            self.runtime,
            repository=self.reviews.repository,
            days=30,
            now=now,
        )

        self.assertEqual(report.repository, self.reviews.repository)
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

    def test_quality_report_keeps_rule_counts_consistent_during_a_decision(self) -> None:
        run = self.reviews.start(pr_number=71, request_suffix="quality-snapshot")
        finding = self.reviews.finding()
        item = self.reviews.record_finding(run, findings=(finding,)).items[0]
        with psycopg.connect(DSN) as writer, self.runtime.transaction() as reader:
            reader.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            ((now,),) = writer.execute("SELECT statement_timestamp()").fetchall()
            review_decisions.decide_finding_in_transaction(
                writer,
                review_decisions.DecisionRequest(
                    repository=self.reviews.repository, fingerprint=item.fingerprint,
                    occurrence_id=int(item.occurrence_id), decision="false_positive",
                    reason="The caller checks the flag.", actor="operator",
                ),
                now=now,
            )

            def report() -> quality_report.QualityReport:
                return quality_report.build_report(
                    reader, repository=self.reviews.repository, window_days=1,
                    window_started_at=now, window_ended_at=now + timedelta(days=1),
                )

            execute = reader.execute

            def commit_after_totals(query: QueryNoTemplate, params: Params | None = None):
                cursor = execute(query, params)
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
        contract: dict[str, JsonValue] = {
            "sha256": "4" * 64,
            "model_provider": "openai-codex",
            "model": "gpt-5.6-sol",
        }
        resolved_config: JsonObject = {
            "profile": "default-standard",
            "review_contract": contract,
        }
        first = self.reviews.start(
            pr_number=71,
            request_suffix="4501",
            paths=("src/flags.py", "src/missing.py"),
            resolved_config=resolved_config,
        )
        first_batch = self.reviews.record_finding(first)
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
        first_publication = self.reviews.publish_run(first, first_batch, key_character="5")
        review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.reviews.repository,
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
            self.reviews.finding(),
            self.reviews.finding(
                rule_id="reliability.retry-contract",
                path="src/retry.py",
                anchor="retry contract",
                title="Retry contract can lose a request",
            ),
        )
        second = self.reviews.start(
            pr_number=72,
            request_suffix="4502",
            head_sha="e" * 40,
            paths=tuple(item.path for item in second_findings),
            policy_revision="profile@2",
            resolved_config=resolved_config,
        )
        second_batch = self.reviews.record_finding(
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
        second_publication = self.reviews.publish_run(second, second_batch, key_character="6")
        review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.reviews.repository,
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
            connection.execute(
                """
                INSERT INTO review_agent.review_quality_feedback (
                    pull_request_id, publication_id, local_reference,
                    category, reason, actor_user_id, created_at
                ) VALUES (%s, %s, %s, 'scope_confusion', %s, %s, %s)
                """,
                (
                    second.run.pull_request_id,
                    second_publication.id,
                    second_batch.items[0].local_reference,
                    "This finding is outside the pull request scope.",
                    "developer-1",
                    now - timedelta(hours=4),
                ),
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
            repository=self.reviews.repository,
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
