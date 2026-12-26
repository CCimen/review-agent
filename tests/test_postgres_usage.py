from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg

from tests.review_scenario import DSN, TEST_REVIEW_CONTRACT, ReportingTestCase

from review_agent.console import application as console_application
from review_agent.domain.review import ReviewPurpose
from review_agent.operations import inspection
from review_agent.postgres import (
    jobs,
    operations as postgres_operations,
    review_runs as postgres_review_runs,
)
from review_agent.postgres.team_access import AccessDenied, AccessRequest, resolve_scope
from review_agent.postgres.telemetry import TokenUsage, record_usage
from review_agent.postgres.usage import UsageDimension, UsageWindow, usage
from review_agent.review import contract as review_contract


class UsageReportTests(ReportingTestCase):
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
        shared_config = review_contract.resolved_config(
            TEST_REVIEW_CONTRACT, model_route=review_contract.ModelRoute(None, 1, 1, 1),
        )
        run = self.reviews.start(pr_number=95, request_suffix="split-review", resolved_config=shared_config)

        def claim(connection: psycopg.Connection, owner: str) -> jobs.ReviewJob:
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
        page = console_application.usage_requests(
            self.runtime, access=self.admin_access, window=console_application.usage_window()
        )
        (detail,) = page.items
        self.assertEqual(
            (detail.id, detail.started_attempts, detail.reported_attempts, detail.total_tokens),
            (run.run.id, 2, 2, 40),
        )
        with self.runtime.transaction() as connection:
            ((other_id,),) = connection.execute(
                """INSERT INTO review_agent.model_connections (runtime_key, name, state)
                   VALUES ('other', 'Other', 'enabled') RETURNING id"""
            ).fetchall()
            connection.execute(
                "INSERT INTO review_agent.model_accounts (connection_id, provider) VALUES (%s, %s)",
                (other_id, TEST_REVIEW_CONTRACT.model_provider),
            )
        other = self.reviews.start(
            pr_number=96,
            request_suffix="other-connection",
            resolved_config=review_contract.resolved_config(
                TEST_REVIEW_CONTRACT,
                model_route=review_contract.ModelRoute(None, other_id, 1, 1),
            ),
        )
        shared = self.reviews.start(pr_number=97, request_suffix="shared-connection", resolved_config=shared_config)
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

    def test_admin_usage_and_publication_time_are_independent_of_request_time(
        self,
    ) -> None:
        run = self.reviews.start(pr_number=84, request_suffix="usage-window")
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
        publication = self.reviews.publish_run(
            run, self.reviews.record_finding(run, findings=()), key_character="f"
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
        unknown = self.reviews.start(pr_number=85, request_suffix="usage-unknown")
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
        start = self.reviews.start(pr_number=184, request_suffix="usage-plan").run.started_at
        end = start + timedelta(days=1)
        prepared = "SELECT name FROM pg_prepared_statements ORDER BY name"
        with psycopg.connect(DSN, prepare_threshold=0) as connection:
            scope = resolve_scope(connection, self.admin_access)
            before = connection.execute(prepared, prepare=False).fetchall()
            usage(
                connection, scope=scope, window=UsageWindow(start, end, end),
                dimension="repository", sort="requests",
                search="", offset=0, limit=25,
            )
            after = connection.execute(prepared, prepare=False).fetchall()
            self.assertEqual(after, before)

    def test_admin_usage_attributes_requests_and_all_reported_attempts_without_fanout(
        self,
    ) -> None:
        first_repository = self.reviews.repository
        original = console_application.create_team(
            self.runtime,
            access=self.admin_access,
            name="Original",
            description="",
            reason="Usage report fixture",
        )
        alice = self.reviews.start(
            pr_number=180,
            request_suffix="usage-alice",
            resolved_config=review_contract.resolved_config(
                TEST_REVIEW_CONTRACT,
                model_route=review_contract.ModelRoute(original.id, 1, 1, 1),
            ),
        )
        failed = self.reviews.start(pr_number=181, request_suffix="usage-alice-failed")
        other = replace(self.reviews, repository="other-org/usage-repository", provider_repository_id=931)
        bob = other.start(pr_number=180, request_suffix="usage-bob")
        unknown = other.start(pr_number=181, request_suffix="usage-unknown-user")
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
        self.reviews.publish_run(
            alice, self.reviews.record_finding(alice, findings=()), key_character="7"
        )
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        end = datetime(2026, 9, 3, tzinfo=timezone.utc)
        # Usage arrives after this request period. It still belongs to these requests.
        expected_groups: dict[UsageDimension, int] = {
            "team": 2, "admission_team": 2, "repository": 2, "requester": 3,
        }
        for dimension, groups in expected_groups.items():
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
            repository=other.repository.upper(),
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
                (team.id, self.admin_access.user_id, other.repository),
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

    def test_usage_distinguishes_event_senders_from_explicit_starts_and_current_grants(self) -> None:
        start = datetime(2024, 9, 1, 23, 59, tzinfo=timezone.utc)
        later = start + timedelta(minutes=2)
        end = later + timedelta(days=1)
        team = console_application.create_team(
            self.runtime, access=self.admin_access, name="Platform", description="", reason="Usage",
        )
        access = AccessRequest(self.admin_access.user_id, team.id)
        manual = self.reviews.start(pr_number=10, request_suffix="explicit").run
        automatic, rerun = (
            self.reviews.start(pr_number=number, request_suffix=str(number), purpose=ReviewPurpose.DOCUMENTATION).run
            for number in (11, 12)
        )
        other = replace(self.reviews, repository="other/service", provider_repository_id=931)
        previous = other.start(pr_number=13, request_suffix="another-team").run
        with self.runtime.transaction() as connection:
            connection.execute(
                "INSERT INTO review_agent.team_repositories (repository_id, team_id, assigned_by) "
                "SELECT id, %s, %s FROM review_agent.repositories WHERE full_name = %s",
                (team.id, access.user_id, self.reviews.repository),
            )
            # A second comment sharing the first run must not double its usage.
            connection.execute(
                "INSERT INTO review_agent.review_requests VALUES ('github:issue-comment:22', %s)", (manual.id,)
            )
            connection.execute(
                "UPDATE review_agent.review_runs SET trigger_user=' Alice ', started_at=%s, "
                "trigger_comment_id=9007199254740993 WHERE id = %s", (start, manual.id),
            )
            for run, login in ((automatic, "BOB"), (rerun, "Clara")):
                connection.execute(
                    "UPDATE review_agent.review_runs SET trigger_user=%s, started_at=%s WHERE id = %s",
                    (login, later, run.id),
                )
            connection.execute(
                "UPDATE review_agent.review_runs SET trigger_user='Eve', started_at=%s, "
                "trigger_comment_id=99 WHERE id = %s", (start, previous.id),
            )
            connection.execute(
                """INSERT INTO review_agent.documentation_admissions (
                    review_run_id, delivery_id, trigger_kind, trigger_json, policy_json,
                    promoted_delivery_id, promotion_json, promoted_at
                ) VALUES (%s, 1, 'automatic', '{}', '{}', 2, '{}', %s),
                         (%s, 3, 'check_rerun', '{}', '{}', NULL, NULL, NULL)""",
                (automatic.id, later, rerun.id),
            )
            grants = ((1, "Alice", start), (2, "Bob", start), (3, "Clara", start), (4, "Dana", end), (5, "Eve", later))
            for uid, login, granted in grants:
                connection.execute(
                    """INSERT INTO review_agent.repository_review_requesters
                       SELECT id, %s, %s, %s FROM review_agent.repositories""",
                    (uid, login, granted),
                )
        window = console_application.usage_window(start=start, end=end)
        report = console_application.usage(self.runtime, access=access, start=start, end=end)
        self.assertEqual(
            (report.totals.requests, report.totals.manual_requests, report.totals.active_days, report.totals.last_request_at),
            (3, 2, 2, later),
        )
        self.assertEqual(report.items[0].manual_requests, 2)
        by_user = console_application.usage(
            self.runtime, access=access, start=start, end=end, dimension="requester", sort="manual_requests",
        )
        self.assertEqual(by_user.totals.manual_requester_count, 2)
        self.assertEqual([(r.requester, r.manual_requests) for r in by_user.items],
                         [("alice", 1), ("clara", 1), ("bob", 0)])
        first = console_application.usage_requests(self.runtime, access=access, window=window, limit=1)
        self.assertEqual((first.items[0].id, first.items[0].trigger_kind), (rerun.id, "check_rerun"))
        rest = console_application.usage_requests(self.runtime, access=access, window=window, cursor=first.next_cursor)
        self.assertIsNone(rest.next_cursor)
        self.assertEqual(
            [(row.trigger_kind, row.promoted, row.requester, row.trigger_comment_id) for row in rest.items],
            [("automatic", True, "bob", None), ("manual", False, "alice", "9007199254740993")],
        )
        self.assertIsNone(rest.items[0].total_tokens)
        # A check rerun counts. Sending an automatic event or promoting it does not.
        unmatched = console_application.unmatched_grants(self.runtime, access=access, window=window)
        self.assertEqual([row.requester for row in unmatched.items], ["Bob", "Eve"])
        self.assertEqual([row.checked_since for row in unmatched.items], [start, later])
        # Clara's rerun lands exactly on the excluded end of this shorter period.
        earlier = console_application.unmatched_grants(self.runtime, access=access, window=replace(window, end=later))
        self.assertEqual([row.requester for row in earlier.items], ["Bob", "Clara"])
        # Alice's request matches only its own repository and only in the original window.
        alice = replace(window, requester="Alice")
        page = console_application.unmatched_grants(self.runtime, access=self.admin_access, window=alice)
        self.assertEqual([row.repository for row in page.items], [other.repository])
        page = console_application.unmatched_grants(self.runtime, access=access, window=replace(alice, start=later))
        self.assertEqual([(row.requester, row.checked_since) for row in page.items], [("Alice", later)])
        docs = replace(window, purpose=ReviewPurpose.DOCUMENTATION)
        page = console_application.unmatched_grants(self.runtime, access=access, window=docs, limit=1)
        self.assertEqual([row.requester for row in page.items], ["Alice"])
        page = console_application.unmatched_grants(self.runtime, access=access, window=docs, cursor=page.next_cursor)
        self.assertEqual([row.requester for row in page.items], ["Bob", "Eve"])
        self.assertIsNone(page.next_cursor)
        # Eve's earlier start in the other repository predates her current grant.
        before_grant = replace(window, repository=other.repository.upper(), requester="eVe")
        page = console_application.unmatched_grants(self.runtime, access=self.admin_access, window=before_grant)
        self.assertEqual([(row.repository, row.requester) for row in page.items], [(other.repository, "Eve")])

    def test_admin_usage_bounds_request_time_and_rechecks_application_authorization(
        self,
    ) -> None:
        run = self.reviews.start(pr_number=183, request_suffix="usage-date-boundary")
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
        for read in (console_application.usage_requests, console_application.unmatched_grants):
            with self.assertRaises(AccessDenied):
                read(self.runtime, access=self.admin_access, window=console_application.usage_window())
