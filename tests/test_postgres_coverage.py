from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock, patch

import psycopg


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = ROOT / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent import capacity  # noqa: E402
from review_agent.domain.review import (  # noqa: E402
    CoverageState,
    DiffPage,
    DiffState,
    FileDomain,
    FileSide,
    ReviewDomainError,
    ReviewMode,
    ReviewRunId,
    ReviewPhase,
    ReviewStatus,
    resolve_file_read,
    resolve_changed_file,
    resolve_diff_observation,
)
from review_agent.github.client import GitHubReadError
from review_agent.github.gateway import GitHubGatewayRejected
from review_agent.github.source import ReviewSourceBytes, read_review_file_page
from review_agent.postgres import coverage as postgres_coverage  # noqa: E402
from review_agent.postgres import jobs  # noqa: E402
from review_agent.postgres import parts as postgres_parts  # noqa: E402
from review_agent.postgres import review_runs as postgres_review_runs  # noqa: E402
from review_agent.postgres.runtime import PostgreSQLRuntime  # noqa: E402
from review_agent.postgres.migrations import runner  # noqa: E402
from review_agent.tools import (  # noqa: E402
    deliver as deliver_tool,
    findings as finding_tools,
    source as source_tools,
)
from review_agent.review import (  # noqa: E402
    runs as review_runs,
    tool_runtime as review_tool_runtime,
)
from review_agent.domain.diff import prepare_rendered_diff  # noqa: E402
from review_agent.settings import PostgresDatabaseUrl  # noqa: E402
from tests import support  # noqa: E402


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")


