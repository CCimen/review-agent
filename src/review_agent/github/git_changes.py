"""Reconcile one complete, bounded Git --raw --numstat -z -p response."""

from __future__ import annotations

import re
from typing import NamedTuple

from ..domain.diff import HUNK_HEADER_RE, ChangedFile
from ..domain.review import resolve_review_path

MAX_HUNK_BYTES = 24 * 1024**2
_ZERO = "0" * 40
_EMPTY = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
_RAW = re.compile(
    r":(000000|100644|100755) (000000|100644|100755) "
    r"([a-f0-9]{40}) ([a-f0-9]{40}) ([ADM]|R[0-9]{3})"
)
_STATUS = {"A": "added", "D": "removed", "M": "modified", "R": "renamed"}


class _Entry(NamedTuple):
    old_mode: str
    new_mode: str
    before: str
    after: str
    kind: str
    source: str
    path: str


def _quote(name: str) -> str:
    """Git core.quotePath=true. Match the known name, never guess at spaces."""
    if name.isascii() and name.isprintable() and '"' not in name:
        return name
    escapes = {7: "a", 8: "b", 9: "t", 10: "n", 11: "v", 12: "f", 13: "r", 34: '"'}
    return '"' + "".join(
        "\\" + escapes[b] if b in escapes else chr(b) if 32 <= b < 127 else f"\\{b:03o}"
        for b in name.encode()
    ) + '"'


def _header(entry: _Entry, *, binary: bool, text: bool) -> str:
    """The full-index header must agree with both path and object identities."""
    old, new, before, after, kind, source, path = entry
    left, right = _quote("a/" + source), _quote("b/" + path)
    lines = [f"diff --git {left} {right}"]
    if kind == "A":
        lines.append(f"new file mode {new}")
        left = "/dev/null"
    elif kind == "D":
        lines.append(f"deleted file mode {old}")
        right = "/dev/null"
    elif old != new:
        lines.extend((f"old mode {old}", f"new mode {new}"))
    if kind.startswith("R"):
        lines.extend((
            f"similarity index {int(kind[1:])}%",
            f"rename from {_quote(source)}", f"rename to {_quote(path)}",
        ))
    if before != after:
        lines.append(f"index {before}..{after}" + (f" {old}" if old == new else ""))
        if binary:
            lines.append(f"Binary files {left} and {right} differ")
        elif text:
            lines.append("--- " + left + ("\t" if " " in left else ""))
            lines.append("+++ " + right + ("\t" if " " in right else ""))
        elif not ((kind == "A" and after == _EMPTY) or (kind == "D" and before == _EMPTY)):
            raise ValueError("Missing Git patch")
    return "\n".join(lines) + "\n"


def _check_hunks(patch: str, additions: int, deletions: int) -> None:
    # Validate context too. A cut after the last changed line can match numstat.
    offset = 0
    while offset < len(patch):
        start = patch.index("\n", offset)
        header = HUNK_HEADER_RE.fullmatch(patch[offset:start])
        if header is None or patch.startswith("\\", start + 1):
            raise ValueError("Invalid Git hunk header")
        offset = patch.find("\n@@", start) + 1 or len(patch)
        added = patch.count("\n+", start, offset)
        deleted = patch.count("\n-", start, offset)
        context = patch.count("\n ", start, offset)
        markers = patch.count("\n\\ No newline at end of file\n", start, offset)
        if (
            not (added or deleted)
            or (deleted + context and int(header["old_start"]) == 0)
            or (added + context and int(header["new_start"]) == 0)
            or deleted + context != int(header["old_count"] or 1)
            or added + context != int(header["new_count"] or 1)
            or patch.count("\n", start, offset) != 1 + added + deleted + context + markers
        ):
            raise ValueError("Incomplete Git hunk")
        additions -= added
        deletions -= deleted
    if additions or deletions:
        raise ValueError("Git patch disagrees with numstat")


