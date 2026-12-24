from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.github import changed_files  # noqa: E402
from review_agent.tools import source as source_tools  # noqa: E402
from review_agent.github.source import ReviewSourceBytes  # noqa: E402


def _files(n: int, *, with_patch: bool = True):
    out = []
    for i in range(n):
        item = {
            "filename": f"src/file_{i:04d}.py",
            "status": "modified",
            "sha": f"{i:040x}",
            "additions": 1,
            "deletions": 1,
            "changes": 2,
        }
        if with_patch:
            item["patch"] = "@@ -1 +1 @@\n-a\n+b"
        out.append(item)
    return out


def _fake_request(
    master: list[dict[str, object]],
    truncate_on: "frozenset[tuple[int, int]] | set[tuple[int, int]]" = frozenset(),
):
    """A faithful GitHub /pulls/{n}/files paginator over `master`.

    truncate_on: set of (per_page, page) pairs that report transport truncation
    (the signal the pager must treat as page byte-overflow).
    """

    def request(per_page: int, page: int):
        if (per_page, page) in truncate_on:
            return (b'[{"filename":"partial', True, {})
        start = (page - 1) * per_page
        chunk = master[start : start + per_page]
        return (json.dumps(chunk).encode("utf-8"), False, {})

    return request


class ChangedFilePagerTests(unittest.TestCase):
    def test_enumerates_all_pages_past_300(self):
        master = _files(350)
        result = changed_files.enumerate_changed_files(
            _fake_request(master), reported=350
        )
        self.assertEqual(len(result.files), 350)
        self.assertEqual(
            [f["path"] for f in result.files], [m["filename"] for m in master]
        )
        self.assertEqual(result.index_state, "complete")
        self.assertEqual(result.registered, 350)

    def test_overflow_restarts_at_smaller_per_page_gap_free(self):
        master = _files(200)
        request = _fake_request(master, truncate_on={(100, 2)})
        result = changed_files.enumerate_changed_files(
            request, reported=200
        )
        # Exact 1..N in order: no gaps, no duplicates, after the per_page change.
        self.assertEqual(
            [f["path"] for f in result.files], [m["filename"] for m in master]
        )
        self.assertEqual(result.index_state, "complete")

    def test_terminal_per_page_1_overflow_is_honest_incomplete(self):
        master = _files(3)
        # Every constant-per_page full pass overflows on its first page, forcing the
        # terminal single-file pass; within that pass, the middle file still overflows.
        full_overflow = {(per_page, 1) for per_page in (100, 50, 25, 10, 5, 2)}
        request = _fake_request(master, truncate_on=full_overflow | {(1, 2)})
        result = changed_files.enumerate_changed_files(
            request, reported=3
        )
        # The overflowed middle file is skipped, not faked or duplicated.
        self.assertEqual(
            [f["path"] for f in result.files],
            [master[0]["filename"], master[2]["filename"]],
        )
        self.assertEqual(result.registered, 2)
        self.assertEqual(result.index_state, "budget_exceeded")

    def test_full_pass_undercount_is_incomplete(self):
        # GitHub reports more changed files than the files endpoint enumerates,
        # with no truncation: the index must be honestly incomplete, not complete.
        master = _files(3)
        result = changed_files.enumerate_changed_files(
            _fake_request(master), reported=5
        )
        self.assertEqual(result.registered, 3)
        self.assertEqual(result.index_state, "incomplete")

    def test_rename_only_file_is_marked_rename_only(self):
        master = [
            {
                "filename": "src/new_name.py",
                "previous_filename": "src/old_name.py",
                "status": "renamed",
                "sha": "a" * 40,
                "additions": 0,
                "deletions": 0,
                "changes": 0,
            }
        ]
        result = changed_files.enumerate_changed_files(
            _fake_request(master), reported=1
        )
        self.assertEqual(result.files[0]["patch_state"], "rename_only")
        self.assertEqual(result.files[0]["previous_path"], "src/old_name.py")
        self.assertFalse(result.files[0]["patch_available"])

    def test_patch_must_include_the_reported_changes(self):
        patch = "@@ -1 +1 @@\n--- old\n+++ new\u2028+still the same line"
        master = _files(4)
        master[0].update(patch=patch)
        master[1].update(patch=patch, additions=2, changes=3)
        master[2].update(patch="", additions=None, deletions=None)
        master[3].update(status="renamed", previous_filename="old.py", deletions=2)
        del master[3]["changes"]

        result = changed_files.enumerate_changed_files(_fake_request(master), reported=4)
        self.assertEqual(result.files[0]["patch"], patch)
        for entry in result.files[1:]:
            with self.subTest(path=entry["path"]):
                self.assertEqual(entry["patch_state"], "missing")
                self.assertFalse(entry["patch_available"])
                self.assertIsNone(entry["patch"])


