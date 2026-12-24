from __future__ import annotations

import base64
import hashlib
from dataclasses import replace
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.github import source  # noqa: E402
from review_agent.domain.review import ReviewPurpose  # noqa: E402
from review_agent.postgres.review_runs import ReviewRunScope  # noqa: E402


class ReviewSourceFilePageTests(unittest.TestCase):
    def test_documentation_policy_preserves_exact_toml_bytes_and_digest(self) -> None:
        import hashlib

        raw = 'version = 1\r\nintent = "first\u0085second"\r\n'.encode()
        blob = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        github = Mock()
        github.request_json.side_effect = [
            {"sha": "a" * 40, "tree": {"sha": "d" * 40}},
            {"sha": "d" * 40, "truncated": False, "tree": [
                {"path": ".review-agent", "type": "tree", "mode": "040000", "sha": "e" * 40},
            ]},
            {"sha": "e" * 40, "truncated": False, "tree": [
                {"path": "documentation.toml", "type": "blob", "mode": "100644", "sha": blob},
            ]},
        ]
        github.request.return_value = (raw, False, {})
        scope = replace(self._scope(), run=Mock(id=51, purpose=ReviewPurpose.DOCUMENTATION))
        result = source.read_documentation_policy(github, scope, side="base")
        self.assertEqual(result.content, raw.decode())
        self.assertEqual(result.content_sha256, hashlib.sha256(raw).hexdigest())
        self.assertEqual(source.ReviewPolicySource.from_mapping(result.to_mapping()), result)
        with self.assertRaises(source.GitHubSourceError):
            source.ReviewPolicySource.from_mapping({**result.to_mapping(), "content": "altered"})

    def test_comparison_page_retains_distinct_revision_and_blob_identity(self) -> None:
        import hashlib

        github = Mock()
        raw = b"before change\n"
        blob = hashlib.sha1(b"blob 14\0" + raw).hexdigest()
        github.request_json.side_effect = [
            {"sha": "c" * 40, "tree": {"sha": "d" * 40}},
            {"sha": "d" * 40, "truncated": False, "tree": [
                {"path": "docs", "type": "tree", "mode": "040000", "sha": "e" * 40},
            ]},
            {"sha": "e" * 40, "truncated": False, "tree": [
                {"path": "config.md", "type": "blob", "mode": "100644", "sha": blob},
            ]},
            self._contents(content=base64.b64encode(raw).decode()),
        ]
        scope = replace(self._scope(), run=Mock(id=51, purpose=ReviewPurpose.DOCUMENTATION))
        page = source.read_review_file_page(
            github, scope, path="docs/config.md", side="comparison", comparison_sha="c" * 40,
            start_line=1, max_lines=20, max_chars=1000,
        )
        self.assertEqual(page.revision, "c" * 40)
        self.assertEqual(scope.base_sha, "a" * 40)
        self.assertEqual(page.blob_sha, hashlib.sha1(b"blob 14\0" + raw).hexdigest())
        self.assertEqual(source.ReviewFilePage.from_mapping(page.to_mapping()), page)
        with self.assertRaises(source.GitHubSourceError):
            source.read_review_file_page(
                github, replace(scope, run=Mock(id=51, purpose=ReviewPurpose.CODE)),
                path="docs/config.md", side="comparison", comparison_sha="c" * 40,
                start_line=1, max_lines=20, max_chars=1000,
            )

    def test_documentation_page_rejects_symlinks_before_reading_contents(self) -> None:
        github = Mock()
        github.request_json.side_effect = [
            {"sha": "b" * 40, "tree": {"sha": "d" * 40}},
            {"sha": "d" * 40, "truncated": False, "tree": [
                {"path": "guide.md", "type": "blob", "mode": "120000", "sha": "e" * 40},
            ]},
        ]
        page = source.read_review_file_page(
            github, self._scope(), path="guide.md", side="head", start_line=1,
            max_lines=20, max_chars=1000, require_regular=True,
        )
        self.assertEqual(page.state, "not_regular")
        self.assertEqual(github.request_json.call_count, 2)

    def test_an_added_file_patch_is_its_exact_head_text(self) -> None:
        self.assertEqual(source.added_file_patch("only\n"), "@@ -0,0 +1 @@\n+only")
        self.assertEqual(
            source.added_file_patch("first\r\nlast"),
            "@@ -0,0 +1,2 @@\n+first\r\n+last\n\\ No newline at end of file",
        )
        raw = b"one\ntwo\n"
        github = Mock()
        github.request_json.return_value = self._contents(
            content=base64.b64encode(raw).decode("ascii"), size=len(raw)
        )
        blob = hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()
        built = source.read_added_file_patch(
            github, self._scope(), path="e2e/large.spec.ts", blob_sha=blob
        )
        self.assertEqual(built, source.ReviewFilePatch("ok", "@@ -0,0 +1,2 @@\n+one\n+two"))
        self.assertIn("ref=" + "b" * 40, github.request_json.call_args.args[0])

    def test_an_added_file_patch_refuses_other_bytes_and_oversized_text(self) -> None:
        raw = b"x" * (source.ADDED_FILE_PATCH_MAX_CHARS + 1)
        github = Mock()
        github.request_json.return_value = self._contents(
            content=base64.b64encode(raw).decode("ascii"), size=len(raw)
        )
        blob = hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()
        for blob_sha, state in (("0" * 40, "blob_mismatch"), (blob, "too_large")):
            with self.subTest(state=state):
                self.assertEqual(
                    source.read_added_file_patch(
                        github, self._scope(), path="generated.ts", blob_sha=blob_sha
                    ),
                    source.ReviewFilePatch(state, None),
                )

    @staticmethod
    def _scope() -> ReviewRunScope:
        return ReviewRunScope(
            run=Mock(id=51),
            provider_repository_id=9001,
            repository="example-org/example-repository",
            pr_number=42,
            base_sha="a" * 40,
            head_sha="b" * 40,
            resolved_config=Mock(),
        )

    @staticmethod
    def _contents(**over: object) -> dict[str, object]:
        value: dict[str, object] = {
            "type": "file",
            "encoding": "base64",
            "content": "",
            "size": 0,
            "sha": "a" * 40,
        }
        value.update(over)
        return value

    def test_small_file_returns_only_the_requested_numbered_page(self) -> None:
        github = Mock()
        raw = b"first\nsecond\nthird\n"
        github.request_json.return_value = self._contents(
            content=base64.b64encode(raw).decode("ascii"),
            size=len(raw),
        )

        page = source.read_review_file_page(
            github,
            self._scope(),
            path="backend/a.py",
            side="head",
            start_line=2,
            max_lines=1,
            max_chars=1_000,
        )

        self.assertEqual(page.state, "ok")
        self.assertEqual(page.content, "2: second")
        self.assertEqual((page.complete_lines, page.total_lines), (1, 3))
        github.request.assert_not_called()

    def test_cached_pages_are_scoped_to_repository_commit_and_path(self) -> None:
        github = Mock()
        github.request_json.return_value = self._contents(
            content=base64.b64encode(b"first\nsecond\n").decode("ascii"), size=13,
        )
        cache = source.ReviewFileCache()
        scope = self._scope()
        first = source.read_review_file_page(
            github, scope, path="a.py", side="head", start_line=1, max_lines=1,
            max_chars=100, cache=cache,
        )
        second = source.read_review_file_page(
            github, scope, path="a.py", side="head", start_line=2, max_lines=1,
            max_chars=100, cache=cache,
        )
        self.assertEqual((first.content, second.content), ("1: first", "2: second"))
        source.read_review_file_page(
            github, replace(scope, run=Mock(id=52)), path="a.py", side="head",
            start_line=1, max_lines=1, max_chars=100, cache=cache,
        )
        self.assertEqual(github.request_json.call_count, 1)
        for other, path, side in (
            (replace(scope, provider_repository_id=9002), "a.py", "head"),
            (replace(scope, head_sha="c" * 40), "a.py", "head"),
            (scope, "b.py", "head"),
            (scope, "a.py", "base"),
        ):
            source.read_review_file_page(
                github, other, path=path, side=side, start_line=1, max_lines=1,
                max_chars=100, cache=cache,
            )
        self.assertEqual(github.request_json.call_count, 5)

    def test_file_cache_evicts_least_recent_reads_within_both_memory_bounds(self) -> None:
        for max_bytes, max_entries in ((4, 10), (100, 2), (1, 10)):
            with self.subTest(max_bytes=max_bytes, max_entries=max_entries):
                github = Mock()
                github.request_json.return_value = self._contents(
                    content=base64.b64encode(b"a\n").decode("ascii"), size=2,
                )
                cache = source.ReviewFileCache(max_bytes=max_bytes, max_entries=max_entries)
                for path in ("a.py", "b.py", "a.py", "c.py", "a.py", "b.py"):
                    source.read_review_file_page(
                        github, self._scope(), path=path, side="head", start_line=1,
                        max_lines=1, max_chars=100, cache=cache,
                    )
                self.assertEqual(github.request_json.call_count, 6 if max_bytes == 1 else 4)

    def test_idle_sources_expire_without_evicting_recent_reads(self) -> None:
        cache = source.ReviewFileCache(max_bytes=4)
        active = source.ReviewFileKey(1, "a" * 40, "a.py")
        idle = source.ReviewComparisonKey(41, 1, "example/project", "a" * 40, "b" * 40)
        with patch.object(source, "monotonic", return_value=0) as clock:
            cache.put(active, b"aa")
            cache.put(idle, b"bb")
            clock.return_value = 800
            self.assertEqual(cache.get(active), b"aa")
            clock.return_value = 901
            cache.expire_idle()
            # Check retained bytes before a lookup could lazily expire the entry.
            self.assertEqual(cache._bytes, 2)
            self.assertIsNone(cache.get(idle))
            self.assertEqual(cache.get(active), b"aa")
            clock.return_value += 900
            self.assertIsNone(cache.get(active))
            # Lazy expiry must return the entire byte budget as well.
            cache.put(active, b"aa")
            cache.put(idle, b"bb")
            self.assertEqual(cache.get(active), b"aa")
            self.assertEqual(cache.get(idle), b"bb")

    def test_raw_file_within_the_gateway_memory_budget_is_pageable(self) -> None:
        github = Mock()
        github.request_json.return_value = self._contents(
            encoding="none",
            size=1_500_000,
            sha="b" * 40,
        )
        github.request.return_value = (b"line one\nline two\n", False, {})

        cache = source.ReviewFileCache()
        page = source.read_review_file_page(
            github,
            self._scope(),
            path="frontend/schema.d.ts",
            side="head",
            start_line=1,
            max_lines=200,
            max_chars=1_000,
            cache=cache,
        )

        self.assertEqual(page.state, "ok")
        self.assertEqual(page.content, "1: line one\n2: line two")
        self.assertIn("/contents/frontend/schema.d.ts?ref=", github.request.call_args.args[0])
        self.assertEqual(
            github.request.call_args.kwargs["accept"],
            "application/vnd.github.raw+json",
        )
        repeated = source.read_review_file_page(
            github, self._scope(), path="frontend/schema.d.ts", side="head",
            start_line=2, max_lines=1, max_chars=1_000, cache=cache,
        )
        self.assertEqual(repeated.content, "2: line two")
        self.assertEqual(github.request_json.call_count, 1)
        self.assertEqual(github.request.call_count, 1)

    def test_provider_size_and_truncation_return_a_terminal_state(self) -> None:
        for metadata, response in (
            (self._contents(encoding="none", size=2_000_001), None),
            (self._contents(encoding="none", size=2_000_000), (b"x", True, {})),
        ):
            with self.subTest(metadata=metadata):
                github = Mock()
                github.request_json.return_value = metadata
                if response is not None:
                    github.request.return_value = response
                page = source.read_review_file_page(
                    github,
                    self._scope(),
                    path="data/huge.json",
                    side="head",
                    start_line=7,
                    max_lines=200,
                    max_chars=1_000,
                )
                self.assertEqual(page.state, "too_large")
                self.assertEqual(page.start_line, 7)

    def test_non_regular_file_is_terminal_without_a_raw_fetch(self) -> None:
        github = Mock()
        github.request_json.return_value = {
            "type": "dir",
            "encoding": "none",
            "content": "",
            "size": 0,
        }

        page = source.read_review_file_page(
            github,
            self._scope(),
            path="backend",
            side="head",
            start_line=1,
            max_lines=200,
            max_chars=1_000,
        )

        self.assertEqual(page.state, "not_regular")
        github.request.assert_not_called()

    def test_invalid_utf8_is_a_terminal_text_state(self) -> None:
        github = Mock()
        raw = b"valid prefix\n\xff\xfe"
        github.request_json.return_value = self._contents(
            content=base64.b64encode(raw).decode("ascii"),
            size=len(raw),
        )

        page = source.read_review_file_page(
            github,
            self._scope(),
            path="context/not-utf8.md",
            side="base",
            start_line=1,
            max_lines=200,
            max_chars=1_000,
        )

        self.assertEqual(page.state, "not_utf8")
        self.assertEqual(page.content, "")
        self.assertEqual(page.complete_lines, 0)

    def test_invalid_utf8_outside_the_requested_page_is_not_inspected(self) -> None:
        github = Mock()
        raw = b"requested line\n\xff\xfe\n"
        github.request_json.return_value = self._contents(
            content=base64.b64encode(raw).decode("ascii"),
            size=len(raw),
        )

        page = source.read_review_file_page(
            github,
            self._scope(),
            path="decisions/typed-header.md",
            side="base",
            start_line=1,
            max_lines=1,
            max_chars=1_000,
        )

        self.assertEqual(page.state, "ok")
        self.assertEqual(page.content, "1: requested line")
        self.assertEqual((page.complete_lines, page.total_lines), (1, 2))


if __name__ == "__main__":
    unittest.main()