def parse_changes(
    raw: bytes, *, reported: int, additions: int, deletions: int
) -> list[ChangedFile]:
    """Accept only a complete regular-file inventory matching the pinned PR."""
    if not raw and reported == additions == deletions == 0:
        return []
    boundary = raw.find(b"\0\0")
    if boundary < 0 or not raw.endswith(b"\n"):
        raise ValueError("Incomplete Git output")
    cursor = 0

    def field() -> str:
        nonlocal cursor
        end = raw.index(b"\0", cursor, boundary + 1)
        value = raw[cursor:end].decode()
        cursor = end + 1
        return value

    entries: list[_Entry] = []
    seen: set[str] = set()
    for _ in range(reported):
        metadata = _RAW.fullmatch(field())
        if metadata is None:
            raise ValueError("Unsupported Git change")
        old, new, before, after, kind = metadata.groups()
        source = resolve_review_path(field())
        rename = kind.startswith("R")
        path = resolve_review_path(field()) if rename else source
        if (
            source in seen or path in seen
            or (old == "000000") != (kind == "A") or (before == _ZERO) != (kind == "A")
            or (new == "000000") != (kind == "D") or (after == _ZERO) != (kind == "D")
            or (kind == "M" and before == after and old == new)
            or (rename and (source == path or not 50 <= int(kind[1:]) <= 100))
        ):
            raise ValueError("Inconsistent Git file identity")
        seen.update((source, path))
        entries.append(_Entry(old, new, before, after, kind, source, path))

    # Git emits all raw records, then all numstat records, then the patches.
    # Reject type changes above, as one such record produces two patch blocks.
    remaining = MAX_HUNK_BYTES
    pos = boundary + 2
    files: list[ChangedFile] = []
    for entry in entries:
        added, deleted, name = field().split("\t", 2)
        rename = entry.kind.startswith("R")
        if rename:
            if name or field() != entry.source:
                raise ValueError("Mismatched Git rename")
            name = field()
        binary = added == deleted == "-"
        if name != entry.path or not (binary or (added.isdecimal() and deleted.isdecimal())):
            raise ValueError("Invalid Git numstat")
        plus, minus = (0, 0) if binary else (int(added), int(deleted))
        if (
            (entry.before == entry.after and (plus or minus))
            or (entry.kind == "A" and minus)
            or (entry.kind == "D" and plus)
        ):
            raise ValueError("Changed line counts disagree with Git objects")
        header = _header(entry, binary=binary, text=bool(plus or minus))
        if not raw.startswith(header.encode(), pos):
            raise ValueError("Mismatched Git patch header")
        pos += len(header)
        end = raw.find(b"\ndiff --git ", pos - 1) + 1 or len(raw)
        # Only the exact Git header verified above is exempt. Charge even
        # opaque hunks before decoding or discarding their contents.
        remaining -= end - pos
        if remaining < 0:
            raise ValueError("Git hunks exceed the review byte limit")
        body = memoryview(raw)[pos:end]
        opaque = binary and entry.before != entry.after
        try:
            patch = str(body, "utf-8")
            # Git samples the start of a file for binary detection. A later
            # NUL cannot be stored as PostgreSQL text or shown as a patch.
            opaque = opaque or "\0" in patch
        except UnicodeDecodeError:
            # One byte per character preserves the ASCII framing for validation.
            # Do not expose a guessed encoding as source text.
            patch = str(body, "latin-1")
            opaque = True
        _check_hunks(patch, plus, minus)
        pos = end
        moved = rename and entry.before == entry.after and entry.old_mode == entry.new_mode
        file = ChangedFile(
            path=entry.path, previous_path=entry.source if rename else None,
            status=_STATUS[entry.kind[0]],
            blob_sha=entry.before if entry.kind == "D" else entry.after,
            additions=plus, deletions=minus, changes=plus + minus,
            patch_state="binary" if opaque else "rename_only" if moved else "available",
            patch_available=not (opaque or moved),
            patch=None if opaque or moved else patch,
            git_header=header,
        )
        files.append(file)
        additions -= plus
        deletions -= minus
    if cursor != boundary + 1 or pos != len(raw) or additions or deletions:
        raise ValueError("Git output disagrees with pull request totals")
    return files