class ChangedFilesIntegrationTests(unittest.TestCase):
    """The source tool delegates to the pager with a stable pagination contract."""

    def _source(self, master: list[dict[str, object]]) -> SimpleNamespace:
        client = Mock()

        def request(**values: int) -> ReviewSourceBytes:
            per_page = values["per_page"]
            page = values["page"]
            start = (page - 1) * per_page
            chunk = master[start : start + per_page]
            return ReviewSourceBytes(
                state="ok",
                body=json.dumps(chunk).encode("utf-8"),
                truncated=False,
                headers={},
            )

        client.get_changed_files_page.side_effect = request
        return SimpleNamespace(
            run_id=41,
            lease=SimpleNamespace(job_id=7, lease_generation=3),
            client=client,
        )

    def test_changed_files_paginates_past_300(self):
        master = _files(350)
        files = source_tools.load_changed_files(self._source(master))
        self.assertEqual(len(files), 350)
        # Stable downstream contract: path + trusted context hash fields preserved.
        self.assertEqual(files[0]["path"], "src/file_0000.py")
        self.assertEqual(files[0]["context_hash_source"], "blob")
        self.assertEqual(files[0]["context_hash"], f"{0:040x}")

        # Pages without a selected file must still count towards the offset.
        selected = source_tools.load_changed_files(self._source(master), paths={files[-1]["path"]})
        self.assertEqual(selected, files[-1:])

    def test_git_selection_keeps_plain_finding_context_and_only_the_suggestion_patch(self):
        source = self._source([])
        files = changed_files.enumerate_changed_files(_fake_request(_files(3)), reported=3).files
        _, plain, suggestion = files
        selected = source_tools.load_changed_files(
            source, git_files=files, paths={plain["path"], suggestion["path"]},
            patch_paths={suggestion["path"]},
        )
        self.assertEqual(
            [(item["path"], item["context_hash"], item["patch"]) for item in selected],
            [(plain["path"], plain["blob_sha"], None),
             (suggestion["path"], suggestion["blob_sha"], suggestion["patch"])],
        )
        source.client.get_changed_files_page.assert_not_called()

    def test_limit_applies_to_whole_git_names_before_selecting_patches(self):
        prefix = ("d" * 199 + "/") * 2 + "x" * 99 + " "
        renamed = {
            "filename": prefix,
            "previous_filename": "a" + prefix[1:],
            "status": "renamed",
        }
        [entry] = source_tools.load_changed_files(self._source([renamed]))
        self.assertEqual(entry["path"], prefix)
        self.assertEqual(entry["previous_path"], renamed["previous_filename"])

        for field in ("filename", "previous_filename"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "500"):
                source_tools.load_changed_files(
                    self._source([{**renamed, field: renamed[field] + "a"}]),
                    patch_paths={prefix},
                )

    def test_selective_patches_preserve_every_path_and_context_hash_across_pages(self):
        master = _files(102)
        master[0]["sha"] = ""  # Hash this patch even though the body will be discarded.
        master[100]["filename"] = "src/file_0001.py"
        master[100]["patch"] = "@@ -1 +1 @@\n-x\n+y"
        master[99]["filename"] = "src/file_0001.py "
        master[101]["filename"] = "src\\file_0101.py"
        full = source_tools.load_changed_files(
            self._source(master), patch_paths={f["filename"] for f in master}
        )
        inventory = source_tools.load_changed_files(self._source(master))
        self.assertTrue(all(entry["patch"] is None for entry in inventory))
        self.assertEqual(
            [entry["patch_chars"] for entry in inventory],
            [len(f["patch"]) for f in master],
        )
        selected = source_tools.load_changed_files(
            self._source(master), patch_paths={"src/file_0001.py", "src/file_0101.py"}
        )
        self.assertEqual(
            selected,
            [entry if i in (1, 100) else {**entry, "patch": None}
             for i, entry in enumerate(full)],
        )

    def test_changed_files_patch_hash_fallback_when_no_blob_sha(self):
        # Suppression-compatibility contract: with no blob SHA, the context hash is the
        # deterministic patch hash and the source is "patch" (not the head fallback yet).
        master = [
            {
                "filename": "src/a.py",
                "status": "modified",
                "sha": "",
                "patch": "@@ -1 +1 @@\n-a\n+b",
                "additions": 1,
                "deletions": 1,
                "changes": 2,
            }
        ]
        files = source_tools.load_changed_files(self._source(master))
        self.assertEqual(files[0]["context_hash_source"], "patch")
        import hashlib

        expected = hashlib.sha256(
            "src/a.py\nmodified\n1\n1\n@@ -1 +1 @@\n-a\n+b".encode("utf-8")
        ).hexdigest()
        self.assertEqual(files[0]["context_hash"], expected)


if __name__ == "__main__":
    unittest.main()
