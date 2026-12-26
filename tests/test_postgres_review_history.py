from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tests.review_scenario import TEST_REVIEW_CONTRACT, ReportingTestCase

from review_agent.console import application as console_application
from review_agent.domain.documentation_review import DocumentationOutcome
from review_agent.domain.publication import PublicationPartType
from review_agent.domain.review import ReviewPurpose
from review_agent.postgres import (
    documentation_reviews,
    jobs,
    publications,
    registry,
    review_runs as postgres_review_runs,
)
from review_agent.review import contract as review_contract


class ReviewHistoryTests(ReportingTestCase):
    def test_review_history_distinguishes_review_retry_and_expired_worker(self) -> None:
        run = self.reviews.start(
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
        assert waiting is not None and waiting.item.next_attempt_at is not None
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
        assert active is not None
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
        assert expired is not None
        self.assertEqual(expired.item.state, "stalled")

    def test_waiting_review_reports_the_earliest_part_and_restricts_connection_status(self) -> None:
        run = self.reviews.start(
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
            ((earliest,),) = connection.execute(
                "UPDATE review_agent.review_jobs SET available_at = created_at + interval '5 minutes' "
                "WHERE part = 2 RETURNING available_at"
            ).fetchall()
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

    def test_review_history_keeps_publication_retry_and_recovery_in_delivery(self) -> None:
        run = self.reviews.start(pr_number=94, request_suffix="progress-publication")
        publication = self.reviews.prepare_publication(
            run, self.reviews.record_finding(run, findings=()), key_character="f"
        )
        with self.runtime.transaction() as connection:
            claim = publications.claim_publication(connection, publication.id)
            assert claim.publication.posting_started_at is not None
            publications.fail_publication(
                connection, publication_id=publication.id,
                posting_started_at=claim.publication.posting_started_at,
                failure_code="github_rate_limited", retryable=True,
                retry_delay=timedelta(hours=1),
            )
        delayed = console_application.review_detail(
            self.runtime, access=self.admin_access, run_id=int(run.run.id)
        )
        assert delayed is not None and delayed.item.next_attempt_at is not None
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
        assert expired is not None
        self.assertEqual(expired.item.state, "stalled")
        self.assertIsNone(expired.markdown)

    def test_admin_purpose_filters_keep_counts_and_selected_evidence_separate(
        self,
    ) -> None:
        from review_agent.domain.documentation_scope import ChangedPath, DocumentationScope

        code = self.reviews.start(pr_number=17, request_suffix="purpose-code")
        batch = self.reviews.record_finding(code, findings=())
        self.reviews.publish_run(code, batch, key_character="c")
        docs = self.reviews.start(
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
                    head_sha=self.reviews.head_sha,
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
        self.assertEqual(detail.documentation.head_sha, self.reviews.head_sha)

    def test_admin_counts_requests_separately_and_keeps_recovered_failures(
        self,
    ) -> None:
        failed = self.reviews.start(pr_number=17, request_suffix="admin-failed")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, failed.run.id, failure_code="review_failed"
            )
        for suffix, key in (("first", "d"), ("again", "e")):
            run = self.reviews.start(
                pr_number=17, request_suffix=f"admin-{suffix}", policy_revision=suffix
            )
            batch = self.reviews.record_finding(run, findings=())
            self.reviews.publish_run(run, batch, key_character=key)
        active = self.reviews.start(pr_number=18, request_suffix="admin-active")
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
            repository=self.reviews.repository,
            status="failed",
        )
        self.assertEqual([item.id for item in history.items], [failed.run.id])
        self.assertTrue(history.items[0].recovered)
        self.assertFalse(history.items[0].is_latest)
        first = console_application.history(
            self.runtime, access=self.admin_access, days=7, limit=1
        )
        self.assertEqual(first.items[0].coverage.state.value, "incomplete")
        active_page = console_application.history(
            self.runtime, access=self.admin_access, days=7, status="active"
        )
        self.assertEqual([item.id for item in active_page.items], [active.run.id])

    def test_admin_totals_cover_matching_rows_beyond_the_page(self) -> None:
        self.reviews.start(pr_number=81, request_suffix="totals-one")
        self.reviews.start(pr_number=82, request_suffix="totals-two")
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
        last = None
        for index in range(20):
            run = self.reviews.start(
                pr_number=91,
                request_suffix=f"group-{index}",
                head_sha=("a" if index < 19 else "b") * 40,
            )
            last = run
            with self.runtime.transaction() as connection:
                postgres_review_runs.fail_run(
                    connection, run.run.id, failure_code="review_failed"
                )
        other = self.reviews.start(pr_number=92, request_suffix="group-other")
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
        assert last is not None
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
            repository=self.reviews.repository,
            pr_number=91,
            before_id=int(last.run.id),
            limit=1,
        )
        self.assertEqual(older.items[0].previous_head_sha, older.items[0].head_sha)
        empty = console_application.pull_requests(
            self.runtime, access=self.admin_access, before_id=1
        )
        self.assertEqual((empty.items, empty.total), ((), 2))

    def test_admin_reader_returns_exact_published_snapshot_and_excludes_drafts(
        self,
    ) -> None:
        first = self.reviews.start(pr_number=94, request_suffix="reader-published")
        published = self.reviews.publish_run(
            first, self.reviews.record_finding(first, findings=()), key_character="1"
        )
        second = self.reviews.start(
            pr_number=94, request_suffix="reader-draft", head_sha="c" * 40
        )
        draft = self.reviews.prepare_publication(
            second,
            self.reviews.record_finding(second, findings=(), head_sha="c" * 40),
            key_character="2",
        )
        self.reviews.start(pr_number=95, request_suffix="reader-other")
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
            f"https://github.com/{self.reviews.repository}/pull/94#issuecomment-{900 + int(first.run.id)}",
        )
        self.assertEqual(
            [item.id for item in detail.requests], [second.run.id, first.run.id]
        )
        self.assertFalse(detail.item.is_latest)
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
        runs: list[postgres_review_runs.StartedRun] = []
        for index in range(22):
            run = self.reviews.start(pr_number=96, request_suffix=f"reader-page-{index}")
            runs.append(run)
            with self.runtime.transaction() as connection:
                postgres_review_runs.fail_run(
                    connection, run.run.id, failure_code="review_failed"
                )
        self.reviews.start(pr_number=97, request_suffix="reader-page-other")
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
