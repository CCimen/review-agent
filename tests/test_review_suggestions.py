from __future__ import annotations

from dataclasses import replace
import hashlib
import sys
import unittest
from unittest.mock import patch
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.domain import diff as domain_diff, suggestions as domain_suggestions


class SuggestionSelectionTests(unittest.TestCase):
    repository = "example-org/example-repository"
    pr_number = 17
    head_sha = "a" * 40
    fingerprint = "f" * 64
    path = "src/flags.py"
    head_lines = ("before", "safe = False", "after")
    patch = (
        "@@ -1,3 +1,3 @@\n"
        " before\n"
        "-safe = None\n"
        "+safe = False\n"
        " after"
    )

    def candidate(
        self, *, index: int = 0, finding_line: int = 2, **overrides: object,
    ) -> domain_suggestions.SuggestionCandidate:
        raw = {
            "start_line": 2,
            "end_line": 2,
            "expected_text": "safe = False",
            "replacement_text": "safe = True",
            **overrides,
        }
        return domain_suggestions.SuggestionCandidate(
            index=index, priority=(0, 0, "", index),
            repository=self.repository, pr_number=self.pr_number,
            head_sha=self.head_sha, fingerprint=self.fingerprint, path=self.path,
            finding_line=finding_line, patch=self.patch, raw=raw, canonical=None,
            suppressed=False, rule_id="flags", category="correctness", symbol="safe",
            anchor="safe default", title="Wrong default", evidence="Off",
            impact="Disabled", smallest_fix="Enable",
        )

    def select(
        self, candidate: domain_suggestions.SuggestionCandidate,
    ) -> domain_suggestions.SuggestionSelection:
        return domain_suggestions.select_suggestions(
            [candidate],
            head_file_loader=lambda _path, start, end: "\n".join(self.head_lines[start - 1 : end]),
        )

    def test_ineligible_edits_do_not_spend_the_read_budget(self) -> None:
        size = domain_suggestions.MAX_ATOMIC_SUGGESTIONS_PER_REVIEW
        valid = self.candidate(index=size)
        reads: list[tuple[str, int, int]] = []

        def load(path: str, start: int, end: int) -> str:
            reads.append((path, start, end))
            return "safe = False"

        for text in (None, self.patch):
            with self.subTest(patch_present=text is not None):
                reads.clear()
                invalid = [
                    replace(
                        self.candidate(index=i, finding_line=1, start_line=1, end_line=1),
                        path=f"src/{i}.py", patch=text,
                    )
                    for i in range(size)
                ]
                with patch.object(
                    domain_diff, "suggestible_right_side_ranges", wraps=domain_diff.suggestible_right_side_ranges,
                ) as check:
                    result = domain_suggestions.select_suggestions(
                        [*invalid, valid], head_file_loader=load,
                    )
                self.assertEqual(reads, [(self.path, 2, 2)])
                self.assertEqual(result.statuses[0], "suggestion_range_not_in_changed_hunk")
                self.assertEqual(result.statuses[size], "recorded")
                check.assert_called_once()

    def test_accepts_exact_atomic_changed_range(self) -> None:
        result = self.select(self.candidate())

        self.assertEqual(result.statuses[0], "recorded")
        suggestion = result.selected[0]
        self.assertEqual(suggestion["start_line"], 2)
        self.assertEqual(suggestion["end_line"], 2)
        self.assertEqual(suggestion["replacement_text"], "safe = True")
        self.assertEqual(
            suggestion["expected_hash"],
            hashlib.sha256(b"safe = False").hexdigest(),
        )

    def test_overlap_requires_the_same_path_and_intersecting_lines(self) -> None:
        first = self.select(self.candidate()).selected[0]
        second = first.copy()
        second["end_line"] = 3
        separate = second.copy()
        separate["start_line"] = 3
        other_path = first.copy()
        other_path["path"] = "src/other.py"

        self.assertTrue(domain_suggestions.ranges_overlap(first, second))
        self.assertFalse(domain_suggestions.ranges_overlap(first, separate))
        self.assertFalse(domain_suggestions.ranges_overlap(first, other_path))

    def test_rejects_ambiguous_terminal_newline(self) -> None:
        candidate = self.candidate(
            expected_text="safe = False\n", replacement_text="safe = True\n"
        )
        result = self.select(candidate)
        self.assertFalse(result.selected)
        self.assertEqual(result.statuses[0], "suggestion_text_invalid")

    def test_rejects_expected_text_that_does_not_match_trusted_head(self) -> None:
        result = self.select(self.candidate(expected_text="safe = maybe"))

        self.assertFalse(result.selected)
        self.assertEqual(result.statuses[0], "suggestion_expected_text_mismatch")

    def test_multiline_edit_must_match_and_hash_every_target_line(self) -> None:
        incomplete = self.select(self.candidate(end_line=3))
        self.assertFalse(incomplete.selected)
        self.assertEqual(incomplete.statuses[0], "suggestion_expected_text_mismatch")

        expected = "safe = False\nafter"
        candidate = self.candidate(
            end_line=3, expected_text=expected, replacement_text="safe = True\nafter",
        )
        result = self.select(candidate)
        self.assertEqual(result.statuses[0], "recorded")
        self.assertEqual(result.selected[0]["end_line"], 3)
        self.assertEqual(
            result.selected[0]["expected_hash"], hashlib.sha256(expected.encode()).hexdigest(),
        )

    def test_rejects_context_only_range(self) -> None:
        candidate = self.candidate(
            finding_line=1, start_line=1, end_line=1,
            expected_text="before", replacement_text="before = True",
        )
        result = self.select(candidate)
        self.assertFalse(result.selected)
        self.assertEqual(result.statuses[0], "suggestion_range_not_in_changed_hunk")

    def test_rejects_range_that_does_not_include_finding_line(self) -> None:
        result = self.select(self.candidate(start_line=1, end_line=1))

        self.assertFalse(result.selected)
        self.assertEqual(result.statuses[0], "suggestion_must_include_finding_line")

    def test_rejects_noop_placeholder_and_markdown_fence(self) -> None:
        cases = (
            ("safe = False", "suggestion_has_no_change"),
            ("TODO", "suggestion_contains_placeholder"),
            ("```python", "suggestion_text_invalid"),
            (
                "<!-- review-agent:suggestion key=sha256:" + ("0" * 64) + " -->",
                "suggestion_text_invalid",
            ),
        )
        for replacement, reason in cases:
            with self.subTest(replacement=replacement):
                result = self.select(self.candidate(replacement_text=replacement))
                self.assertFalse(result.selected)
                self.assertEqual(result.statuses[0], reason)

    def test_key_is_stable_for_one_finding_and_head(self) -> None:
        first = domain_suggestions.suggestion_key(
            self.repository, self.pr_number, self.head_sha, self.fingerprint
        )
        second = domain_suggestions.suggestion_key(
            self.repository.upper(), self.pr_number, self.head_sha, self.fingerprint
        )

        self.assertEqual(first, second)
        self.assertRegex(first, r"^sha256:[0-9a-f]{64}$")

    def test_high_risk_finding_metadata_is_ineligible(self) -> None:
        candidate = replace(
            self.candidate(),
            rule_id="multitenancy.missing-resource-scope",
            path="src/resources.py",
            symbol="load_resource",
            anchor="resource lookup",
            title="Tenant boundary is bypassed",
            evidence="The resource lookup is not scoped to the current tenant.",
            impact="Cross-account access is possible.",
            smallest_fix="Scope the lookup.",
        )
        result = self.select(candidate)
        self.assertFalse(result.selected)
        self.assertEqual(result.statuses[0], "suggestion_high_risk_domain")

        for category in ("security", "migration", "contracts", "data_contract"):
            with self.subTest(category=category):
                result = self.select(replace(self.candidate(), category=category))
                self.assertFalse(result.selected)
                self.assertEqual(result.statuses[0], "suggestion_high_risk_category")


if __name__ == "__main__":
    unittest.main()
