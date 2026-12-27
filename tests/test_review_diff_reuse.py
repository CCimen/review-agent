from __future__ import annotations

import hashlib
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import sys
from threading import Barrier, Event
from types import SimpleNamespace
from typing import NotRequired, TypedDict
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from review_agent.domain.model_execution import ModelWindow
from review_agent.github.gateway import (
    GitHubGatewayRejected,
    GitHubGatewayRetryable,
)
from review_agent.github.source import ReviewFilePatch, ReviewPullSource, ReviewSourceBytes
from review_agent.postgres import coverage, jobs, parts
from review_agent.review import diff_cache, tool_runtime
from review_agent.tools import source as tools


DiffResponse = dict[str, str | int | bool | list[str] | None]
GitResult = diff_cache.DiffSnapshot | diff_cache.GitReadFailure | None


class GitHubFile(TypedDict):
    filename: str
    status: str
    additions: int
    deletions: int
    changes: int
    sha: NotRequired[str]
    patch: NotRequired[str]


def response_text(result: DiffResponse, field: str = "diff") -> str:
    value = result.get(field)
    assert isinstance(value, str), result
    return value


def mode_change_diff(
    paths: list[str], *, rename: tuple[str, str] | None = None, edit: tuple[str, str, str] | None = None,
) -> bytes:
    oid = "1" * 40
    raw = "".join(f":100644 100755 {oid} {oid} M\0{path}\0" for path in paths)
    stats = "".join(f"0\t0\t{path}\0" for path in paths)
    blocks = "".join(
        f"diff --git a/{path} b/{path}\nold mode 100644\nnew mode 100755\n" for path in paths
    )
    if rename is not None:
        old, new = rename
        raw += f":100644 100644 {oid} {oid} R100\0{old}\0{new}\0"
        stats += f"0\t0\t\0{old}\0{new}\0"
        blocks += f"diff --git a/{old} b/{new}\nsimilarity index 100%\nrename from {old}\nrename to {new}\n"
    if edit is not None:
        path, before, after = edit
        updated = "2" * 40
        raw += f":100644 100644 {oid} {updated} M\0{path}\0"
        stats += f"1\t1\t{path}\0"
        blocks += (
            f"diff --git a/{path} b/{path}\nindex {oid}..{updated} 100644\n"
            f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-{before}\n+{after}\n"
        )
    return gzip.compress((raw + stats + "\0" + blocks).encode())


class ReviewDiffReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache()))
        # Enter through the worker lease fence. The job owns the part and the
        # execution window supplies the response budget for each tool call.
        self.lease = jobs.WorkerLeaseSession(job_id=7, lease_generation=3)
        self.require_lease = self.enterContext(patch.object(jobs, "require_live_lease"))
        self.require_lease.return_value.part = 0
        self.window = self.enterContext(patch.object(tool_runtime, "execution_window"))
        self.window.return_value = ModelWindow(500_000, 100_000, 200_000, 400_000)
        runtime = self.enterContext(patch.object(tool_runtime, "postgres_runtime"))
        self.enterContext(patch.object(tools, "postgres_runtime", runtime))
        self.enterContext(patch.object(tool_runtime.settings.ReviewAgentSettings, "from_environment"))
        self.client = self.enterContext(
            patch.object(tool_runtime, "ReviewGitHubGatewayClient", autospec=True)
        ).return_value
        self.pull = {"changed_files": 3, "base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}
        self.client.get_review_pull.return_value = ReviewPullSource("example/project", 1, self.pull)
        self.client.get_review_diff.return_value = ReviewSourceBytes("diff_unavailable", b"", False, {})
        self.default_patch = "@@ -0,0 +1 @@\n+" + "å" * 2200
        self.use_files({name: self.default_patch for name in ("a.py", "b.py", "c.py")})
        self.pages: list[int] = []
        self.client.get_changed_files_page.side_effect = self.changed_files_page
        self.snapshot = self.enterContext(patch.object(tools, "review_run_snapshot", return_value=self.pull))
        self.record = self.enterContext(patch.object(tools.review_runs, "record_live_diff_result"))

    def set_budget(self, chars: int) -> None:
        self.window.return_value = ModelWindow(
            context_tokens=128_000, result_chars=chars, turn_chars=chars, compaction_tokens=102_400,
        )

    def use_files(self, patches: dict[str, str | None]) -> None:
        self.files: list[GitHubFile] = []
        for name, patch_text in patches.items():
            entry: GitHubFile = {
                "filename": name, "status": "added", "additions": 1, "deletions": 0, "changes": 1,
            }
            if patch_text is not None:
                entry["patch"] = patch_text
            self.files.append(entry)
        self.pull["changed_files"] = len(self.files)

    def changed_files_page(self, *, page: int, per_page: int, **_kwargs: int) -> ReviewSourceBytes:
        self.pages.append(page)
        start = (page - 1) * per_page
        body = json.dumps(self.files[start:start + per_page]).encode()
        return ReviewSourceBytes("ok", body, False, {})

    def raw_diff(self, lease: jobs.WorkerLeaseSession | None = None, /, **args: object) -> str:
        return tools.pr_diff({"run_id": 91, **args}, session_id=(lease or self.lease).encode())

    def read(self, path: str, start: int = 0) -> DiffResponse:
        return json.loads(self.raw_diff(path=path, max_chars=1000, start_char=start))

    def read_batch(
        self, paths: list[str], *, lease: jobs.WorkerLeaseSession | None = None, **extra: object,
    ) -> DiffResponse:
        return json.loads(self.raw_diff(lease, paths=paths, **extra))

    def test_reuses_patches_and_continuations_but_checks_each_request(self) -> None:
        pages = [self.read("a.py", offset) for offset in (0, 1000, 2000)]
        self.read("b.py")
        self.read("c.py")
        self.assertTrue(all("error" not in page for page in pages))
        expected = "diff --git a/a.py b/a.py\n--- /dev/null\n+++ b/a.py\n" + self.default_patch + "\n"
        self.assertEqual("".join(response_text(page) for page in pages), expected)
        self.assertEqual(self.client.get_review_diff.call_count, 1)
        self.assertEqual(self.client.get_changed_files_page.call_count, 1)
        self.assertEqual(self.require_lease.call_count, 5)
        self.assertEqual(self.client.get_review_pull.call_count, 5)
        self.assertEqual(self.record.call_count, 5)
        evidence = [call.args[2].page for call in self.record.call_args_list[:3]]
        self.assertEqual(len({page.content_sha256 for page in evidence}), 1)
        self.assertEqual([(page.start_char, page.end_char) for page in evidence], [(0, 1000), (1000, 2000), (2000, len(expected))])

    def patchless(self) -> None:
        """GitHub omits the patch of a large added a.py and a large modified b.py."""
        del self.files[0]["patch"]
        self.files[0]["sha"] = "c" * 40
        del self.files[1]["patch"]
        self.files[1].update(status="modified", sha="d" * 40)

    def test_a_large_added_file_gets_a_built_patch_after_a_transient_failure(self) -> None:
        self.patchless()
        self.client.get_added_file_patch.side_effect = [
            GitHubGatewayRetryable("github_read_unavailable"),
            ReviewFilePatch(state="ok", patch="@@ -0,0 +1 @@\n+built"),
        ]
        first = self.read("a.py")
        # A temporary failure asks for a retry and records nothing as unavailable.
        self.assertTrue(first["retryable"])
        self.record.assert_not_called()
        second = self.read("a.py")
        self.assertEqual(
            second["diff"], "diff --git a/a.py b/a.py\n--- /dev/null\n+++ b/a.py\n@@ -0,0 +1 @@\n+built\n"
        )
        # The modified file is never asked for and stays unavailable.
        self.assertEqual(
            [call.kwargs["path"] for call in self.client.get_added_file_patch.call_args_list],
            ["a.py", "a.py"],
        )
        self.assertEqual(self.client.get_added_file_patch.call_args.kwargs["blob_sha"], "c" * 40)
        self.assertEqual(self.read("b.py")["unavailable_paths"], ["b.py"])

    def test_a_lost_lease_while_building_a_patch_stops_the_turn(self) -> None:
        self.patchless()
        self.client.get_added_file_patch.side_effect = GitHubGatewayRejected("review_job_lease_lost")
        self.assertIn("stop this review turn", response_text(self.read("a.py"), "error"))
        self.record.assert_not_called()

    def test_patchless_additions_wait_for_the_requested_path_and_reuse_its_pages(self) -> None:
        paths = [f"file{i}.py" for i in range(6)]
        self.use_files({**dict.fromkeys(paths), "ready.py": "@@ -0,0 +1 @@\n+ready"})
        for i, entry in enumerate(self.files):
            entry["sha"] = f"{i:040x}"
        self.client.get_added_file_patch.return_value = ReviewFilePatch(
            state="ok", patch="@@ -0,0 +1 @@\n+" + "x" * 1400
        )

        overview = self.read("")
        self.assertEqual(overview["diff_source"], "per_file_patch")
        self.assertTrue(overview["more_paths_available"])
        self.assertEqual(self.record.call_args.args[2].unavailable_paths, ())
        batch = self.read_batch(["ready.py", *paths])
        self.assertEqual(batch["paths_returned"], ["ready.py"])
        self.assertEqual(batch["exact_path_required"], paths)
        self.assertEqual(self.record.call_args.args[2].unavailable_paths, ())
        self.client.get_added_file_patch.assert_not_called()

        first = self.read(paths[-1])
        rest = self.read(paths[-1], 1000)
        self.assertEqual(first["next_start_char"], 1000)
        self.assertIsNone(rest["next_start_char"])
        self.assertIn("x" * 1400, response_text(first) + response_text(rest))
        self.client.get_added_file_patch.assert_called_once_with(
            run_id=91, job_id=7, lease_generation=3, path=paths[-1], blob_sha=f"{5:040x}"
        )

    def test_escaped_name_and_text_continue_below_the_minimum_request_size(self) -> None:
        path = "\x01" * 200 + ".txt"
        patch_text = "@@ -0,0 +1 @@\n+" + "\x01" * 2200
        self.use_files({path: patch_text})
        expected = f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}\n{patch_text}\n"
        self.set_budget(7000)
        self.assertIn("alone with path", response_text(self.read_batch([path]), "error"))
        self.record.assert_not_called()
        text = ""
        while len(text) < len(expected):
            raw = self.raw_diff(path=path, max_chars=1000, start_char=len(text))
            self.assertLessEqual(len(raw), 7000)
            page: DiffResponse = json.loads(raw)
            self.assertTrue(page.get("diff"), page.get("error"))
            evidence = self.record.call_args.args[2].page
            self.assertEqual(evidence.start_char, len(text))
            text += response_text(page)
            self.assertEqual(evidence.end_char, len(text))
            self.assertEqual(page["next_start_char"], len(text) if len(text) < len(expected) else None)
        self.assertEqual(text, expected)
        self.client.get_changed_files_page.assert_called_once()

    def test_an_overview_over_the_session_result_budget_records_no_exposure(self) -> None:
        # Even the minimum 1,000-character page exceeds the session budget
        # once serialized with its metadata.
        self.set_budget(1_200)
        page = self.read("")
        self.assertIn("request a smaller page", response_text(page, "error"))
        self.record.assert_not_called()

    def test_truncated_rendering_and_missing_rendered_paths_keep_patch_fallback(self) -> None:
        for truncated in (False, True):
            with self.subTest(truncated=truncated), patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache()):
                self.client.reset_mock()
                self.client.get_review_diff.return_value = ReviewSourceBytes(
                    state="ok", truncated=truncated, headers={},
                    body=b"diff --git a/a.py b/a.py\n--- /dev/null\n+++ b/a.py\n@@ -0,0 +1 @@\n+rendered\n",
                )
                overview = self.read("")
                first = self.read("a.py")
                missing = self.read("b.py")
                again = self.read("a.py")
                self.assertEqual(first, again)
                self.assertEqual(overview["diff_source"], "per_file_patch" if truncated else "rendered")
                self.assertEqual(first["diff_source"], overview["diff_source"])
                self.assertEqual(missing["diff_source"], "per_file_patch")
                self.assertEqual(self.client.get_review_diff.call_count, 1)
                self.assertEqual(self.client.get_changed_files_page.call_count, 1)

    def test_revision_or_lease_changes_require_a_new_fill_and_access_is_always_checked(self) -> None:
        self.read("a.py")
        self.lease = replace(self.lease, lease_generation=4)
        self.read("a.py")
        self.pull["head"] = {"sha": "c" * 40}
        self.files[0]["patch"] = "@@ -0,0 +1 @@\n+new head"
        self.assertIn("+new head", response_text(self.read("a.py")))
        self.pull["base"] = {"sha": "d" * 40}
        self.read("a.py")
        self.assertEqual(self.client.get_review_diff.call_count, 4)
        self.assertEqual(self.client.get_changed_files_page.call_count, 4)
        self.assertEqual(
            self.require_lease.call_args.kwargs, {"job_id": 7, "review_run_id": 91, "lease_generation": 4},
        )
        self.require_lease.side_effect = jobs.ReviewJobLeaseLost(self.require_lease.return_value)
        self.assertEqual(
            self.read("a.py"), {"error": "review job lease is no longer current; stop this review turn"},
        )
        self.assertEqual(self.client.get_review_pull.call_count, 4)
        self.require_lease.side_effect = None
        self.client.get_review_pull.side_effect = GitHubGatewayRejected("repository_not_authorized")
        self.assertIn("repository access is no longer enabled", response_text(self.read("a.py"), "error"))
        self.assertEqual(self.record.call_count, 4)
        self.assertEqual(self.client.get_review_diff.call_count, 4)
        self.assertEqual(self.client.get_changed_files_page.call_count, 4)

    def test_parts_refetch_only_matching_rest_pages_and_never_share_text(self) -> None:
        self.files = [
            {"filename": f"src/{i:03}.go", "status": "modified", "sha": f"{i:040x}",
             "additions": 1, "deletions": 1, "changes": 2, "patch": f"@@ -1 +1 @@\n-x\n+{i}"}
            for i in range(201)
        ]
        self.pull.update(changed_files=201, additions=201, deletions=201)
        inventory = {item["filename"]: ("modified", None) for item in self.files}
        pages = self.pages

        def read(part: int, paths: list[str]) -> str:
            self.require_lease.return_value.part = part
            result = self.read_batch(paths, lease=replace(self.lease, job_id=part))
            self.assertEqual(result.get("paths_returned"), paths, result)
            return response_text(result)

        with (
            patch.object(coverage, "registered_inventory", return_value=inventory),
            patch.object(parts, "assigned_paths", return_value=("src/099.go", "src/126.go")),
        ):
            read(1, ["src/001.go"])
            self.assertEqual(pages, [1, 2, 3])
            pages.clear()
            read(2, ["src/099.go"])
            read(2, ["src/126.go"])
            self.assertEqual(pages, [1, 2])
            pages.clear()
            # A request outside the targeted pages must still see its file.
            read(2, ["src/200.go"])
            self.assertEqual(pages, [1, 2, 3])
            pages.clear()
            # Same names, status, counts and head blobs, different patch.
            self.files[124]["patch"] = "@@ -1 +1 @@\n-y\n+124"
            self.assertIn("-y\n+124", read(3, ["src/124.go"]))
            self.assertEqual(pages, [1, 2, 1, 2, 3])
            pages.clear()
            # A complete revalidated pass replaces the stale directory.
            self.assertIn("-y\n+124", read(4, ["src/124.go"]))
            self.assertEqual(pages, [1, 2])
            pages.clear()
            diff_cache.snapshots.release_run(91)
            read(5, ["src/200.go"])
            self.assertEqual(pages, [1, 2, 3])

    def test_slow_rest_fill_allows_an_independent_read_after_revalidation(self) -> None:
        self.pull.update(changed_files=101)
        key = tools.DiffSnapshotKey("example/project", 1, 91, 7, 3, "a" * 40, "b" * 40, 101)
        fill = diff_cache.snapshots.rest_fill(key)

        self.require_lease.return_value.part = 1
        with fill.lock, patch.object(tools.gateway_client, "REQUEST_TIMEOUT_SECONDS", 0):
            self.assertEqual(self.read_batch(["a.py"])["paths_returned"], ["a.py"])
            self.snapshot.side_effect = [self.pull, tools.SourceLeaseLost("lease lost")]
            self.assertEqual(self.read_batch(["a.py"]), {"error": "lease lost"})
            self.assertTrue(fill.lock.locked())
        self.client.get_changed_files_page.assert_called_once()
        self.record.assert_called_once()

    def test_concurrent_rest_readers_share_oversized_results_only_while_active(self) -> None:
        self.require_lease.return_value.part = 1
        self.use_files({f"{i}.py": self.default_patch for i in range(101)})
        inventory = {item["filename"]: ("added", None) for item in self.files}

        def read(path: str) -> None:
            result = self.read_batch([path])
            self.assertEqual(result["paths_returned"], [path])

        cache = diff_cache.ReviewDiffCache(max_bytes=1)
        key = tools.DiffSnapshotKey("example/project", 1, 91, 7, 3, "a" * 40, "b" * 40, 101)
        with (
            patch.object(diff_cache, "snapshots", cache),
            patch.object(coverage, "registered_inventory", return_value=inventory),
        ):
            # Hold the same reference that a waiting tool call has acquired.
            waiting = cache.rest_fill(key)
            read("0.py")
            read("100.py")
            self.assertEqual(self.client.get_changed_files_page.call_count, 2)
            del waiting
            read("0.py")
            self.assertEqual(self.client.get_changed_files_page.call_count, 4)

    def test_only_a_verified_git_inventory_can_share_blocks_across_parts(self) -> None:
        self.pull.update(changed_files=3001, additions=0, deletions=0)
        paths: dict[str, tuple[str, str | None]] = {
            f"src/{i:04}.py": ("modified", None) for i in range(1, 3001)
        }
        self.client.get_large_review_diff.return_value = mode_change_diff(list(paths), rename=("old.py", "src/0000.py"))
        paths["src/0000.py"] = ("renamed", "old.py")
        with patch.object(coverage, "registered_inventory", return_value=paths):
            self.require_lease.return_value.part = 1
            self.assertIn("new mode 100755", response_text(self.read("src/3000.py")))
            diff_cache.snapshots.release_lease(self.lease.job_id, self.lease.lease_generation)
            self.lease = replace(self.lease, job_id=8)
            self.require_lease.return_value.part = 2
            self.assertIn("rename from old.py", response_text(self.read("src/0000.py")))
            self.client.get_large_review_diff.assert_called_once()
            self.assertEqual(self.client.get_review_pull.call_count, 2)
            # On a cold restart, even a same-count substitution is fatal.
            paths["other.py"] = paths.pop("src/3000.py")
            with patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache()):
                mismatch = {"error": "could not restore the registered Git comparison"}
                self.assertEqual(self.read("src/0000.py"), mismatch)
                # The destination still matches, but the original path changed.
                paths["src/3000.py"] = paths.pop("other.py")
                paths["src/0000.py"] = ("renamed", "different.py")
                self.assertEqual(self.read("src/0000.py"), mismatch)
        self.assertEqual(self.record.call_count, 2)
        self.client.get_changed_files_page.assert_not_called()
        self.client.get_review_diff.assert_not_called()

    def parallel_git_reads(
        self, *, first_error: GitHubGatewayRejected | GitHubGatewayRetryable | None = None,
        expire_wait: bool = False, takeover_limit: datetime | None = None,
        additions: tuple[tuple[int, int | None], ...] = ((0, 0), (0, 0), (0, None)),
    ) -> tuple[DiffResponse, DiffResponse, DiffResponse, dict[int, list[bool]]]:
        self.pull.update(changed_files=3001, additions=0, deletions=0)
        paths = {f"{i}.py": ("modified", None) for i in range(3001)}
        packed = mode_change_diff(list(paths))
        started = Event()
        pending = Barrier(3, timeout=5)
        released = Event()
        takeover_done = Event()
        waiters = Barrier(2, timeout=5)
        part_by_job = {71: 1, 84: 2, 95: 3}
        checks: dict[int, list[bool]] = {part: [] for part in part_by_job.values()}

        # Hold the first download until both peers join or start their own fill.
        class JoiningFuture(Future[GitResult]):
            def result(self, timeout: float | None = None) -> GitResult:
                if not released.is_set():
                    pending.wait()
                    # Resume one peer only after the takeover left the cache.
                    if takeover_limit and waiters.wait() == 1:
                        assert takeover_done.wait(5)
                return super().result(0 if expire_wait else timeout)

        def download(**_kwargs: int) -> bytes:
            if not started.is_set():
                started.set()
                pending.wait()
                if expire_wait:
                    pending.wait()  # Keep the loader live until both waits expired.
                released.set()
                if first_error:
                    raise first_error
            elif not released.is_set():
                pending.wait()
            return packed

        def part_job(_connection: object, *, job_id: int, **_kwargs: int) -> SimpleNamespace:
            return SimpleNamespace(part=part_by_job[job_id])

        def validate(
            *, source: tool_runtime.GatewaySourceSession,
            observed_pull: dict[str, object] | None = None, **_kwargs: object,
        ) -> dict[str, object]:
            part = part_by_job[source.lease.job_id]
            checks[part].append(observed_pull is not None)
            if expire_wait and part != 1 and observed_pull is None:
                pending.wait()
            if takeover_limit and observed_pull is None:
                raise tools.RetryableSourceError(retry_at=takeover_limit)
            # Each part has its own initial and refreshed count. None loses the lease.
            initial, refreshed = additions[part - 1]
            count = initial if observed_pull is not None else refreshed
            if count is None:
                raise tools.SourceLeaseLost("lease lost")
            return dict(self.pull, additions=count)

        def read(job_id: int) -> DiffResponse:
            part = part_by_job[job_id]
            if part != 1:
                self.assertTrue(started.wait(5))
            lease = jobs.WorkerLeaseSession(job_id=job_id, lease_generation=1)
            result = self.read_batch([f"{part}.py"], lease=lease)
            if part != 1:
                takeover_done.set()
            return result

        self.client.get_large_review_diff.side_effect = download
        self.snapshot.side_effect = validate
        with (
            patch.object(coverage, "registered_inventory", return_value=paths),
            patch.object(jobs, "require_live_lease", side_effect=part_job),
            patch.object(diff_cache, "Future", JoiningFuture),
            ThreadPoolExecutor(max_workers=3) as pool,
        ):
            first, second, third = pool.map(read, part_by_job)
            return first, second, third, checks

    def test_parallel_git_parts_share_one_fill_but_revalidate_each_lease(self) -> None:
        with patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache(max_bytes=1)):
            first, second, lost, checks = self.parallel_git_reads()
        self.client.get_large_review_diff.assert_called_once()
        self.client.get_changed_files_page.assert_not_called()
        self.assertEqual(checks, {part: [True, False] for part in (1, 2, 3)})
        self.assertEqual(first["paths_returned"], ["1.py"])
        self.assertEqual(second["paths_returned"], ["2.py"])
        self.assertEqual(lost, {"error": "lease lost"})
        self.assertCountEqual(
            [(call.kwargs["part"], call.args[2].exposed_paths) for call in self.record.call_args_list],
            [(1, ("1.py",)), (2, ("2.py",))],
        )

    def test_a_live_part_takes_over_when_the_loader_loses_its_lease(self) -> None:
        first, second, lost, _ = self.parallel_git_reads(
            first_error=GitHubGatewayRejected("review_job_lease_lost")
        )
        self.assertIn("stop this review turn", response_text(first, "error"))
        self.assertEqual(second["paths_returned"], ["2.py"])
        self.assertEqual(lost, {"error": "lease lost"})
        self.assertEqual(self.client.get_large_review_diff.call_count, 2)
        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.kwargs["part"], 2)

    def test_a_transient_read_failure_is_local_to_its_caller(self) -> None:
        first, second, lost, _ = self.parallel_git_reads(
            first_error=GitHubGatewayRetryable("large_diff_interrupted")
        )
        self.assertTrue(first["retryable"])
        self.assertEqual(second["paths_returned"], ["2.py"])
        self.assertEqual(lost, {"error": "lease lost"})
        self.assertEqual(self.client.get_large_review_diff.call_count, 2)

    def test_shared_provider_deadline_does_not_trigger_more_github_reads(self) -> None:
        until = datetime(2099, 1, 2, tzinfo=timezone.utc)
        first, second, third, checks = self.parallel_git_reads(
            first_error=GitHubGatewayRetryable("github_read_unavailable", retry_at=until)
        )
        for result in (first, second, third):
            self.assertEqual(result.get("retry_at"), until.isoformat(), result)
        self.client.get_large_review_diff.assert_called_once()
        self.assertEqual(checks, {part: [True] for part in (1, 2, 3)})
        self.record.assert_not_called()

    def test_takeover_pull_shares_its_retry_time_with_the_other_waiter(self) -> None:
        until = datetime(2099, 1, 2, tzinfo=timezone.utc)
        first, second, third, checks = self.parallel_git_reads(
            first_error=GitHubGatewayRetryable("large_diff_interrupted"), takeover_limit=until,
        )
        self.assertTrue(first["retryable"])
        self.assertEqual(second["retry_at"], until.isoformat())
        self.assertEqual(third["retry_at"], until.isoformat())
        self.assertEqual(sum(log.count(False) for log in checks.values()), 1)
        self.client.get_large_review_diff.assert_called_once()
        self.record.assert_not_called()

    def test_only_parts_with_matching_line_totals_share_git_reads(self) -> None:
        first, second, third, _ = self.parallel_git_reads(additions=((1, 1), (0, 0), (0, 0)))
        self.assertIn("error", first)
        self.assertEqual(second.get("paths_returned"), ["2.py"])
        self.assertEqual(third.get("paths_returned"), ["3.py"])
        self.assertEqual(self.client.get_large_review_diff.call_count, 2)
        self.client.get_changed_files_page.assert_not_called()
        self.assertCountEqual([c.kwargs["part"] for c in self.record.call_args_list], [2, 3])

    def test_a_waiter_with_corrected_totals_can_retry_a_shared_mismatch(self) -> None:
        first, second, third, _ = self.parallel_git_reads(additions=((1, 1), (1, 0), (1, 1)))
        for result in (first, third):
            self.assertIn("error", result)
            self.assertFalse(result.get("retryable"))
        self.assertTrue(second.get("retryable"), second)
        self.client.get_large_review_diff.assert_called_once()
        self.record.assert_not_called()

    def test_timeout_checks_the_waiting_lease_without_cancelling_the_loader(self) -> None:
        first, second, lost, _ = self.parallel_git_reads(expire_wait=True)
        self.assertEqual(first["paths_returned"], ["1.py"])
        self.assertTrue(second["retryable"])
        self.assertEqual(lost, {"error": "lease lost"})
        self.record.assert_called_once()
        # A late success is useful to the next read unless a new fill took over.
        self.snapshot.side_effect = None
        self.assertIn("diff", self.read("2.py"))
        self.client.get_large_review_diff.assert_called_once()

    def test_failed_post_fill_validation_never_records_or_caches_the_source(self) -> None:
        self.snapshot.side_effect = [self.pull, tools.ToolInputError("snapshot superseded")]
        self.assertEqual(self.read("a.py"), {"error": "snapshot superseded"})
        self.record.assert_not_called()
        self.snapshot.side_effect = None
        self.assertNotIn("error", self.read("a.py"))
        self.assertEqual(self.client.get_review_diff.call_count, 2)

    def test_transient_diff_failure_is_not_cached_or_reported_as_missing(self) -> None:
        success = self.client.get_review_diff.return_value
        self.client.get_review_diff.side_effect = [GitHubGatewayRetryable("github_read_unavailable"), success]
        failed = self.read("a.py")
        self.assertTrue(failed["retryable"])
        self.record.assert_not_called()
        self.assertNotIn("error", self.read("a.py"))
        self.assertNotIn("error", self.read("b.py"))
        self.assertEqual(self.client.get_review_diff.call_count, 2)

    def test_partial_index_is_refetched_without_claiming_absent_path_is_unchanged(self) -> None:
        self.pull["changed_files"] = 4
        self.enterContext(patch.object(
            tools.review_runs, "lookup_live_run_file",
            return_value=coverage.RunFileLookup(item=None, registration_complete=False),
        ))
        self.read("a.py")
        result = self.read("unknown.py")
        self.assertEqual(result.get("path_state"), "not_in_changed_index", result)
        self.assertEqual(result["changed_file_index_state"], "incomplete")
        self.assertEqual(self.client.get_changed_files_page.call_count, 2)

    def test_omitted_patch_remains_unavailable_after_reuse(self) -> None:
        del self.files[2]["patch"]
        self.read("a.py")
        result = self.read("c.py")
        self.assertEqual(result.get("path_state"), "diff_unavailable", result)
        self.assertEqual(result["unavailable_paths"], ["c.py"])
        self.assertEqual(self.client.get_changed_files_page.call_count, 1)

    def test_omitted_diff_keeps_distinct_paths_and_coverage_for_sibling_files(self) -> None:
        self.use_files({"a.py": "@@ -0,0 +1 @@\n+plain", "a.py ": "@@ -0,0 +1 @@\n+padded"})
        page = self.read("a.py ")
        self.assertIn("+padded", response_text(page))
        self.assertNotIn("+plain", response_text(page))
        self.assertEqual(self.record.call_args.args[2].exposed_paths, ("a.py ",))
        batch = self.read_batch(["a.py", "a.py "])
        self.assertEqual(batch["paths_returned"], ["a.py", "a.py "])
        self.assertEqual(self.record.call_args.args[2].exposed_paths, ("a.py", "a.py "))

    def test_batch_returns_whole_files_and_accounts_for_every_requested_path(self) -> None:
        def patch_of(size: int) -> str:
            return "@@ -0,0 +1 @@\n+" + "x" * size

        self.use_files({
            "small1.py": patch_of(10), "big.py": patch_of(2200), "mid.py": patch_of(600),
            "nopatch.py": None, "mid2.py": patch_of(600), "small2.py": patch_of(10),
        })

        def framed(name: str, size: int) -> str:
            return f"diff --git a/{name} b/{name}\n--- /dev/null\n+++ b/{name}\n{patch_of(size)}\n"

        result = self.read_batch(
            ["small1.py", "big.py", "mid.py", "nopatch.py", "mid2.py", "small2.py", "unknown.py"],
            max_chars=1000,
        )

        self.assertEqual(result["paths_returned"], ["small1.py", "mid.py", "small2.py"])
        self.assertEqual(
            result["diff"], framed("small1.py", 10) + framed("mid.py", 600) + framed("small2.py", 10)
        )
        self.assertEqual(result["deferred_paths"], ["mid2.py"])
        self.assertEqual(result["exact_path_required"], ["big.py", "unknown.py"])
        self.assertEqual(result["unavailable_paths"], ["nopatch.py"])
        self.record.assert_called_once()
        exposure = self.record.call_args.args[2]
        self.assertEqual(exposure.exposed_paths, ("small1.py", "mid.py", "small2.py"))
        self.assertEqual(exposure.unavailable_paths, ("nopatch.py",))
        self.assertIsNone(exposure.page)
        self.assertEqual(self.client.get_changed_files_page.call_count, 1)

    def test_batch_over_the_result_budget_records_no_exposure(self) -> None:
        self.set_budget(7000)
        absent = [f"missing/{'d' * 180}{index}.py" for index in range(40)]
        self.use_files({"a.py": "@@ -0,0 +1 @@\n+x"})
        result = self.read_batch(["a.py", *absent])
        self.assertIn("request fewer paths", response_text(result, "error"))
        self.record.assert_not_called()

    def test_batch_uses_its_serialized_budget_unless_text_is_limited(self) -> None:
        paths = ["a.py", "b.py"]
        self.use_files({name: "@@ -0,0 +1 @@\n+" + "x" * 9000 for name in paths})
        full = self.read_batch(paths)
        limits = tools.capacity.for_window(self.window.return_value)
        smaller = self.read_batch(paths, max_chars=limits.text_page_max_chars)
        self.assertEqual(full["paths_returned"], paths)
        self.assertEqual(smaller["paths_returned"], ["a.py"])
        self.assertEqual(smaller["deferred_paths"], ["b.py"])

    def test_batch_stays_within_its_share_of_the_parallel_result_budget(self) -> None:
        # Quotes double in JSON: 900 raw characters fit the text page but not the
        # serialized share that four parallel batches may each use.
        self.set_budget(8000)
        self.use_files({
            "plain.py": "@@ -0,0 +1 @@\n+x",
            "quoted.py": "@@ -0,0 +1 @@\n+" + '"' * 900,
        })
        raw = self.raw_diff(paths=["quoted.py", "plain.py"], max_chars=1000)
        result: DiffResponse = json.loads(raw)

        limits = tools.capacity.for_window(self.window.return_value)
        self.assertLessEqual(len(raw), limits.batch_result_max_chars)
        self.assertEqual(limits.batch_result_max_chars, 1600)
        self.assertEqual(result["paths_returned"], ["plain.py"])
        self.assertEqual(result["exact_path_required"], ["quoted.py"])
        self.assertEqual(self.record.call_args.args[2].exposed_paths, ("plain.py",))

    def test_batch_rejects_ambiguous_requests_before_reading_source(self) -> None:
        cases: tuple[dict[str, object], ...] = (
            {"paths": ["a.py"], "path": "b.py"},
            {"paths": ["a.py"], "start_char": 10},
            {"paths": ["a.py", "a.py"]},
            {"paths": [r"src\a.py"]},
            {"paths": []},
            {"paths": "a.py"},
            {"paths": [f"f{index}.py" for index in range(51)]},
        )
        for arguments in cases:
            with self.subTest(arguments=arguments):
                result: DiffResponse = json.loads(self.raw_diff(**arguments))
                self.assertIn("error", result)
        self.client.get_review_diff.assert_not_called()
        self.record.assert_not_called()

    def test_oversized_snapshot_stays_readable_without_repeating_the_406(self) -> None:
        with patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache(max_bytes=3000)):
            self.assertNotIn("error", self.read("a.py"))
            self.assertNotIn("error", self.read("b.py"))
        self.assertEqual(self.client.get_review_diff.call_count, 1)
        self.assertEqual(self.client.get_changed_files_page.call_count, 2)


