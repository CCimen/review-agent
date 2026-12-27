from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

if not __package__:
    # Discovery with -s tests and no -t bypasses the checkout setup in tests/__init__.py.
    from importlib import import_module

    import_module("tests")

from review_agent.domain.diff import synthesize_file_diff
from review_agent.github.git_changes import parse_changes
from review_agent.review.source_initialization import load_changed_files

OLD = "1" * 40
NEW = "2" * 40
EDIT = (
    f":100644 100755 {OLD} {NEW} R090\0old\0new\nname\0"
    "1\t1\t\0old\0new\nname\0\0"
    'diff --git a/old "b/new\\nname"\nold mode 100644\nnew mode 100755\n'
    'similarity index 90%\nrename from old\nrename to "new\\nname"\n'
    f'index {OLD}..{NEW}\n--- a/old\n+++ "b/new\\nname"\n'
    "@@ -1,2 +1,2 @@\n--- prior\n+++ current\n last\n"
).encode()


class GitChangesTests(unittest.TestCase):
    def test_edited_rename_keeps_exact_path_modes_and_hunks(self) -> None:
        first = EDIT.replace(b"1\t1\t", b"2\t2\t")
        last = (
            "@@ -11,2 +11,2 @@ row 10\n row 11\n"
            "-prior\n\\ No newline at end of file\n"
            "+current\n\\ No newline at end of file\n"
        )
        raw = first + last.encode()
        (file,) = parse_changes(raw, reported=1, additions=2, deletions=2)
        self.assertEqual((file["previous_path"], file["path"]), ("old", "new\nname"))
        self.assertEqual(file["blob_sha"], NEW)
        self.assertEqual(file["patch"], "@@ -1,2 +1,2 @@\n--- prior\n+++ current\n last\n" + last)
        self.assertEqual(synthesize_file_diff(file), raw.split(b"\0\0")[1].decode())
        with self.assertRaises(ValueError):
            parse_changes(first, reported=1, additions=2, deletions=2)

    def test_removed_and_added_files_keep_the_blob_on_the_existing_side(self) -> None:
        zero = "0" * 40
        addition = (
            "diff --git a/new file b/new file\nnew file mode 100644\n"
            f"index {zero}..{NEW}\n--- /dev/null\n+++ b/new file\t\n"
            "@@ -0,0 +1 @@\n+added\n"
        )
        raw = (
            f":100644 000000 {OLD} {zero} D\0gone\0"
            f":000000 100644 {zero} {NEW} A\0new file\0"
            "0\t1\tgone\0" "1\t0\tnew file\0\0"
            "diff --git a/gone b/gone\ndeleted file mode 100644\n"
            f"index {OLD}..{zero}\n--- a/gone\n+++ /dev/null\n"
            f"@@ -1 +0,0 @@\n-removed\n{addition}"
        ).encode()
        files = parse_changes(raw, reported=2, additions=1, deletions=1)
        removed, added = files
        self.assertEqual((removed["status"], added["status"]), ("removed", "added"))
        self.assertEqual(synthesize_file_diff(added), addition)
        contexts = load_changed_files(Mock(), git_files=files)
        self.assertEqual(
            [(row["context_hash_source"], row["context_hash"]) for row in contexts],
            [("blob", OLD), ("blob", NEW)],
        )

        # An unreadable hunk still consumes bytes before the next file.
        opaque = raw.replace(b"-removed", b"-remove\xff")
        size = len(b"@@ -1 +0,0 @@\n-removed\n@@ -0,0 +1 @@\n+added\n")
        with patch("review_agent.github.git_changes.MAX_HUNK_BYTES", size):
            files = parse_changes(opaque, reported=2, additions=1, deletions=1)
            self.assertEqual(files[0]["patch_state"], "binary")
        with patch("review_agent.github.git_changes.MAX_HUNK_BYTES", size - 1), self.assertRaises(ValueError):
            parse_changes(opaque, reported=2, additions=1, deletions=1)

    def test_metadata_only_blocks_stay_attached_to_the_right_file(self) -> None:
        raw = (
            f":100644 100755 {OLD} {OLD} M\0run\0"
            f":100644 100644 {NEW} {NEW} R100\0a\0z\0"
            "0\t0\trun\0" "0\t0\t\0a\0z\0\0"
            "diff --git a/run b/run\nold mode 100644\nnew mode 100755\n"
            "diff --git a/a b/z\nsimilarity index 100%\nrename from a\nrename to z\n"
        ).encode()
        mode, move = parse_changes(raw, reported=2, additions=0, deletions=0)
        self.assertEqual((mode["path"], move["path"]), ("run", "z"))
        self.assertEqual(move["patch_state"], "rename_only")
        mode_diff = synthesize_file_diff(mode)
        move_diff = synthesize_file_diff(move)
        assert mode_diff is not None and move_diff is not None
        self.assertIn("new mode 100755", mode_diff)
        self.assertIn("rename to z", move_diff)

    def test_changed_binary_rename_is_not_a_pure_move(self) -> None:
        raw = (
            f":100644 100644 {OLD} {NEW} R099\0a\0b\0-\t-\t\0a\0b\0\0"
            "diff --git a/a b/b\nsimilarity index 99%\nrename from a\nrename to b\n"
            f"index {OLD}..{NEW} 100644\nBinary files a/a and b/b differ\n"
        ).encode()
        (file,) = parse_changes(raw, reported=1, additions=0, deletions=0)
        self.assertEqual(file["patch_state"], "binary")
        self.assertIsNone(synthesize_file_diff(file))

    def test_non_text_hunks_are_counted_but_get_no_text_coverage(self) -> None:
        for content in (b"caf\xe9", b"x" * 10_000 + b"\0"):
            raw = EDIT.replace(b"current", content)
            (file,) = parse_changes(raw, reported=1, additions=1, deletions=1)
            self.assertEqual((file["path"], file["changes"]), ("new\nname", 2))
            self.assertIsNone(synthesize_file_diff(file))
            with self.assertRaises(ValueError):
                parse_changes(raw.removesuffix(b" last\n"), reported=1, additions=1, deletions=1)

    def test_incomplete_or_disagreeing_sources_are_rejected(self) -> None:
        for reason, raw in {
            "missing context": EDIT.removesuffix(b" last\n"),
            "cut in a line": EDIT[:-2],
            "stat path": EDIT.replace(b"1\t1\t\0old", b"1\t1\t\0BAD"),
            "patch path": EDIT.replace(b"--- a/old", b"--- a/BAD"),
            "patch blob": EDIT.replace(b"index 11", b"index 33"),
            "type change": EDIT.replace(b"100755", b"120000"),
            "extra block": EDIT + EDIT.split(b"\0\0")[1],
        }.items():
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                parse_changes(raw, reported=1, additions=1, deletions=1)
        with self.assertRaises(ValueError):
            parse_changes(EDIT, reported=1, additions=2, deletions=1)
