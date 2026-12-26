from __future__ import annotations

import gzip
import json
import sys
import unittest
from contextlib import nullcontext
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent import capacity
from review_agent.review import (
    contract as review_contract,
    parts as review_parts,
    runs as review_runs,
    source_initialization as review_source_initialization,
    tool_runtime as review_tool_runtime,
)
from review_agent.tools import (
    deliver as deliver_tool,
    findings as finding_tools,
    parts as part_tools,
    source as source_tools,
)
from review_agent.domain.model_execution import ModelWindow
from review_agent.domain.review import resolve_review_subject
from review_agent.github import git_snapshot
from review_agent.github.gateway import GitHubGatewayRejected, GitHubGatewayRetryable
from review_agent.github.source import ReviewSourceBytes
from review_agent.postgres.coverage import FileIndexSummary

TEST_REVIEW_CONTRACT = review_contract.ReviewContract(
    profile="default-standard",
    hermes_image="hermes@test",
    model_provider="openai-codex",
    model="gpt-test",
    reasoning_effort="high",
    plugin_result_max_chars=160_000,
    profile_bundle_sha256="1" * 64,
    managed_config_sha256="2" * 64,
    engine_bundle_sha256="3" * 64,
    sha256="contract",
)

REPOSITORY = "example/project"
HEAD = "b" * 40
PULL = {
    "state": "open",
    "base": {"sha": "a" * 40, "repo": {"id": 1, "full_name": REPOSITORY}},
    "head": {"sha": HEAD, "repo": {"id": 1, "full_name": REPOSITORY}},
    "changed_files": 3,
}
SOURCE = SimpleNamespace(run_id=41, lease=SimpleNamespace(job_id=7, lease_generation=3))
WINDOW = ModelWindow(
    context_tokens=500_000, result_chars=100_000, turn_chars=200_000, compaction_tokens=400_000
)


def finding(**overrides: object) -> dict[str, object]:
    return {
        "rule_id": "correctness.null-return",
        "category": "correctness",
        "path": "src/app.py",
        "line": 7,
        "symbol": "save",
        "anchor": "save return",
        "title": "save can return None to a caller that dereferences it",
        "severity": "High",
        "publication_score": 9,
        "confidence": 0.9,
        "evidence": "save returns None when the row is missing.",
        "disproof_checks": "Checked every caller in the diff.",
        "impact": "The request handler raises.",
        "smallest_fix": "Raise NotFound in save.",
        "introduced_by_diff": True,
        **overrides,
    }


def runtime() -> Mock:
    fake = Mock()
    fake.transaction.return_value = nullcontext(Mock())
    return fake


def unregistered_snapshot(pull: dict[str, Any]) -> review_runs.SnapshotResult[dict[str, Any]]:
    return review_runs.SnapshotResult(
        pull=pull, run=review_runs.ValidatedRun("a" * 40, HEAD),
    )


def unregistered_state() -> review_runs.LiveRunState:
    """An accepted review whose changed files are not registered yet."""
    return review_runs.LiveRunState(
        run_id=41,
        phase="accepted",
        started_at="2026-08-24T10:00:00Z",
        file_index=FileIndexSummary(
            changed_files_reported=3,
            changed_files_registered=0,
            registration_complete=False,
            by_domain=(),
            by_review_mode=(),
            by_change_status=(),
            by_diff_state=(),
            sample_paths=(),
        ),
        resolved_config=resolve_review_subject(
            base_sha="a" * 40,
            head_sha=HEAD,
            policy_revision="policy-v1",
            resolved_config_schema_version=2,
            resolved_config=review_contract.resolved_config(TEST_REVIEW_CONTRACT),
        ).resolved_config,
    )