class DiffCacheBoundsTests(unittest.TestCase):
    def test_late_waiter_rechecks_the_replacement_before_the_old_read_finishes(self) -> None:
        cache = diff_cache.ReviewDiffCache()
        key = tools.DiffSnapshotKey("example/project", 1, 91, None, None, "a" * 40, "b" * 40, 3001)
        old, new = tools.DiffSnapshot(None), tools.DiffSnapshot(None)
        recheck = Mock()

        class ExpiringFuture(Future[GitResult]):
            def result(self, timeout: float | None = None) -> GitResult:
                # Another reader finishes a replacement as the original wait expires.
                assert timeout is not None
                clock.monotonic.return_value += timeout
                cache.shared_patches(key, lambda _: new, lambda: None, timeout=10)
                return super().result(0)

        def finish_old(waited: bool) -> diff_cache.DiffSnapshot:
            clock.monotonic.return_value = 9  # The first read expires at 10, the waiter at 19.
            self.assertIs(cache.shared_patches(key, self.fail, recheck, timeout=10), new)
            self.assertEqual(clock.monotonic.return_value, 10)
            recheck.assert_called_once_with()
            return old

        with patch.object(diff_cache, "time") as clock, patch.object(diff_cache, "Future", ExpiringFuture):
            clock.monotonic.return_value = 0
            self.assertIs(cache.shared_patches(key, finish_old, self.fail, timeout=10), old)
        self.assertIs(cache.get(key, "patches"), new)

    def test_release_during_a_git_read_preserves_a_newer_fill(self) -> None:
        cache = diff_cache.ReviewDiffCache()
        key = tools.DiffSnapshotKey("example/project", 1, 91, None, None, "a" * 40, "b" * 40, 3001)
        old, new = tools.DiffSnapshot(None), tools.DiffSnapshot(None)

        def finish_old(waited: bool) -> diff_cache.DiffSnapshot:
            cache.release_run(key.run_id)
            cached = cache.shared_patches(key, lambda waited: new, self.fail, timeout=1)
            self.assertIs(cached, new)
            return old

        self.assertIs(cache.shared_patches(key, finish_old, self.fail, timeout=1), old)
        self.assertIs(cache.get(key, "patches"), new)

    def test_sparse_unicode_stays_cached_and_paged_in_characters(self) -> None:
        key = tools.DiffSnapshotKey("example/project", 1, 91, 7, 3, "a" * 40, "b" * 40, 1)
        text = "diff --git a/a.py b/a.py\n@@ -0,0 +1 @@\n+" + ("x" * 1021 + "漢🟢") * 80 + "\n"
        diff = tools.domain_diff.prepare_rendered_diff(text)
        cache = diff_cache.ReviewDiffCache(max_bytes=2 * len(text.encode()))
        value = tools.DiffSnapshot(diff)
        cache.put(key, "rendered", value)
        self.assertIs(cache.get(key, "rendered"), value)
        too_small = diff_cache.ReviewDiffCache(max_bytes=len(text.encode()) // 2)
        too_small.put(key, "rendered", value)
        self.assertIsNone(too_small.get(key, "rendered"))

        digest = hashlib.sha256(text.encode()).hexdigest()
        for start in range(0, len(text), 9901):
            result = diff.assemble(only_path="a.py", max_chars=9901, start_char=start)
            stop = min(start + 9901, len(text))
            self.assertEqual(result.text, text[start:stop])
            self.assertEqual(result.next_start_char, stop if stop < len(text) else None)
            assert result.page is not None
            self.assertEqual(result.page.content_sha256, digest)
            self.assertEqual(result.path_total_chars, len(text))
        batch = diff.assemble_paths(["a.py"], max_chars=len(text), max_cost=len(text), cost=len)
        self.assertEqual(batch.text, text)

    def test_git_quoted_path_survives_diff_compression(self) -> None:
        header = r'diff --git "a/\360\237\222\254" "b/\360\237\222\254"'
        text = header + "\n@@ -0,0 +1 @@\n+" + "x" * 2048 + "\n"
        diff = tools.domain_diff.prepare_rendered_diff(text)
        compact = diff.compressed()
        self.assertLess(compact.retained_bytes, diff.retained_bytes)
        for snapshot in (diff, compact):
            self.assertEqual(snapshot.assemble(only_path="💬", max_chars=len(text)).text, text)

    def test_wide_diff_paths_fit_the_cache_without_changing_path_identity(self) -> None:
        prefix = "src/" + "x" * 180 + "/💬"
        first, second = prefix + "é", prefix + "e\u0301"
        paths = ["src/file", first, second, *(prefix + str(i) for i in range(100))]

        def block(path: str) -> str:
            return f"diff --git a/{path} b/{path}\n@@ -0,0 +1 @@\n+text\n"

        text = "".join(map(block, paths))
        diff = tools.domain_diff.prepare_rendered_diff(text)
        key = tools.DiffSnapshotKey("example/project", 1, 91, None, None, "a" * 40, "b" * 40, len(paths))
        # Space for the UTF-8 headers, paths and records, but not four bytes per path character.
        cache = diff_cache.ReviewDiffCache(max_bytes=128 * 1024)
        value = tools.DiffSnapshot(diff)
        cache.put(key, "patches", value)
        self.assertIs(cache.get(key, "patches"), value)
        # The blocks alone fit here, the indexed filenames do not.
        smaller = diff_cache.ReviewDiffCache(max_bytes=84 * 1024)
        smaller.put(key, "patches", value)
        self.assertIsNone(smaller.get(key, "patches"))
        self.assertEqual(diff.assemble(only_path=None, max_chars=len(text)).exposed_paths, paths)
        batch = diff.assemble_paths([second, first], max_chars=len(text), max_cost=len(text), cost=len)
        self.assertEqual(batch.text, block(second) + block(first))
        self.assertEqual(diff.assemble(only_path=first, max_chars=len(text)).text, block(first))
        self.assertFalse(diff.assemble(only_path=prefix + "\udcc3\udca9", max_chars=len(text)).path_present)

    def test_large_git_diff_is_reused_only_when_the_full_cache_entry_fits(self) -> None:
        key = tools.DiffSnapshotKey("example/project", 1, 91, None, None, "a" * 40, "b" * 40, 16)
        text = "".join(
            f"diff --git a/{i} b/{i}\n@@ -0,0 +1 @@\n+" + "x" * 2048 + "\n" for i in range(16)
        )
        diff = tools.domain_diff.prepare_rendered_diff(text)
        value = tools.DiffSnapshot(diff)
        compact_bytes = diff.compressed().retained_bytes
        # The compressed blocks and index fit, but the key and entry do not.
        small = diff_cache.ReviewDiffCache(max_bytes=compact_bytes + 512)
        self.assertIs(small.shared_patches(key, lambda _: value, self.fail, timeout=1), value)
        self.assertIsNone(small.get(key, "patches"))

        cache = diff_cache.ReviewDiffCache(max_bytes=compact_bytes + 4096, max_entries=1)
        with patch("zlib.compress", side_effect=MemoryError):
            self.assertIs(cache.shared_patches(key, lambda _: value, self.fail, timeout=1), value)
        self.assertIsNone(cache.get(key, "patches"))
        cache.shared_patches(key, lambda _: value, self.fail, timeout=1)
        cached = cache.shared_patches(key, self.fail, self.fail, timeout=1)
        assert isinstance(cached, tools.DiffSnapshot) and cached.diff is not None
        self.assertEqual(cached.diff.assemble(only_path=None, max_chars=len(text)).text, text)

    def test_competing_large_diffs_keep_separate_text_and_page_evidence(self) -> None:
        first = tools.DiffSnapshotKey("example/project", 1, 91, 7, 3, "a" * 40, "b" * 40, 800)
        second = replace(first, run_id=92, head_sha="c" * 40)

        def block(run: int, index: int) -> str:
            body = ("x" * 1019 + f"漢{run}") * (22 if index % 2 else 11)
            return f"diff --git a/{index} b/{index}\n@@ -0,0 +1 @@\n+{run} {body}\n"

        values = {
            key: tools.DiffSnapshot(tools.domain_diff.prepare_rendered_diff(
                "".join(block(key.run_id, i) for i in range(800))
            ))
            for key in (first, second)
        }
        first_diff = values[first].diff
        assert first_diff is not None
        budget = first_diff.retained_bytes + 8192
        cache = diff_cache.ReviewDiffCache(max_bytes=budget)
        cache.put(first, "patches", values[first])
        self.assertIs(cache.get(first, "patches"), values[first])
        cache.put(second, "patches", values[second])
        self.assertIs(cache.get(second, "patches"), values[second])
        for key in values:
            if cache.get(key, "patches") is None:
                cache.put(key, "patches", values[key])

        retained = 0
        for key in values:
            snapshot = cache.get(key, "patches")
            assert snapshot is not None and snapshot.diff is not None
            retained += snapshot.diff.retained_bytes
            for index, start in ((798, 1000), (799, 16_200)):
                text = block(key.run_id, index)
                page = snapshot.diff.assemble(only_path=str(index), start_char=start, max_chars=500)
                self.assertEqual(page.text, text[start:start + 500])
                assert page.page is not None
                self.assertEqual(page.page.content_sha256, hashlib.sha256(text.encode()).hexdigest())
        self.assertLessEqual(retained, budget)

    def test_concurrent_runs_remain_isolated_while_evicting(self) -> None:
        cache = diff_cache.ReviewDiffCache(max_entries=3)
        keys = [tools.DiffSnapshotKey("example/project", 1, run, 7, 3, "a" * 40, "b" * 40, 1) for run in range(8)]
        values = [tools.DiffSnapshot(tools.domain_diff.prepare_rendered_diff(
            f"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+{key.run_id}\n"
        )) for key in keys]

        def use(index: int) -> None:
            for _ in range(30):
                cache.put(keys[index], "rendered", values[index])
                found = cache.get(keys[index], "rendered")
                self.assertTrue(found is None or found is values[index])

        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(use, range(8)))
        self.assertEqual(sum(cache.get(key, "rendered") is not None for key in keys), 3)

    def test_releasing_a_run_frees_its_byte_budget_for_other_reviews(self) -> None:
        finished = tools.DiffSnapshotKey("example/project", 1, 91, None, None, "a" * 40, "b" * 40, 1)
        active, incoming = replace(finished, run_id=92), replace(finished, run_id=93)
        value = tools.DiffSnapshot(tools.domain_diff.prepare_rendered_diff(
            "diff --git a/a.py b/a.py\n@@ -0,0 +1 @@\n+" + "x" * 16_000
        ))
        cache = diff_cache.ReviewDiffCache(max_bytes=40_000)  # Two snapshots fit, three do not.
        cache.put(finished, "patches", value)
        cache.put(active, "patches", value)
        cache.release_run(finished.run_id)
        self.assertIsNone(cache.get(finished, "patches"))
        cache.put(incoming, "patches", value)
        self.assertIs(cache.get(active, "patches"), value)
        self.assertIs(cache.get(incoming, "patches"), value)

    def test_evicts_oldest_snapshot_on_byte_or_entry_limit(self) -> None:
        key = tools.DiffSnapshotKey("example/project", 1, 91, 7, 3, "a" * 40, "b" * 40, 1)
        value = tools.DiffSnapshot(tools.domain_diff.prepare_rendered_diff(
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+" + "x" * 4000
        ))
        for cache in (diff_cache.ReviewDiffCache(max_entries=1), diff_cache.ReviewDiffCache(max_bytes=9000)):
            with self.subTest(cache=cache):
                cache.put(key, "rendered", value)
                self.assertIs(cache.get(key, "rendered"), value)
                newer = replace(key, run_id=92)
                cache.put(newer, "rendered", value)
                self.assertIsNone(cache.get(key, "rendered"))
                self.assertIs(cache.get(newer, "rendered"), value)