class PostgreSQLCoverageInputTests(unittest.TestCase):
    def test_invalid_inventory_path_is_rejected(self) -> None:
        with self.assertRaisesRegex(ReviewDomainError, "path"):
            resolve_changed_file(path="../outside.py", change_status="modified")


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class PostgreSQLCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)
        self.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        self.runtime.open()
        self.addCleanup(self.runtime.close)

    @staticmethod
    def request() -> review_runs.RunRequest:
        return review_runs.RunRequest(
            provider="github",
            provider_repository_id=920,
            repository="team/coverage",
            pr_number=21,
            base_sha="b" * 40,
            head_sha="a" * 40,
            policy_revision="profile@1",
            resolved_config_schema_version=1,
            resolved_config={"profile": "default-standard"},
            request_key="github:issue-comment:2001",
            trigger_comment_id=2001,
            trigger_user="reviewer",
        )

    def start_run(self) -> postgres_review_runs.ReviewRunId:
        result = support.start_review(
            self.runtime, self.request()
        )
        assert isinstance(result, postgres_review_runs.StartedRun)
        return result.run.id

    @staticmethod
    def changed_file(
        path: str,
        *,
        change_status: str = "modified",
    ) -> review_runs.RunChangedFile:
        return review_runs.RunChangedFile(
            path=path,
            change_status=change_status,
            domain=FileDomain.BACKEND,
            review_mode=ReviewMode.NORMAL,
        )

    def test_inventory_registration_is_atomic_incremental_and_honest(self) -> None:
        run_id = self.start_run()
        first = support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=2,
            registration_complete=False,
        )
        self.assertEqual(first.changed_files_registered, 1)
        self.assertFalse(first.registration_complete)

        with self.assertRaises(postgres_coverage.CoverageConflict):
            support.register_changed_files(
                self.runtime,
                run_id=run_id,
                files=(
                    self.changed_file("src/b.py"),
                    self.changed_file("src/c.py"),
                ),
                changed_files_reported=2,
                registration_complete=False,
            )
        with self.assertRaises(postgres_coverage.CoverageConflict):
            support.register_changed_files(
                self.runtime,
                run_id=run_id,
                files=(
                    self.changed_file("src/b.py"),
                    self.changed_file("src/a.py", change_status="removed"),
                ),
                changed_files_reported=2,
                registration_complete=False,
            )
        after_conflict = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(after_conflict.changed_files_registered, 1)
        self.assertFalse(after_conflict.registration_complete)

        complete = support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/b.py"),),
            changed_files_reported=2,
            registration_complete=True,
        )
        self.assertEqual(complete.changed_files_reported, 2)
        self.assertEqual(complete.changed_files_registered, 2)
        self.assertTrue(complete.registration_complete)

    def test_diff_fill_rechecks_snapshot_and_stops_when_the_head_changes(self) -> None:
        run_id = self.start_run()
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=1,
            registration_complete=True,
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.advance_phase(
                connection, run_id, ReviewPhase.FETCHING_PR
            )
        client = Mock()
        pull = {
            "state": "open",
            "base": {"sha": "b" * 40},
            "head": {"sha": "a" * 40},
            "changed_files": 1,
        }
        client.get_review_pull.return_value = SimpleNamespace(
            repository="team/coverage",
            pr_number=21,
            payload=pull,
        )
        diff = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-old\n+new\n"
        client.get_review_diff.return_value = SimpleNamespace(
            state="ok",
            body=diff.encode(),
            truncated=False,
        )
        source = SimpleNamespace(
            run_id=int(run_id),
            client=client,
            lease=SimpleNamespace(job_id=7, lease_generation=1),
        )
        with (
            patch.object(
                source_tools, "gateway_source_session", return_value=source
            ),
            patch.object(
                source_tools, "postgres_runtime", return_value=self.runtime
            ),
            patch.object(
                review_tool_runtime, "postgres_runtime", return_value=self.runtime
            ),
        ):
            first = json.loads(
                source_tools.pr_diff.__wrapped__(
                    {"run_id": run_id, "path": "src/a.py"}
                )
            )
            self.assertEqual(first["diff"], diff)
            self.assertEqual(client.get_review_pull.call_count, 2)
            coverage = review_runs.summarize_coverage(
                self.runtime, run_id
            )
            self.assertEqual(coverage.state, CoverageState.COMPLETE)

            pull["head"] = {"sha": "c" * 40}
            second = json.loads(
                source_tools.pr_diff.__wrapped__(
                    {"run_id": run_id, "path": "src/a.py"}
                )
            )
        self.assertEqual(second["status"], "superseded")
        self.assertEqual(client.get_review_pull.call_count, 3)
        self.assertEqual(client.get_review_diff.call_count, 1)
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, run_id)
        self.assertEqual(run.failure_code, "snapshot_superseded")

    def run_reaching(
        self, phase: ReviewPhase, *, file_count: int = 1, reported: int | None = None
    ) -> tuple[ReviewRunId, dict[str, object], SimpleNamespace]:
        run_id = self.start_run()
        if reported is None:
            reported = file_count
        if file_count:
            support.register_changed_files(
                self.runtime,
                run_id=run_id,
                files=tuple(self.changed_file(f"src/{i}.py") for i in range(file_count)),
                changed_files_reported=reported,
                registration_complete=file_count == reported,
            )
        with self.runtime.transaction() as connection:
            for step in (ReviewPhase.FETCHING_PR, ReviewPhase.COLLECTING_DIFF, ReviewPhase.REVIEWING):
                postgres_review_runs.advance_phase(connection, run_id, step)
                if step is phase:
                    break
        pull: dict[str, object] = {
            "state": "open",
            "base": {"sha": "b" * 40},
            "head": {"sha": "a" * 40},
            "changed_files": reported,
        }
        client = Mock()
        client.get_review_pull.return_value = SimpleNamespace(
            repository="team/coverage", pr_number=21, payload=pull
        )
        source = SimpleNamespace(
            run_id=int(run_id), client=client, lease=SimpleNamespace(job_id=7, lease_generation=1)
        )
        return run_id, pull, source

    def read_file(self, source: SimpleNamespace, path: str, side: str) -> dict[str, object]:
        with (
            patch.object(source_tools, "gateway_source_session", return_value=source),
            patch.object(source_tools, "postgres_runtime", return_value=self.runtime),
            patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime),
        ):
            return json.loads(
                source_tools.pr_file.__wrapped__(
                    {"run_id": source.run_id, "path": path, "side": side}
                )
            )

    def test_pr_file_rechecks_the_head_after_listing_a_legacy_run(self) -> None:
        run_id, pull, source = self.run_reaching(ReviewPhase.COLLECTING_DIFF, file_count=0, reported=1)

        def list_after_push(**_params: object) -> ReviewSourceBytes:
            # The first response stays pinned to the original head and file count.
            source.client.get_review_pull.return_value.payload = {**pull, "head": {"sha": "c" * 40}}
            return ReviewSourceBytes(
                "ok", b'[{"filename":"src/a.py","status":"removed"}]', False, {}
            )

        source.client.get_changed_files_page.side_effect = list_after_push
        result = self.read_file(source, "src/a.py", "base")
        source.client.get_review_file_page.assert_not_called()
        self.assertEqual(result["status"], "superseded")
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, run_id)
        self.assertEqual((run.status, run.failure_code), (ReviewStatus.SUPERSEDED, "snapshot_superseded"))

    def test_pr_file_uses_a_complete_index_for_unchanged_context(self) -> None:
        _, _, source = self.run_reaching(ReviewPhase.COLLECTING_DIFF)
        result = self.read_file(source, "src/context.py", "base")
        self.assertEqual(result["valid_side"], "head")
        source.client.get_changed_files_page.assert_not_called()

    def test_pr_file_only_suggests_head_with_complete_legacy_listing(self) -> None:
        _, _, source = self.run_reaching(ReviewPhase.COLLECTING_DIFF, file_count=0, reported=2)
        for files, expected in ((["a"], None), (["a", "b"], "head")):
            body = json.dumps([{"filename": name, "status": "modified"} for name in files])
            source.client.get_changed_files_page.return_value = ReviewSourceBytes(
                "ok", body.encode(), False, {}
            )
            result = self.read_file(source, "src/context.py", "base")
            self.assertEqual(result["file_state"], "side_unavailable")
            self.assertEqual(result.get("valid_side"), expected)
        source.client.get_review_file_page.assert_not_called()

    def test_pr_file_keeps_unindexed_paths_at_head_without_relisting_the_pr(self) -> None:
        run_id, _, source = self.run_reaching(ReviewPhase.COLLECTING_DIFF, reported=3001)
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run_scope(connection, run_id)
            missing = postgres_coverage.lookup_run_file(
                connection,
                run_id=run_id,
                repository=run.repository,
                pr_number=run.pr_number,
                path="src/removed.py",
            )
        self.assertEqual(missing, postgres_coverage.RunFileLookup(None, False, 3001))
        github = Mock()
        github.request_json.side_effect = [
            GitHubReadError("not_found", "Not Found", status=404),
            {"type": "file", "encoding": "base64", "content": base64.b64encode(b"context").decode()},
        ]

        def page(*, run_id, job_id, lease_generation, **params):
            return read_review_file_page(github, run, **params)

        source.client.get_review_file_page.side_effect = page
        removed = self.read_file(source, "src/removed.py", "head")
        base = self.read_file(source, "src/removed.py", "base")
        head = self.read_file(source, "src/context.py", "head")
        source.client.get_changed_files_page.assert_not_called()
        self.assertEqual(removed["file_state"], "not_found_at_revision")
        self.assertNotIn("valid_side", removed)
        self.assertIn("coverage marked incomplete", str(removed["next_action"]))
        self.assertTrue(base["terminal"])
        self.assertFalse(base["retryable"])
        self.assertNotIn("valid_side", base)
        self.assertIn("index is incomplete", str(base["next_action"]))
        self.assertEqual(head["content"], "1: context")
        self.assertEqual(
            [call.kwargs["side"] for call in source.client.get_review_file_page.call_args_list],
            ["head", "head"],
        )
        coverage = review_runs.summarize_coverage(self.runtime, run_id)
        self.assertFalse(coverage.registration_complete)
        self.assertEqual(coverage.supporting_context_paths_read, 1)
        self.assertEqual(coverage.changed_paths_with_complete_diff, 0)

    def test_a_missing_live_count_cannot_downgrade_a_registered_git_inventory(self) -> None:
        from tests.test_review_diff_reuse import mode_change_diff
        from tests.test_review_part_tools import finding

        run_id, pull, source = self.run_reaching(ReviewPhase.COLLECTING_DIFF, file_count=3001)
        with (
            patch.object(source_tools, "gateway_source_session", return_value=source),
            patch.object(source_tools, "postgres_runtime", return_value=self.runtime),
            patch.object(finding_tools, "gateway_source_session", return_value=source),
            patch.object(finding_tools, "postgres_runtime", return_value=self.runtime),
            patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime),
        ):
            path = "src/3000.py"
            before, after = "def save(): raise LookupError", "def save(): return None"
            suggestion = dict(start_line=1, end_line=1, expected_text=after, replacement_text=before)
            payload = {"run_id": run_id, "findings": [finding(path=path, line=1, suggestion=suggestion)]}
            for count in (None, 0):
                with self.subTest(changed_files=count):
                    if count is None:
                        del pull["changed_files"]
                    else:
                        pull["changed_files"] = count
                    diff = source_tools.pr_diff.__wrapped__({"run_id": run_id, "path": path})
                    record = finding_tools.record_review_findings.__wrapped__(payload)
                    for result in (diff, record):
                        self.assertTrue(json.loads(result).get("retryable"), result)

            # The suggestion needs the edited hunk beyond the REST ceiling.
            pull.update(changed_files=3001, additions=1, deletions=1)
            source.client.get_large_review_diff.return_value = mode_change_diff(
                [f"src/{i}.py" for i in range(3000)], edit=(path, before, after),
            )
            source.client.get_review_file_page.return_value = SimpleNamespace(
                state="ok", revision="a" * 40, partial_line=False, complete_lines=1, content=f"1: {after}",
            )
            result = json.loads(finding_tools.record_review_findings.__wrapped__(payload))
        self.assertEqual(result["recorded"][0]["context_hash"], "2" * 40)
        self.assertEqual(result["recorded"][0]["suggestion_status"], "recorded")
        self.assertEqual(result["suggestions_recorded"], 1)
        source.client.get_review_diff.assert_not_called()
        source.client.get_changed_files_page.assert_not_called()

    def test_push_during_a_cold_diff_supersedes_before_exposure(self) -> None:
        self.check_push_during_git_reload(record=False)

    def test_push_during_finding_validation_supersedes_before_recording(self) -> None:
        self.check_push_during_git_reload(record=True)

    def check_push_during_git_reload(self, *, record: bool) -> None:
        from tests.test_review_part_tools import finding

        run_id, pull, source = self.run_reaching(ReviewPhase.COLLECTING_DIFF, file_count=3001)
        pull.update(additions=0, deletions=0)

        def push(**_params: object) -> None:
            source.client.get_review_pull.return_value.payload = {**pull, "head": {"sha": "c" * 40}}
            raise GitHubGatewayRejected("large_diff_unavailable")

        source.client.get_large_review_diff.side_effect = push
        tool = finding_tools if record else source_tools
        with (
            patch.object(tool, "gateway_source_session", return_value=source),
            patch.object(tool, "postgres_runtime", return_value=self.runtime),
            patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime),
        ):
            if record:
                result = finding_tools.record_review_findings.__wrapped__({
                    "run_id": run_id, "findings": [finding(path="src/3000.py")],
                })
            else:
                result = source_tools.pr_diff.__wrapped__({"run_id": run_id, "path": "src/3000.py"})
        self.assertEqual(json.loads(result).get("status"), "superseded", result)
        source.client.get_changed_files_page.assert_not_called()
        self.assertEqual(review_runs.summarize_coverage(self.runtime, run_id).changed_paths_with_complete_diff, 0)
        with self.runtime.transaction() as connection:
            self.assertEqual(postgres_review_runs.get_run(connection, run_id).status, ReviewStatus.SUPERSEDED)
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM review_agent.finding_occurrences WHERE review_run_id = %s", (run_id,)
            ).fetchone())

    def test_recording_reaches_reviewing_and_a_push_supersedes_the_run(self) -> None:
        run_id, pull, source = self.run_reaching(ReviewPhase.COLLECTING_DIFF, file_count=30)
        inventory = review_runs.summarize_coverage(self.runtime, run_id)
        self.assertTrue(inventory.registration_complete)
        self.assertEqual(inventory.changed_files_registered, 30)
        with (
            patch.object(finding_tools, "gateway_source_session", return_value=source),
            patch.object(finding_tools, "postgres_runtime", return_value=self.runtime),
            patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime),
        ):
            # A session that read only diffs records from collecting_diff.
            recorded = json.loads(
                finding_tools.record_review_findings.__wrapped__({"run_id": run_id, "findings": []})
            )
            with self.runtime.transaction() as connection:
                reviewing = postgres_review_runs.get_run(connection, run_id)
            self.assertEqual(review_runs.summarize_coverage(self.runtime, run_id), inventory)
            pull["head"] = {"sha": "c" * 40}
            pushed = json.loads(
                finding_tools.record_review_findings.__wrapped__({"run_id": run_id, "findings": []})
            )
        source.client.get_changed_files_page.assert_not_called()
        self.assertEqual(recorded["recorded"], [])
        self.assertEqual(reviewing.phase, ReviewPhase.REVIEWING)
        self.assertEqual(pushed["status"], "superseded")
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, run_id)
        self.assertEqual(run.failure_code, "snapshot_superseded")

    def test_split_delivery_waits_for_reports_before_requesting_unassigned_diffs(self) -> None:
        run_id, _, source = self.run_reaching(ReviewPhase.REVIEWING, file_count=3)
        assigned = ("src/0.py", "src/1.py")
        support.record_postgres_diff_observation(
            self.runtime, run_id=run_id, paths=assigned, state=DiffState.COMPLETE,
        )
        with self.runtime.transaction() as connection:
            postgres_parts.assign(connection, run_id=run_id, parts=((assigned[0],), (assigned[1],)))
            for part in (1, 2):
                postgres_parts.store_report(connection, run_id=run_id, part=part, report={})
            postgres_parts.mark_report_read(connection, run_id=run_id, part=1, lease_generation=1)

        with (
            patch.object(deliver_tool, "gateway_source_session", return_value=source),
            patch.object(deliver_tool, "postgres_runtime", return_value=self.runtime),
            patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime),
            patch.object(deliver_tool.publish, "prepare_review_publication") as prepare,
        ):
            waiting = json.loads(deliver_tool.review_deliver.__wrapped__({"run_id": run_id}))
            self.assertIn("review_agent_part_report", waiting["next_action"])
            with self.runtime.transaction() as connection:
                postgres_parts.mark_report_read(connection, run_id=run_id, part=2, lease_generation=1)
            gap = json.loads(deliver_tool.review_deliver.__wrapped__({"run_id": run_id}))
            prepare.assert_not_called()
            self.assertEqual((gap["changed_paths_unseen"], gap["changed_paths_with_complete_diff"]), (1, 2))
            self.assertIn("diff_state unseen", gap["next_action"])

            # A second delivery can report incomplete coverage even if the
            # reviewer could not retrieve the remaining file.
            prepare.return_value = SimpleNamespace(
                publication_id=1, findings_count=0, suggestions_count=0,
                resolved_count=0, ignored_previous_verdicts=(),
            )
            retry = json.loads(deliver_tool.review_deliver.__wrapped__({"run_id": run_id}))
            self.assertEqual(retry["stage"], "queued_for_publication")
            prepare.assert_called_once()

    def test_delivery_retries_after_database_timeout_and_missing_count_still_request_unseen_diffs(self) -> None:
        run_id, pull, source = self.run_reaching(ReviewPhase.REVIEWING, file_count=3001)
        with (
            patch.object(deliver_tool, "gateway_source_session", return_value=source),
            patch.object(deliver_tool, "postgres_runtime", return_value=self.runtime),
            patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime),
            patch.object(deliver_tool.publish, "prepare_review_publication") as prepare,
        ):
            with patch.object(postgres_coverage, "file_index_summary", side_effect=psycopg.errors.QueryCanceled()):
                busy = json.loads(deliver_tool.review_deliver.__wrapped__({"run_id": run_id}))
            del pull["changed_files"]
            missing = json.loads(deliver_tool.review_deliver.__wrapped__({"run_id": run_id}))
            self.assertTrue(missing["retryable"])
            with self.runtime.transaction() as connection:
                self.assertEqual(postgres_review_runs.get_run(connection, run_id).phase, ReviewPhase.REVIEWING)
            pull["changed_files"] = 3001
            retried = json.loads(deliver_tool.review_deliver.__wrapped__({"run_id": run_id}))
        self.assertTrue(busy["retryable"])
        prepare.assert_not_called()
        self.assertEqual((retried["stage"], retried["changed_paths_unseen"]), ("validation_failed", 3001))

    def test_delivery_after_a_push_supersedes_instead_of_failing_the_run(self) -> None:
        run_id, pull, source = self.run_reaching(ReviewPhase.REVIEWING, file_count=3001)
        del pull["changed_files"]
        pull["head"] = {"sha": "c" * 40}
        with (
            patch.object(deliver_tool, "gateway_source_session", return_value=source),
            patch.object(deliver_tool, "postgres_runtime", return_value=self.runtime),
            patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime),
        ):
            result = json.loads(deliver_tool.review_deliver.__wrapped__({"run_id": run_id}))
        self.assertEqual(result["status"], "superseded")
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, run_id)
        self.assertEqual((run.status, run.failure_code), (ReviewStatus.SUPERSEDED, "snapshot_superseded"))

    def test_a_closed_pull_request_ends_the_run_at_the_next_tool_call(self) -> None:
        run_id, pull, source = self.run_reaching(ReviewPhase.REVIEWING)
        pull["state"] = "closed"
        with (
            patch.object(finding_tools, "gateway_source_session", return_value=source),
            patch.object(finding_tools, "postgres_runtime", return_value=self.runtime),
            patch.object(deliver_tool, "gateway_source_session", return_value=source),
            patch.object(deliver_tool, "postgres_runtime", return_value=self.runtime),
            patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime),
        ):
            recorded = json.loads(
                finding_tools.record_review_findings.__wrapped__({"run_id": run_id, "findings": []})
            )
            # Later calls in the same turn stop the same way instead of erroring.
            delivered = json.loads(deliver_tool.review_deliver.__wrapped__({"run_id": run_id}))
        for result in (recorded, delivered):
            self.assertEqual(
                (result["status"], result["failure_code"], result["terminal"]),
                ("failed", "pr_not_open", True),
            )
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, run_id)
        self.assertEqual((run.status, run.failure_code), (ReviewStatus.FAILED, "pr_not_open"))

    def test_inventory_rechecks_expiry_after_waiting_on_the_job(self) -> None:
        run_id = self.start_run()
        with self.runtime.transaction() as connection:
            jobs.enqueue_run(
                connection, review_run_id=run_id, priority=0, max_attempts=3, active_job_limit=8,
            )
            job = jobs.claim_next_job(
                connection, lease_owner="worker", lease_duration=timedelta(minutes=1),
                priority_aging_interval=timedelta(minutes=1),
            )
            assert job is not None

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.runtime.transaction() as holder:
                holder.execute("SELECT id FROM review_agent.review_jobs WHERE id = %s FOR UPDATE", (job.id,))
                result = pool.submit(
                    review_runs.register_live_changed_files, self.runtime,
                    review_runs.RunSubject(repository="team/coverage", pr_number=21, run_id=run_id),
                    lease=jobs.WorkerLeaseSession(job.id, job.lease_generation),
                    files=({"path": "stale.py", "status": "modified"},), changed_files_reported=1,
                )
                deadline = time.monotonic() + 5
                while not holder.execute(
                    "SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                ).fetchone():
                    if result.done() or time.monotonic() > deadline:
                        self.fail("registration did not wait for the job")
                    time.sleep(0.01)
                # Same generation, expired between the start of the wait and its release.
                holder.execute(
                    "UPDATE review_agent.review_jobs SET lease_expires_at = statement_timestamp() WHERE id = %s",
                    (job.id,),
                )
            with self.assertRaises(jobs.ReviewJobLeaseLost):
                result.result(timeout=5)
        self.assertEqual(review_runs.summarize_coverage(self.runtime, run_id).changed_files_registered, 0)

    def test_only_the_current_worker_can_register_the_live_inventory(self) -> None:
        run_id = self.start_run()
        subject = review_runs.RunSubject(repository="team/coverage", pr_number=21, run_id=run_id)
        with self.runtime.transaction() as connection:
            jobs.enqueue_run(
                connection, review_run_id=run_id, priority=0, max_attempts=3, active_job_limit=8,
            )

            def claim(owner: str) -> jobs.WorkerLeaseSession:
                job = jobs.claim_next_job(
                    connection, lease_owner=owner, lease_duration=timedelta(minutes=1),
                    priority_aging_interval=timedelta(minutes=1),
                )
                assert job is not None
                return jobs.WorkerLeaseSession(job.id, job.lease_generation)

            old = claim("first")
            jobs.requeue_unstarted_job(
                connection, job_id=old.job_id, lease_owner="first", lease_generation=old.lease_generation,
            )
            current = claim("second")

        with self.assertRaises(jobs.ReviewJobLeaseLost):
            review_runs.register_live_changed_files(
                self.runtime, subject, lease=old,
                files=({"path": "stale.py", "status": "modified"},), changed_files_reported=1,
            )
        self.assertFalse(review_runs.fail_live_run(
            self.runtime, subject, lease=old, failure_code="review_failed",
        ))

        def check_job_lock(*_args: object, **_kwargs: object) -> object:
            # Try to take over at the exact write, without timing a thread.
            with self.assertRaises(psycopg.errors.LockNotAvailable), psycopg.connect(DSN) as probe:
                probe.execute(
                    "SELECT id FROM review_agent.review_jobs WHERE id = %s FOR UPDATE NOWAIT",
                    (current.job_id,),
                )
            return DEFAULT

        with patch.object(
            postgres_coverage, "insert_changed_files",
            wraps=postgres_coverage.insert_changed_files, side_effect=check_job_lock,
        ):
            summary = review_runs.register_live_changed_files(
                self.runtime,
                subject,
                lease=current,
                files=(
                    {"path": "backend/app.py", "status": "modified"},
                    {"path": ".github/workflows/ci.yml", "status": "added"},
                ),
                changed_files_reported=2,
            )

        self.assertEqual(summary.changed_files_registered, 2)
        self.assertTrue(summary.registration_complete)
        self.assertEqual(
            summary.by_domain,
            (("backend", 1), ("infrastructure", 1)),
        )
        self.assertEqual(
            summary.by_review_mode,
            (("configuration", 1), ("normal", 1)),
        )

        with patch.object(review_tool_runtime, "postgres_runtime", return_value=self.runtime):
            review_tool_runtime.mark_run_failed(
                repository=subject.repository, pr_number=subject.pr_number, run_id=int(run_id), lease=current,
            )
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, run_id)
            self.assertEqual((run.status, run.failure_code), (ReviewStatus.FAILED, "review_failed"))
            self.assertEqual(jobs.get_job(connection, current.job_id).status, jobs.ReviewJobStatus.FAILED)

    def test_resume_surfaces_unread_diffs_beyond_the_first_sample(self) -> None:
        run_id, _, _ = self.run_reaching(ReviewPhase.REVIEWING, file_count=43, reported=44)
        paths = sorted(f"src/{i}.py" for i in range(43))
        support.record_postgres_diff_observation(
            self.runtime, run_id=run_id, paths=paths[:40], state=DiffState.COMPLETE
        )
        support.record_postgres_diff_observation(
            self.runtime, run_id=run_id, paths=[paths[40]], state=DiffState.UNAVAILABLE,
            unavailable_reason="patch_unavailable",
        )
        support.record_postgres_diff_observation(
            self.runtime, run_id=run_id, paths=[paths[41]], state=DiffState.TRUNCATED
        )
        subject = review_runs.RunSubject(repository="team/coverage", pr_number=21, run_id=run_id)
        index = review_runs.load_live_run_state(self.runtime, subject).file_index
        self.assertEqual(index.changed_files_registered, 43)
        self.assertFalse(index.registration_complete)
        self.assertEqual(dict(index.by_diff_state), {
            "complete": 40, "unavailable": 1, "truncated": 1, "unseen": 1,
        })
        self.assertEqual(
            [(item.path, item.diff_state) for item in index.sample_paths],
            [(paths[41], "truncated"), (paths[42], "unseen")],
        )

    def test_file_list_resumes_at_the_last_path_that_fit_the_result(self) -> None:
        _, _, source = self.run_reaching(ReviewPhase.COLLECTING_DIFF, file_count=100)
        paths: list[str] = []
        cursor = None
        with (
            patch.object(source_tools, "gateway_source_session", return_value=source),
            patch.object(source_tools, "postgres_runtime", return_value=self.runtime),
            capacity.execution(capacity.CapacityLimits(7_000, 1_000, 7_000)),
        ):
            while len(paths) < 100:
                payload = source_tools.pr_files.__wrapped__(
                    {"run_id": source.run_id, "cursor": cursor, "diff_state": "unseen"}
                )
                self.assertLessEqual(len(payload), 7_000)
                page = json.loads(payload)
                self.assertEqual(page["total_matching"], 100)
                self.assertTrue(page["items"])
                paths.extend(item["path"] for item in page["items"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
                self.assertEqual(cursor, paths[-1])
        self.assertIsNone(cursor)
        self.assertCountEqual(paths, [f"src/{i}.py" for i in range(100)])

    def test_changed_file_pages_can_list_only_unread_diffs(self) -> None:
        run_id = self.start_run()
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=tuple(self.changed_file(f"src/{name}.py") for name in "abcd"),
            changed_files_reported=4,
            registration_complete=True,
        )
        support.record_postgres_diff_observation(
            self.runtime, run_id=run_id, paths=("src/b.py",), state=DiffState.COMPLETE
        )

        def unseen(cursor: str = "") -> postgres_coverage.RunFilePage:
            with self.runtime.transaction() as connection:
                return postgres_coverage.list_run_files(
                    connection,
                    run_id=run_id,
                    repository="team/coverage",
                    pr_number=21,
                    limit=2,
                    cursor=cursor,
                    diff_state=DiffState.UNSEEN,
                )

        first = unseen()
        self.assertEqual(first.total_matching, 3)
        self.assertEqual([item.path for item in first.items], ["src/a.py", "src/c.py"])
        # Reading an earlier path between pages must not skip the remaining ones.
        support.record_postgres_diff_observation(
            self.runtime, run_id=run_id, paths=("src/a.py",), state=DiffState.COMPLETE
        )
        second = unseen(first.next_cursor or "")
        self.assertEqual([item.path for item in second.items], ["src/d.py"])
        self.assertIsNone(second.next_cursor)

    def test_empty_inventory_and_fail_closed_guards_are_explicit(self) -> None:
        run_id = self.start_run()
        unknown = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(unknown.state, CoverageState.UNKNOWN)

        with self.assertRaises(postgres_coverage.CoverageConflict):
            support.register_changed_files(
                self.runtime,
                run_id=run_id,
                files=(self.changed_file("src/a.py"),),
                changed_files_reported=2,
                registration_complete=True,
            )
        rolled_back = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(rolled_back.state, CoverageState.UNKNOWN)
        self.assertEqual(rolled_back.changed_files_registered, 0)

        empty = support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(),
            changed_files_reported=0,
            registration_complete=True,
        )
        self.assertTrue(empty.registration_complete)
        complete = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(complete.state, CoverageState.COMPLETE)

    def test_source_reads_never_claim_complete_diff_coverage(self) -> None:
        run_id = self.start_run()
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=1,
            registration_complete=True,
        )
        support.record_file_reads(
            self.runtime,
            run_id=run_id,
            reads=(
                resolve_file_read(
                    path="src/a.py", side=FileSide.HEAD, start_line=3, end_line=8
                ),
                resolve_file_read(
                    path="docs/context.md", side=FileSide.BASE, start_line=1, end_line=2
                ),
            ),
        )

        source_only = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(source_only.state, CoverageState.INCOMPLETE)
        self.assertEqual(source_only.changed_paths_with_complete_diff, 0)
        self.assertEqual(source_only.changed_paths_with_source_reads, 1)
        self.assertEqual(source_only.supporting_context_paths_read, 1)

        support.record_postgres_diff_observation(
            self.runtime,
            run_id=run_id,
            paths=("src/a.py",),
            state=DiffState.TRUNCATED,
        )
        truncated = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(truncated.state, CoverageState.INCOMPLETE)
        self.assertEqual(truncated.truncated_paths, 1)

        support.record_postgres_diff_observation(
            self.runtime,
            run_id=run_id,
            paths=("src/a.py",),
            state=DiffState.COMPLETE,
        )
        complete = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(complete.state, CoverageState.COMPLETE)
        self.assertEqual(complete.changed_paths_with_complete_diff, 1)
        self.assertEqual(complete.context_ranges_read, 2)

        with self.assertRaises(postgres_coverage.InvalidCoverageTransition):
            support.record_postgres_diff_observation(
                self.runtime,
                run_id=run_id,
                paths=("src/a.py",),
                state=DiffState.TRUNCATED,
            )
        with self.assertRaises(postgres_coverage.CoverageFileNotFound):
            support.record_postgres_diff_observation(
                self.runtime,
                run_id=run_id,
                paths=("docs/context.md",),
                state=DiffState.COMPLETE,
            )

        with self.runtime.transaction() as connection:
            postgres_review_runs.mark_superseded(connection, run_id)
        with self.assertRaises(postgres_coverage.CoverageRunNotActive):
            support.record_file_reads(
                self.runtime,
                run_id=run_id,
                reads=(
                    resolve_file_read(
                        path="src/a.py",
                        side=FileSide.HEAD,
                        start_line=20,
                        end_line=21,
                    ),
                ),
            )

    def test_all_diff_pages_complete_coverage_after_restart(self) -> None:
        run_id = self.start_run()
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=1,
            registration_complete=True,
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.advance_phase(
                connection, run_id, ReviewPhase.FETCHING_PR
            )
            postgres_review_runs.advance_phase(
                connection, run_id, ReviewPhase.COLLECTING_DIFF
            )
        subject = review_runs.RunSubject("team/coverage", 21, run_id)
        text = (
            "diff --git a/src/a.py b/src/a.py\n"
            "--- a/src/a.py\n+++ b/src/a.py\n@@ -0,0 +1 @@\n+" + "å" * 2500 + "\n"
        )
        returned: list[str] = []
        for start in range(0, len(text), 500):
            assembled = prepare_rendered_diff(text).assemble(
                only_path="src/a.py" if start else None,
                max_chars=500,
                start_char=start,
            )
            returned.append(assembled.text)
            exposure = review_runs.DiffExposure(
                exposed_paths=tuple(assembled.exposed_paths),
                page=assembled.page,
            )
            for _ in range(2):
                review_runs.record_live_diff_result(
                    self.runtime, subject, exposure
                )
            self.runtime.close()
            self.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
            self.addCleanup(self.runtime.close)
            self.runtime.open()
        self.assertEqual("".join(returned), text)
        summary = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(summary.state, CoverageState.COMPLETE)

    def test_diff_page_gaps_retries_and_content_changes_remain_incomplete(self) -> None:
        run_id = self.start_run()
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=1,
            registration_complete=True,
        )

        def record(start: int, end: int, digest: str = "a" * 64) -> CoverageState:
            with self.runtime.transaction() as connection:
                postgres_coverage.record_diff_page(
                    connection,
                    run_id=run_id,
                    page=DiffPage("src/a.py", digest, start, end, 100),
                )
                return postgres_coverage.summarize(connection, run_id).state

        # Last page alone, retries and overlapping prefixes leave the middle unread.
        for start, end in ((80, 100), (80, 100), (0, 30), (10, 40)):
            self.assertEqual(record(start, end), CoverageState.INCOMPLETE)
        # A different rendering must not fill a gap in the original content.
        self.assertEqual(record(40, 80, "b" * 64), CoverageState.INCOMPLETE)
        self.assertEqual(record(0, 40), CoverageState.INCOMPLETE)
        self.assertEqual(record(40, 80), CoverageState.INCOMPLETE)
        self.assertEqual(record(80, 100), CoverageState.COMPLETE)
        self.assertEqual(record(80, 100), CoverageState.COMPLETE)
        self.assertEqual(record(40, 80, "b" * 64), CoverageState.COMPLETE)

        with self.runtime.transaction() as connection:
            postgres_review_runs.mark_superseded(connection, run_id)
        with self.assertRaises(postgres_coverage.CoverageRunNotActive):
            record(0, 10)
        new_run = support.start_review(
            self.runtime,
            replace(
                self.request(),
                head_sha="c" * 40,
                request_key="github:issue-comment:2002",
            ),
        )
        self.assertIsInstance(new_run, postgres_review_runs.StartedRun)
        run_id = new_run.run.id
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=1,
            registration_complete=True,
        )
        self.assertEqual(record(40, 100), CoverageState.INCOMPLETE)

    def test_concurrent_diff_pages_do_not_lose_exposure(self) -> None:
        run_id = self.start_run()
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=1,
            registration_complete=True,
        )
        barrier = Barrier(2)

        def record(start: int) -> None:
            with self.runtime.transaction() as connection:
                barrier.wait(timeout=5)
                postgres_coverage.record_diff_page(
                    connection,
                    run_id=run_id,
                    page=DiffPage("src/a.py", "a" * 64, start, start + 50, 100),
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(record, start) for start in (0, 50)]
            for future in futures:
                future.result(timeout=5)
        summary = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(summary.state, CoverageState.COMPLETE)

    def test_diff_page_migration_preserves_legacy_coverage_and_writes(self) -> None:
        self.runtime.close()
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA review_agent CASCADE")
        with tempfile.TemporaryDirectory() as temp:
            previous = Path(temp)
            for source in runner.MIGRATION_DIRECTORY.glob("*.sql"):
                if int(source.name[:3]) < 15:
                    shutil.copy2(source, previous / source.name)
            with psycopg.connect(DSN) as connection:
                runner.apply_migrations(connection, directory=previous)
                with connection.transaction():
                    # Seed the old schema directly; current admission requires later columns.
                    connection.execute("""
                        INSERT INTO review_agent.repositories (
                            provider, provider_repository_id, owner, name, full_name,
                            created_at, updated_at
                        ) VALUES ('github', 912, 'team', 'service', 'team/service', now(), now());
                        INSERT INTO review_agent.pull_requests (repository_id, number, created_at)
                        VALUES (1, 41, now());
                        INSERT INTO review_agent.review_subjects (
                            pull_request_id, base_sha, head_sha, policy_revision,
                            resolved_config_schema_version, resolved_config, resolved_config_hash, created_at
                        ) VALUES (1, repeat('a',40), repeat('b',40), 'profile@1', 1,
                                  '{"profile":"default-standard"}', repeat('c',64), now());
                        INSERT INTO review_agent.review_runs (
                            pull_request_id, review_subject_id, request_key, status, phase,
                            started_at, last_heartbeat_at
                        ) VALUES (1, 1, 'existing:coverage', 'running', 'accepted', now(), now());
                    """)
                    run_id = ReviewRunId(1)
                    postgres_coverage.insert_changed_files(
                        connection,
                        run_id=run_id,
                        files=tuple(
                            resolve_changed_file(path=path, change_status="modified")
                            for path in ("complete.py", "partial.py")
                        ),
                        changed_files_reported=2,
                        registration_complete=True,
                    )
                    for path, state in (
                        ("complete.py", DiffState.COMPLETE),
                        ("partial.py", DiffState.TRUNCATED),
                    ):
                        postgres_coverage.record_diff_observation(
                            connection,
                            run_id=run_id,
                            observation=resolve_diff_observation(
                                paths=(path,), state=state
                            ),
                        )
                    before = postgres_coverage.summarize(connection, run_id)
            with psycopg.connect(DSN) as connection:
                self.assertEqual(
                    runner.apply_migrations(connection),
                    tuple(range(15, runner.discover_migrations()[-1].version + 1)),
                )
                self.assertTrue(
                    runner.inspect_migrations(
                        connection, directory=previous
                    ).database_ahead
                )
                with connection.transaction():
                    self.assertEqual(
                        postgres_coverage.summarize(connection, run_id), before
                    )
                    # Ordinary observation writes still work after upgrade.
                    postgres_coverage.record_diff_observation(
                        connection,
                        run_id=run_id,
                        observation=resolve_diff_observation(
                            paths=("partial.py",), state=DiffState.TRUNCATED
                        ),
                    )
                    for path in ("complete.py", "partial.py"):
                        postgres_coverage.record_diff_page(
                            connection,
                            run_id=run_id,
                            page=DiffPage(path, "a" * 64, 50, 100, 100),
                        )
                    self.assertEqual(
                        postgres_coverage.summarize(connection, run_id), before
                    )

    def test_coverage_write_lock_orders_before_supersession(self) -> None:
        run_id = self.start_run()
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=1,
            registration_complete=True,
        )
        locked = Event()
        release = Event()
        supersede_started = Event()
        read = resolve_file_read(
            path="src/a.py",
            side=FileSide.HEAD,
            start_line=30,
            end_line=31,
        )

        def hold_coverage_lock() -> postgres_coverage.FileReadBatch:
            with self.runtime.transaction() as connection:
                batch = postgres_coverage.insert_file_reads(
                    connection, run_id=run_id, reads=(read,)
                )
                locked.set()
                if not release.wait(timeout=5):
                    raise AssertionError("coverage lock was not released")
                return batch

        def supersede() -> postgres_review_runs.ReviewRun:
            with self.runtime.transaction() as connection:
                supersede_started.set()
                return postgres_review_runs.mark_superseded(connection, run_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            coverage_future = executor.submit(hold_coverage_lock)
            self.assertTrue(locked.wait(timeout=5))
            supersede_future = executor.submit(supersede)
            self.assertTrue(supersede_started.wait(timeout=5))
            try:
                time.sleep(0.1)
                self.assertFalse(supersede_future.done())
            finally:
                release.set()
            batch = coverage_future.result(timeout=5)
            superseded = supersede_future.result(timeout=5)

        self.assertEqual(batch.inserted, 1)
        self.assertEqual(superseded.status, ReviewStatus.SUPERSEDED)

    def test_concurrent_duplicate_ranges_dedupe_without_lost_coverage(self) -> None:
        run_id = self.start_run()
        support.register_changed_files(
            self.runtime,
            run_id=run_id,
            files=(self.changed_file("src/a.py"),),
            changed_files_reported=1,
            registration_complete=True,
        )
        ready = Barrier(4, timeout=10)

        def record(_: int) -> postgres_coverage.FileReadBatch:
            ready.wait()
            return support.record_file_reads(
                self.runtime,
                run_id=run_id,
                reads=(
                    resolve_file_read(
                        path="src/a.py",
                        side=FileSide.HEAD,
                        start_line=10,
                        end_line=15,
                    ),
                ),
            )

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(record, range(4)))

        self.assertEqual(sum(result.inserted for result in results), 1)
        summary = review_runs.summarize_coverage(
            self.runtime, run_id
        )
        self.assertEqual(summary.context_ranges_read, 1)
        self.assertEqual(summary.changed_paths_with_source_reads, 1)


if __name__ == "__main__":
    unittest.main()