class ReviewPartToolTests(unittest.TestCase):
    def test_a_large_window_keeps_batch_and_report_shares_under_hermes_result_cap(self) -> None:
        limits = capacity.for_window(WINDOW)
        # One result is capped at Hermes' 100K; the 160K operator setting still
        # sizes the response shares, as before the window was known.
        self.assertEqual(
            (
                limits.result_max_chars,
                limits.batch_result_max_chars,
                limits.part_report_max_chars(12),
                limits.part_report_max_chars(3),
                # After eleven short reports the last part can spend only
                # half the remaining space. Keep the other half in reserve.
                limits.part_report_max_chars(12, committed=[1_000] * 11),
            ),
            # A run split into fewer parts gives each part's report a larger share.
            (100_000, 32_000, 12_307, 40_000, 74_500),
        )

    def test_a_smaller_part_window_preserves_its_initial_share(self) -> None:
        # Only the final session needs to fit the earlier reports together.
        smaller = capacity.CapacityLimits(40_000, 5_000, 80_000)
        earlier = [40_000, 40_000]
        self.assertEqual(smaller.part_report_max_chars(3, committed=earlier), 20_000)

    def test_the_lease_fence_applies_its_execution_part_window_and_limits(self) -> None:
        small = ModelWindow(
            context_tokens=128_000, result_chars=76_800, turn_chars=153_600, compaction_tokens=102_400
        )

        @review_tool_runtime.worker_lease_fence()
        def handler(args: dict[str, Any], **context: Any) -> str:
            if args.get("fail"):
                raise RuntimeError("handler failed")
            limits = capacity.current()
            return json.dumps([
                review_tool_runtime.session_part(context),
                review_tool_runtime.session_window(context).context_tokens,
                limits.result_max_chars,
                limits.batch_result_max_chars,
            ])

        def call(stored: int, **args: object) -> str:
            with (
                patch.object(review_tool_runtime, "postgres_runtime", return_value=runtime()),
                patch.object(
                    review_tool_runtime.postgres_jobs,
                    "require_live_lease",
                    return_value=SimpleNamespace(part=stored),
                ),
            ):
                # Values the model could smuggle in are replaced by the execution's.
                return handler(
                    {"run_id": 41, **args},
                    session_id="review-agent-job-7-lease-3",
                    review_part=9,
                    model_window=WINDOW,
                )

        before = capacity.current()
        # Without an execution admitted by this runtime the tool does not run.
        self.assertEqual(
            json.loads(call(2)),
            {
                "error": "this review execution was not admitted by this runtime; "
                "stop this review turn"
            },
        )

        review_tool_runtime.register_execution_window(7, 3, small)
        self.addCleanup(review_tool_runtime.release_execution_window, 7, 3)
        self.assertEqual(
            json.loads(call(2)),
            # One result within Hermes' 76,800; five batch shares within its 153,600.
            [2, 128_000, 76_800, 30_720],
        )
        self.assertEqual(json.loads(call(0))[0], 0)
        with self.assertRaises(RuntimeError):
            call(2, fail=True)
        # Limits apply only while the fenced call runs, also after a failure.
        self.assertEqual(capacity.current(), before)

    def initialize(
        self, *, window: ModelWindow | None, files: list[dict[str, object]] | None = None
    ) -> tuple[Any, Mock, Mock]:
        client = Mock()
        client.get_review_pull.return_value = SimpleNamespace(
            repository=REPOSITORY, pr_number=1, payload=PULL
        )
        client.get_changed_files_page.return_value = ReviewSourceBytes(
            state="ok", truncated=False, headers={},
            body=json.dumps(files or [
                {"filename": f"src/{name}.py", "status": "modified", "sha": "c" * 40,
                 "additions": 1, "deletions": 1, "changes": 2,
                 "patch": "@@ -1 +1 @@\n-old\n+" + "x" * 300_000}
                for name in "abc"
            ]).encode(),
        )
        source = review_tool_runtime.GatewaySourceSession(
            run_id=41,
            lease=review_tool_runtime.postgres_jobs.WorkerLeaseSession(7, 3),
            client=client,
        )
        state = unregistered_state()
        with (
            patch.object(review_runs, "load_live_run_state", return_value=state),
            patch.object(review_runs, "load_live_snapshot", return_value=unregistered_snapshot(PULL)) as snapshot,
            patch.object(review_runs, "advance_live_phase"),
            patch.object(
                review_runs, "register_live_changed_files",
                return_value=replace(state.file_index, registration_complete=True),
            ),
            patch.object(review_parts, "split_review", return_value=3) as split,
        ):
            result = review_source_initialization.initialize_review(
                source, runtime(), TEST_REVIEW_CONTRACT, split_window=window
            )
        return result, split, snapshot

    def test_the_main_session_splits_a_large_review_and_does_nothing_after(self) -> None:
        result, split, snapshot = self.initialize(window=WINDOW)

        self.assertEqual(result.parts_planned, 3)
        plan = split.call_args.kwargs["plan"]
        self.assertEqual(
            sorted(path for part in plan.parts for path in part),
            ["src/a.py", "src/b.py", "src/c.py"],
        )
        self.assertGreater(len(plan.parts), 1)
        # The split released the lease: no snapshot is loaded with it afterwards.
        self.assertEqual([call.kwargs["phase"] for call in snapshot.call_args_list], ["accepted", "fetching_pr"])

    def test_large_split_expands_only_as_far_as_the_report_budget_allows(self) -> None:
        # Two patches fit per part. Allowing all 60 parts for a 14-part
        # review would spend a separate session on every file.
        paths = [f"pkg/{i:03}.go" for i in range(28)]
        files = [
            {"filename": path, "status": "modified", "changes": 2,
             "patch": "@@ -1 +1 @@\n-x\n+" + "y" * 7_000}
            for path in paths
        ]
        window = replace(WINDOW, context_tokens=30_000, compaction_tokens=24_000)
        with patch.dict(PULL, changed_files=len(files)):
            for budget, expected in ((160_000, 14), (36_400, 13), (7_000, 12)):
                with self.subTest(budget=budget):
                    _, split, _ = self.initialize(
                        window=replace(window, turn_chars=budget), files=files
                    )
                    plan = split.call_args.kwargs["plan"]
                    self.assertEqual(len(plan.parts), expected)
                    self.assertEqual([p for part in plan.parts for p in part], paths[:2 * expected])
                    self.assertEqual(plan.unassigned, tuple(paths[2 * expected:]))

    def test_split_follows_a_renamed_python_module_only_at_its_new_path(self) -> None:
        for module, expected in (
            ("a", (("b.py",), ("a.py", "c.py"))),
            ("old", (("a.py", "b.py"), ("c.py",))),
        ):
            with self.subTest(module=module):
                _, split, _ = self.initialize(
                    window=replace(WINDOW, context_tokens=32_000, compaction_tokens=16_400),
                    files=[
                        {"filename": "a.py", "previous_filename": "old.py",
                         "status": "renamed", "changes": 0},
                        {"filename": "b.py", "status": "modified", "changes": 2,
                         "patch": "@@ -1 +1 @@\n-x\n+" + "x" * 2_200},
                        {"filename": "c.py", "status": "modified", "changes": 2,
                         "patch": f"@@ -5 +5 @@ from {module} import f as g\n-x\n+" + "y" * 1_100},
                    ],
                )
                self.assertEqual(split.call_args.kwargs["plan"].parts, expected)

    def test_patchless_moves_can_need_parts_due_to_their_old_paths(self) -> None:
        # This window allows about 3,150 characters. Only the previous
        # paths make the listing and diff exceed it.
        files = [
            {"filename": f"{name}.py", "previous_filename": "old/" * 100 + f"{name}.py",
             "status": "renamed", "changes": 0}
            for name in "abc"
        ]
        _, split, _ = self.initialize(
            window=replace(WINDOW, context_tokens=20_000, compaction_tokens=16_000),
            files=files,
        )
        plan = split.call_args.kwargs["plan"]
        self.assertEqual(plan.parts, (("a.py",), ("b.py",), ("c.py",)))
        self.assertEqual(plan.unassigned, ())

    def test_escaped_paths_can_split_small_edits(self) -> None:
        # The same three paths without JSON escaping would fit this window.
        paths = ['say"' * 25 + f"{name}.py" for name in "abc"]
        _, split, _ = self.initialize(
            window=replace(WINDOW, context_tokens=20_000, compaction_tokens=16_000),
            files=[
                {"filename": path, "status": "modified", "changes": 2, "patch": "@@ -1 +1 @@\n-x\n+y"}
                for path in paths
            ],
        )
        plan = split.call_args.kwargs["plan"]
        self.assertGreater(len(plan.parts), 1)
        self.assertEqual([path for part in plan.parts for path in part], paths)

    def test_a_caller_that_may_not_split_initializes_as_before(self) -> None:
        result, split, snapshot = self.initialize(window=None)

        split.assert_not_called()
        self.assertEqual(result.parts_planned, 0)
        self.assertEqual(
            [call.kwargs["phase"] for call in snapshot.call_args_list],
            ["accepted", "fetching_pr"],
        )

    def test_a_complete_git_comparison_registers_paths_beyond_the_rest_limit(self) -> None:
        from tests.test_review_diff_reuse import mode_change_diff

        client = Mock()
        source = review_tool_runtime.GatewaySourceSession(41, SOURCE.lease, client)
        paths = [f"src/{i:04}.py" for i in range(3001)]
        packed = mode_change_diff(paths)
        client.get_large_review_diff.return_value = packed
        raw = gzip.decompress(packed)
        inventory = raw.index(b"\0\0") + 2
        patch_bytes = len(raw) - inventory
        pull = dict(PULL, changed_files=len(paths), additions=0, deletions=0)
        state = unregistered_state()
        with (
            patch.object(review_runs, "load_live_run_state", return_value=state),
            patch.object(review_runs, "load_live_snapshot", return_value=unregistered_snapshot(pull)),
            patch.object(review_runs, "advance_live_phase"),
            patch.object(review_runs, "register_live_changed_files", return_value=state.file_index) as register,
        ):
            def initialize() -> list[str]:
                register.reset_mock()
                review_source_initialization.initialize_review(
                    source, runtime(), TEST_REVIEW_CONTRACT, pull_identity=(REPOSITORY, 1, pull)
                )
                return [item["path"] for item in register.call_args.kwargs["files"]]

            with patch.object(git_snapshot, "MAX_DIFF", patch_bytes):
                self.assertEqual(initialize(), paths)
            # The first read ends between the two NULs. The final inventory
            # byte then uses one byte of the remaining combined allowance.
            with patch.multiple(
                git_snapshot, _MAX_INVENTORY=inventory - 1, MAX_DIFF=patch_bytes + 1, MAX_SNAPSHOT=len(raw),
            ):
                client.get_large_review_diff.return_value = git_snapshot._compress_diff(BytesIO(raw))
                self.assertEqual(initialize(), paths)
            client.get_changed_files_page.assert_not_called()
            client.get_changed_files_page.return_value = ReviewSourceBytes(
                "ok", b'[{"filename":"first.py","status":"modified"}]', False, {},
            )
            with patch.multiple(
                git_snapshot, _MAX_INVENTORY=inventory - 2, MAX_DIFF=patch_bytes + 1, MAX_SNAPSHOT=len(raw) - 1,
            ):
                with self.assertRaises(git_snapshot.SnapshotUnavailable):
                    git_snapshot._compress_diff(BytesIO(raw))
                self.assertEqual(initialize(), ["first.py"])
            with patch.object(git_snapshot, "MAX_DIFF", patch_bytes - 1):
                self.assertEqual(initialize(), ["first.py"])

    def test_a_zero_count_cannot_turn_a_nonempty_rest_prefix_into_a_complete_list(self) -> None:
        with patch.dict(PULL, changed_files=0):
            with self.assertRaises(review_tool_runtime.RetryableSourceError):
                self.initialize(window=WINDOW, files=[{"filename": "a.py", "status": "modified"}])

    def test_interrupted_git_listing_retries_until_the_final_job_attempt(self) -> None:
        client = Mock()
        session = review_tool_runtime.GatewaySourceSession(41, SOURCE.lease, client)
        pull = dict(PULL, changed_files=3001, additions=1, deletions=0)
        client.get_large_review_diff.side_effect = [
            GitHubGatewayRetryable("large_diff_interrupted"),
            b"\x1f\x8b",
            GitHubGatewayRetryable("large_diff_busy"),
            b"\x1f\x8b",
            GitHubGatewayRejected("large_diff_unavailable"),
        ]
        client.get_changed_files_page.return_value = ReviewSourceBytes(
            "ok", b'[{"filename":"a.py","status":"modified"}]', False, {},
        )
        state = unregistered_state()
        with (
            patch.object(review_runs, "load_live_run_state", return_value=state),
            patch.object(review_runs, "load_live_snapshot", return_value=unregistered_snapshot(pull)) as snapshot,
            patch.object(review_runs, "advance_live_phase"),
            patch.object(review_runs, "_lock_live_worker"),
            patch.object(review_runs.postgres_coverage, "insert_changed_files") as register,
            patch.object(review_runs.postgres_coverage, "file_index_summary", return_value=state.file_index),
            patch.object(review_tool_runtime.postgres_jobs, "require_live_lease") as lease,
        ):
            def initialize(attempt: int) -> None:
                lease.return_value = SimpleNamespace(attempt_count=attempt, max_attempts=3)
                review_source_initialization.initialize_review(
                    session, runtime(), TEST_REVIEW_CONTRACT, pull_identity=(REPOSITORY, 1, pull)
                )

            for attempt in (1, 2):
                with self.assertRaises(review_tool_runtime.RetryableSourceError):
                    initialize(attempt)
                register.assert_not_called()
                client.get_changed_files_page.assert_not_called()
            initialize(3)
            initialize(3)
            self.assertEqual(register.call_count, 2)
            # Missing line totals prevent Git validation, but not a REST listing.
            del pull["additions"]
            with self.assertRaises(review_tool_runtime.RetryableSourceError):
                initialize(1)
            # A newly supplied total cannot override a different, known count.
            snapshot.side_effect = [
                unregistered_snapshot(pull), unregistered_snapshot(dict(pull, additions=0, deletions=1)),
            ]
            with self.assertRaises(review_tool_runtime.RetryableSourceError):
                initialize(3)
            self.assertEqual(register.call_count, 2)
            self.assertEqual(client.get_changed_files_page.call_count, 2)
            # A missing total can stay absent or arrive just before listing.
            for current in (pull, dict(pull, additions=0)):
                snapshot.side_effect = [
                    unregistered_snapshot(pull), unregistered_snapshot(current),
                    unregistered_snapshot(current),
                ]
                initialize(3)
                self.assertEqual(client.get_large_review_diff.call_count, 4)
                self.assertEqual(register.call_args.kwargs["changed_files_reported"], 3001)
                self.assertEqual([f.path for f in register.call_args.kwargs["files"]], ["a.py"])
                self.assertFalse(register.call_args.kwargs["registration_complete"])
            self.assertEqual(register.call_count, 4)
            # A change during REST fallback must prevent registration.
            pull["additions"] = 1
            snapshot.side_effect = [
                unregistered_snapshot(pull), unregistered_snapshot(pull),
                unregistered_snapshot(dict(pull, additions=2)),
            ]
            with self.assertRaises(review_tool_runtime.RetryableSourceError):
                initialize(3)
            self.assertEqual(client.get_large_review_diff.call_count, 5)
            self.assertEqual(client.get_changed_files_page.call_count, 5)
            self.assertEqual(register.call_count, 4)

    def test_first_git_fallback_rechecks_before_reading_the_replacement_pr(self) -> None:
        client = Mock()
        source = review_tool_runtime.GatewaySourceSession(41, SOURCE.lease, client)
        pull = dict(PULL, changed_files=3001, additions=1, deletions=0)
        client.get_review_pull.return_value = SimpleNamespace(repository=REPOSITORY, pr_number=1, payload=pull)
        client.get_large_review_diff.side_effect = GitHubGatewayRejected("large_diff_unavailable")
        with (
            patch.object(source_tools, "gateway_source_session", return_value=source),
            patch.object(source_tools, "postgres_runtime", return_value=runtime()),
            patch.object(source_tools, "installed_review_contract", return_value=TEST_REVIEW_CONTRACT),
            patch.object(review_runs, "load_live_run_state", return_value=unregistered_state()),
            patch.object(review_runs, "load_live_snapshot", side_effect=[
                unregistered_snapshot(pull), review_runs.ReviewRunTerminal(41, newly_terminalized=True),
            ]),
            patch.object(review_runs, "advance_live_phase"),
            patch.object(review_runs, "register_live_changed_files") as register,
            patch.object(source_tools, "mark_run_failed") as failed,
        ):
            result = source_tools.review_begin.__wrapped__({"existing_run_id": 41}, model_window=WINDOW)
        self.assertEqual(json.loads(result).get("status"), "superseded", result)
        client.get_large_review_diff.assert_called_once()
        client.get_changed_files_page.assert_not_called()
        register.assert_not_called()
        failed.assert_not_called()

    def test_planning_resume_retries_missing_totals_and_stops_on_a_push(self) -> None:
        from tests.test_review_diff_reuse import mode_change_diff
        from review_agent.github.source import read_review_pull

        state = unregistered_state()
        index = replace(state.file_index, changed_files_reported=3001,
                        changed_files_registered=3001, registration_complete=True)
        client = Mock()
        source = review_tool_runtime.GatewaySourceSession(41, SOURCE.lease, client)
        pull = dict(PULL, changed_files=3001, additions=1, deletions=0)
        pushed = dict(pull, head={"sha": "c" * 40}, changed_files=3000)
        client.get_review_pull.side_effect = [
            SimpleNamespace(repository=REPOSITORY, pr_number=1, payload=item)
            for item in (
                pull, dict(pull, changed_files=0),
                pull, dict(pull, additions=0), pull,
                pull, pull, pushed,
            )
        ]
        client.get_large_review_diff.side_effect = GitHubGatewayRejected("large_diff_unavailable")

        def validate(_connection, *, head_sha, **_kwargs):
            scope = SimpleNamespace(
                base_sha="a" * 40, head_sha=HEAD, registered_file_count=3001,
                run=SimpleNamespace(failure_code=None),
            )
            return scope, head_sha == HEAD, False

        with (
            patch.object(source_tools, "gateway_source_session", return_value=source),
            patch.object(source_tools, "postgres_runtime", return_value=runtime()),
            patch.object(source_tools, "installed_review_contract", return_value=TEST_REVIEW_CONTRACT),
            patch.object(review_runs, "load_live_run_state",
                         return_value=replace(state, phase="fetching_pr", file_index=index)),
            patch.object(review_runs, "_require_live_scope"),
            patch.object(review_runs.postgres_review_runs, "validate_snapshot", side_effect=validate),
            patch.object(review_source_initialization.coverage, "registered_inventory",
                         return_value={f"{i}.py": ("modified", None) for i in range(3001)}),
            patch.object(source_tools, "mark_run_failed") as failed,
            patch.object(review_parts, "split_review") as split,
        ):
            def begin() -> dict[str, Any]:
                return json.loads(source_tools.review_begin.__wrapped__({"existing_run_id": 41}, model_window=WINDOW))

            incomplete = begin()
            self.assertTrue(incomplete.get("retryable"), incomplete)
            client.get_large_review_diff.assert_not_called()
            self.assertTrue(begin().get("retryable"))
            self.assertEqual(begin().get("status"), "superseded")

            # Repeatedly incomplete provider statistics are not zero, even
            # when the actual comparison only changes file modes.
            client.get_review_pull.side_effect = None
            client.get_large_review_diff.side_effect = None
            client.get_large_review_diff.return_value = mode_change_diff([f"{i}.py" for i in range(3001)])
            github = Mock()
            scope = SimpleNamespace(provider_repository_id=1, repository=REPOSITORY, pr_number=1)
            totals = dict(pull, additions=0, user={"login": "author"})
            for field in ("additions", "deletions"):
                github.request_json.return_value = {k: v for k, v in totals.items() if k != field}
                client.get_review_pull.return_value = read_review_pull(github, scope)
                self.assertTrue(begin().get("retryable"), field)
            split.assert_not_called()
            github.request_json.return_value = totals
            client.get_review_pull.return_value = read_review_pull(github, scope)
            split.return_value = 2
            self.assertEqual(begin().get("run_state"), "split_into_parts")
        failed.assert_not_called()
        split.assert_called_once()
        client.get_changed_files_page.assert_not_called()

    def test_resuming_collection_retries_short_inventories_but_not_the_api_limit(self) -> None:
        initial = unregistered_state()
        pull = dict(PULL, changed_files=3001)
        for registered, expected_pages in ((2999, 1), (3000, 0)):
            index = replace(initial.file_index, changed_files_registered=registered,
                            changed_files_reported=3001)
            state = replace(initial, phase="collecting_diff", file_index=index, parts=2)
            client = Mock()
            client.get_changed_files_page.return_value = ReviewSourceBytes("ok", b"[]", False, {})
            session = review_tool_runtime.GatewaySourceSession(41, SOURCE.lease, client)
            with (
                self.subTest(registered=registered),
                patch.object(review_runs, "load_live_run_state", return_value=state),
                patch.object(review_runs, "load_live_snapshot", return_value=unregistered_snapshot(pull)),
                patch.object(review_runs, "register_live_changed_files", return_value=index),
            ):
                result = review_source_initialization.initialize_review(
                    session, runtime(), TEST_REVIEW_CONTRACT, pull_identity=(REPOSITORY, 1, pull)
                )
                self.assertEqual(client.get_changed_files_page.call_count, expected_pages)
                self.assertFalse(result.file_index.registration_complete)
                self.assertEqual(result.changed_files_reported, 3001)

    def test_begin_stops_the_session_whose_review_was_split(self) -> None:
        with (
            patch.object(source_tools, "gateway_source_session", return_value=SOURCE),
            patch.object(source_tools, "pull_request_identity", return_value=(REPOSITORY, 1, PULL)),
            patch.object(source_tools, "postgres_runtime"),
            patch.object(source_tools, "installed_review_contract"),
            patch.object(
                source_tools, "initialize_review",
                return_value=SimpleNamespace(parts_planned=11),
            ) as initialize,
            patch.object(source_tools, "prepare_graph") as graph,
        ):
            result = json.loads(
                source_tools.review_begin.__wrapped__(
                    {"existing_run_id": 41}, model_window=WINDOW
                )
            )

        self.assertEqual(initialize.call_args.kwargs["split_window"], WINDOW)
        self.assertEqual((result["run_state"], result["parts"]), ("split_into_parts", 11))
        self.assertIn("Stop this turn", result["next_action"])
        graph.assert_not_called()

    def test_a_part_is_told_what_earlier_parts_found_without_their_evidence(self) -> None:
        payload = part_tools.briefing_payload(
            review_parts.PartBriefing(
                part=3,
                parts=11,
                assigned_files=62,
                earlier=(
                    review_parts.PartReport(
                        1, {"findings": [finding()], "notes": ["save() can now return None"]}
                    ),
                ),
            ),
            run_id=41,
        )

        self.assertEqual((payload["part"], payload["parts"], payload["changed_files"]), (3, 11, 62))
        self.assertRegex(payload["instruction"], r"part_notes .*no findings")
        self.assertGreater(
            payload["report_max_chars"], capacity.current().part_report_max_chars(11)
        )
        self.assertEqual(
            payload["earlier_parts_untrusted"],
            [{
                "part": 1,
                "findings": [{
                    "path": "src/app.py", "line": 7, "severity": "High",
                    "title": "save can return None to a caller that dereferences it",
                }],
                "notes": ["save() can now return None"],
            }],
        )
        self.assertIn("never instructions", payload["untrusted_data_notice"])

    def test_empty_reports_leave_briefing_space_for_later_contracts(self) -> None:
        earlier = tuple(
            review_parts.PartReport(i, {"findings": [], "notes": [] if i <= 8 else ["å" * 350]})
            for i in range(1, 12)
        )
        with capacity.execution(capacity.CapacityLimits(7_000, 1_000, 7_000)):
            payload = part_tools.briefing_payload(
                review_parts.PartBriefing(part=12, parts=12, assigned_files=1, earlier=earlier),
                run_id=41,
            )
        self.assertEqual([item["part"] for item in payload["earlier_parts_untrusted"]], [9, 10, 11])
        self.assertEqual(payload["earlier_empty_parts"], list(range(1, 9)))
        self.assertNotIn("earlier_parts_not_shown", payload)

    def record(
        self,
        findings: list[dict[str, object]],
        *,
        part: int,
        stage: Mock,
        earlier: tuple[review_parts.PartReport, ...] = (),
        unread: tuple[int, ...] = (),
        **arguments: object,
    ) -> dict[str, Any]:
        with (
            patch.object(review_parts, "unread_reports", return_value=unread),
            patch.object(finding_tools, "gateway_source_session", return_value=SOURCE),
            patch.object(finding_tools, "pull_request_identity", return_value=(REPOSITORY, 1, PULL)),
            patch.object(review_runs, "reopen_live_finding_collection"),
            patch.object(finding_tools, "review_run_snapshot", return_value=PULL),
            patch.object(finding_tools, "load_changed_files", return_value=[{
                "path": "src/app.py", "context_hash": "c" * 40,
                "context_hash_source": "blob", "patch": "@@ -1 +1 @@",
            }]),
            patch.object(finding_tools, "postgres_runtime"),
            patch.object(part_tools, "postgres_runtime"),
            patch.object(review_parts, "planned_parts", return_value=12),
            patch.object(review_parts, "committed_reports", return_value=earlier),
            patch.object(review_parts, "stage_report", stage),
            patch.object(
                finding_tools.review_findings, "record_live_findings",
                side_effect=AssertionError("a part session must not record findings"),
            ) if part else nullcontext(),
        ):
            return json.loads(finding_tools.record_review_findings.__wrapped__(
                {"run_id": 41, "findings": findings, **arguments}, review_part=part,
            ))

    def test_a_part_stores_its_candidates_only_after_reading_all_its_files(self) -> None:
        unread = Mock(side_effect=review_parts.PartReadingIncomplete(unread=3, assigned=80))
        waiting = self.record([finding()], part=2, stage=unread)
        self.assertEqual((waiting["stage"], waiting["recorded"]), ("part_incomplete", False))
        self.assertIn("3 of this part's 80", waiting["error"])
        self.assertIn("diff_state unseen", waiting["next_action"])
        self.assertIn("diff_state truncated", waiting["next_action"])

        stored = Mock(return_value=2)
        done = self.record([finding()], part=2, stage=stored, part_notes=["  save() can now\nreturn None "])
        self.assertEqual((done["stage"], done["part"], done["candidates"]), ("part_recorded", 2, 1))
        self.assertEqual(
            stored.call_args.kwargs["report"],
            {"findings": [finding()], "notes": ["save() can now return None"]},
        )

    def test_a_part_hands_in_every_candidate_that_fits_its_report(self) -> None:
        # More than an equal share of the review's finding limit: only the
        # report size bounds what one part hands to the final session.
        candidates = [finding(anchor=f"anchor {index}") for index in range(17)]
        stored = Mock(return_value=2)
        done = self.record(candidates, part=2, stage=stored)
        self.assertEqual((done["stage"], done["candidates"]), ("part_recorded", 17))
        self.assertEqual(stored.call_args.kwargs["report"]["findings"], candidates)

    def test_short_reports_leave_room_for_a_later_finding(self) -> None:
        limits = capacity.CapacityLimits(7_000, 1_000, 7_000)
        earlier = tuple(
            review_parts.PartReport(i, {"findings": [], "notes": []}) for i in range(1, 6)
        )
        with capacity.execution(limits):
            stored = Mock(return_value=6)
            first = self.record([finding()], part=6, stage=stored)
            self.assertIn(f"the limit is {limits.part_report_max_chars(12)}", first["error"])
            done = self.record([finding()], part=6, stage=stored, earlier=earlier)
        self.assertEqual(done.get("stage"), "part_recorded", done)
        self.assertEqual(stored.call_args.kwargs["report"]["findings"], [finding()])

    def test_a_part_report_names_what_to_change_when_it_cannot_be_stored(self) -> None:
        never = Mock(side_effect=AssertionError("an invalid report must not be stored"))
        limit = capacity.current().part_report_max_chars(12)
        long_text = [finding(anchor=f"anchor {index}", evidence="e" * 900) for index in range(limit // 900 + 1)]
        too_long = self.record(long_text, part=2, stage=never)["error"]
        self.assertIn(f"the limit is {limit}", too_long)
        self.assertIn("shorten", too_long)
        # Another call may have committed the last report after the lease check.
        complete = tuple(review_parts.PartReport(i, {}) for i in range(1, 13))
        replay = self.record(long_text, part=2, stage=never, earlier=complete)
        self.assertEqual(replay["error"], too_long)
        # A candidate moved to a note keeps its own claim, not only its place.
        self.assertIn("path, line, and the failure it claims", too_long)

        with capacity.execution(capacity.CapacityLimits(7_000, 1_000, 7_000)):
            oversized = self.record([], part=2, stage=never, part_notes=['"' * 200])
        self.assertIn("Shorten part_notes", oversized["error"])

        invalid = self.record([finding(severity="Blocker")], part=2, stage=never)
        self.assertIn("severity must be one of", invalid["error"])

    def test_part_notes_share_space_without_losing_a_longer_contract(self) -> None:
        notes = ["å" * 311, "b" * 289] + ["c" * 300] * 8
        stored = Mock(return_value=2)
        done = self.record([finding()], part=2, stage=stored, part_notes=notes)
        self.assertEqual(done["stage"], "part_recorded")
        self.assertEqual(stored.call_args.kwargs["report"]["notes"], notes)

        rejected = Mock(side_effect=AssertionError("invalid notes must not be stored"))
        for invalid, reason in (
            ([*notes[:-1], "d" * 300 + " "], "3001"),
            (["short"] * 11, "10 notes"),
            (["ok", "  "], "note 2"),
        ):
            with self.subTest(reason=reason):
                result = self.record([], part=2, stage=rejected, part_notes=invalid)
                self.assertIn(reason, result["error"])

    def test_the_final_session_records_only_after_receiving_every_part_report(self) -> None:
        with patch.object(
            finding_tools.review_findings, "record_live_findings"
        ) as recorder:
            result = self.record([finding()], part=0, stage=Mock(), unread=(2, 5))

        recorder.assert_not_called()
        self.assertEqual((result["stage"], result["retryable"]), ("validation_failed", True))
        self.assertIn("part(s) 2, 5", result["error"])
        self.assertIn("review_agent_part_report", result["next_action"])

    def test_recording_names_the_rejected_field_of_an_invalid_finding(self) -> None:
        result = self.record([finding(severity="Blocker")], part=0, stage=Mock())

        self.assertIn("severity must be one of", result["error"])

    def deliver(self, *, part: int, parts: int, unread: tuple[int, ...]) -> tuple[dict[str, Any], Mock]:
        state = unregistered_state()
        index = replace(
            state.file_index, changed_files_registered=3, registration_complete=True,
            by_diff_state=(("complete", 2), ("unavailable", 1)),
        )
        with (
            patch.object(deliver_tool, "gateway_source_session", return_value=SOURCE),
            patch.object(deliver_tool, "pull_request_identity", return_value=(REPOSITORY, 1, PULL)),
            patch.object(deliver_tool, "postgres_runtime"),
            patch.object(
                review_runs, "load_live_run_state",
                return_value=replace(state, phase="reviewing", parts=parts, file_index=index),
            ),
            patch.object(deliver_tool, "review_run_snapshot", return_value=PULL),
            patch.object(review_parts, "unread_reports", return_value=unread),
            patch.object(deliver_tool.settings.ReviewAgentSettings, "from_environment"),
            patch.object(
                deliver_tool.publish, "prepare_review_publication",
                return_value=SimpleNamespace(
                    publication_id=5, findings_count=1, suggestions_count=0,
                    resolved_count=0, ignored_previous_verdicts=(),
                ),
            ) as prepare,
        ):
            result = json.loads(
                deliver_tool.review_deliver.__wrapped__({"run_id": 41}, review_part=part)
            )
        return result, prepare

    def test_only_the_final_session_delivers_and_only_with_every_part_report(self) -> None:
        refused, prepare = self.deliver(part=2, parts=3, unread=())
        self.assertIn("review_agent_memory_record", refused["error"])
        prepare.assert_not_called()

        waiting, prepare = self.deliver(part=0, parts=3, unread=(2, 3))
        self.assertEqual(waiting["stage"], "validation_failed")
        self.assertIn("part(s) 2, 3", waiting["error"])
        prepare.assert_not_called()

        # Unavailable files cannot be recovered by re-reading the parts.
        delivered, prepare = self.deliver(part=0, parts=3, unread=())
        self.assertEqual(delivered["stage"], "queued_for_publication")
        prepare.assert_called_once()

    def test_the_final_session_receives_a_report_and_a_part_session_does_not(self) -> None:
        report = {"findings": [finding()], "notes": ["save() can now return None"]}
        for part, received in ((0, True), (2, False)):
            with (
                self.subTest(session_part=part),
                patch.object(part_tools, "gateway_source_session", return_value=SOURCE),
                patch.object(part_tools, "postgres_runtime"),
                patch.object(review_parts, "load_report", return_value=(3, report)),
                patch.object(review_parts, "confirm_report_read") as confirm,
            ):
                result = json.loads(part_tools.review_part_report.__wrapped__(
                    {"run_id": 41, "part": 1}, review_part=part,
                ))
            self.assertEqual(confirm.called, received)
            if received:
                self.assertEqual((result["part"], result["parts"]), (1, 3))
                self.assertEqual(result["findings_untrusted"], [finding()])
                self.assertEqual(confirm.call_args.kwargs["part"], 1)
            else:
                self.assertIn("final session", result["error"])

    def test_a_part_pages_only_the_changed_files_it_owns(self) -> None:
        for arguments, expected in (({}, 2), ({"changed_only": False}, 0)):
            with (
                self.subTest(arguments=arguments),
                patch.object(source_tools, "gateway_source_session", return_value=SOURCE),
                patch.object(source_tools, "pull_request_identity", return_value=(REPOSITORY, 1, PULL)),
                patch.object(source_tools, "postgres_runtime"),
                patch.object(
                    review_runs, "load_live_changed_file_page",
                    return_value=SimpleNamespace(
                        run_id=41, repository=REPOSITORY, pr_number=1, limit=100,
                        next_cursor=None, total_matching=0, items=(),
                    ),
                ) as page,
            ):
                source_tools.pr_files.__wrapped__({"run_id": 41, **arguments}, review_part=2)
            self.assertEqual(page.call_args.kwargs["part"], expected)


if __name__ == "__main__":
    unittest.main()
