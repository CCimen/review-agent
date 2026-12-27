"""Parse and synthesize bounded unified-diff text by exact changed path.

When GitHub refuses to render a whole-PR diff (HTTP 406 on large pull requests),
the reviewer falls back to the per-file ``patch`` hunks that the PR-files endpoint
already returns. Those hunks carry no ``diff --git``/``---``/``+++`` framing, so
this module reconstructs that framing per file. It also owns parsing and packing
GitHub's rendered whole-PR diff, so path selection and coverage accounting share
one exact block boundary. Files whose patch GitHub omitted (too large / binary)
return ``None`` so the caller can point the reviewer at the file-read tool.
"""

from __future__ import annotations

import hashlib
import re
import sys
import zlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

from .review import DiffPage, ReviewDomainError, resolve_review_path

PatchState = Literal["available", "missing", "oversized", "binary", "rename_only"]


class ChangedFile(TypedDict):
    path: str
    status: str
    previous_path: str | None
    blob_sha: str
    patch: str | None
    # Local Git also supplies exact modes, quoted paths and rename metadata.
    git_header: NotRequired[str]
    patch_available: bool
    patch_state: PatchState
    additions: int
    deletions: int
    changes: int


class DiffPageError(ValueError):
    """A continuation does not belong to the selected path diff."""


@dataclass(frozen=True)
class AssembledDiff:
    text: str
    # Files whose full synthesized diff was returned (complete diff exposure).
    exposed_paths: list[str]
    # Files only partially exposed by this response.
    truncated_paths: list[str]
    # Files whose patch GitHub omitted (binary / too large); need review_agent_pr_file.
    unavailable_paths: list[str]
    # Other files were left out entirely for budget — request them via path=.
    # This is a RESPONSE-level signal and must NOT mark the included files as
    # truncated, or their coverage could never complete.
    more_paths_available: bool
    path_present: bool
    # Exact continuation for an oversized path.
    next_start_char: int | None = None
    path_total_chars: int | None = None
    # Every partial path response carries evidence for durable coverage.
    page: DiffPage | None = None


@dataclass(frozen=True)
class AssembledBatch:
    """Whole-file diffs for requested paths, with one outcome for every path."""

    text: str
    exposed_paths: list[str]
    # Fits one page, but not the remainder of this one.
    deferred_paths: list[str]
    # Larger than one page or absent from this source; needs an exact-path request.
    exact_path_required: list[str]
    unavailable_paths: list[str]


# Bound the extra decoding at either edge of a page, regardless of file size.
_UTF8_BLOCK_CHARS = 16 * 1024


@dataclass(frozen=True, slots=True)
class _PackedPages:
    blocks: tuple[bytes, ...]


_BlockData = str | bytes | tuple[bytes, ...] | _PackedPages


def _utf8_blocks(text: str) -> Iterable[bytes]:
    for i in range(0, len(text), _UTF8_BLOCK_CHARS):
        yield text[i:i + _UTF8_BLOCK_CHARS].encode("utf-8")


def _storage_bytes(data: _BlockData) -> int:
    if isinstance(data, _PackedPages):
        return sys.getsizeof(data) + _storage_bytes(data.blocks)
    return sys.getsizeof(data) + (sum(map(sys.getsizeof, data)) if isinstance(data, tuple) else 0)


_NON_BMP = re.compile(r"[\U00010000-\U0010ffff]")


def _path_key(path: str) -> str | bytes:
    # One non-BMP character widens the entire Python string to four bytes
    # per character. Use the same lossless key for indexing and lookup.
    if path.isascii() or not _NON_BMP.search(path):
        return path
    try:
        return path.encode()
    except UnicodeEncodeError:
        # An unpaired surrogate in a query must not alias a real filename.
        return path


@dataclass(frozen=True, slots=True)
class _DiffChunk:
    path_key: str | bytes
    # Bare bytes are one locally compressed block. Tuples hold uncompressed UTF-8.
    data: _BlockData
    chars: int
    content_sha256: bytes

    @property
    def path(self) -> str:
        return self.path_key if isinstance(self.path_key, str) else self.path_key.decode()

    @classmethod
    def create(cls, path: str, text: str) -> _DiffChunk:
        if text.isascii():
            return cls(_path_key(path), text, len(text), hashlib.sha256(text.encode()).digest())

        # One wide character can quadruple the storage of the whole Python string.
        # Split by character, never by byte, and hash the same UTF-8 bytes we keep.
        blocks = tuple(_utf8_blocks(text))
        digest = hashlib.sha256()
        for block in blocks:
            digest.update(block)
        data = blocks if _storage_bytes(blocks) < sys.getsizeof(text) else text
        return cls(_path_key(path), data, len(text), digest.digest())

    def compressed(self) -> _DiffChunk:
        if isinstance(self.data, (bytes, _PackedPages)) or self.chars < 512:
            return self
        # Compress in character blocks so even a short page in a very large
        # file can be read without inflating the entire file.
        blocks = _utf8_blocks(self.data) if isinstance(self.data, str) else self.data
        pages = tuple(zlib.compress(block, level=1) for block in blocks)
        packed = pages[0] if len(pages) == 1 else _PackedPages(pages)
        if _storage_bytes(packed) >= _storage_bytes(self.data):
            return self
        return _DiffChunk(self.path_key, packed, self.chars, self.content_sha256)

    def read(self, start: int = 0, end: int | None = None) -> str:
        if isinstance(self.data, str):
            return self.data[start:end]
        if isinstance(self.data, bytes):
            return zlib.decompress(self.data).decode("utf-8")[start:end]
        end = self.chars if end is None else end
        first, skip = divmod(start, _UTF8_BLOCK_CHARS)
        stop = (end - 1) // _UTF8_BLOCK_CHARS + 1
        if isinstance(self.data, _PackedPages):
            raw = b"".join(map(zlib.decompress, self.data.blocks[first:stop]))
        else:
            raw = b"".join(self.data[first:stop])
        text = raw.decode("utf-8")
        return text[skip:skip + end - start]


class PreparedDiff:
    """Immutable source blocks, indexed once for repeated exact-path pages."""

    def __init__(self, chunks: list[_DiffChunk], unavailable: list[str]) -> None:
        self._chunks = tuple(chunks)
        self._by_path: dict[str | bytes, _DiffChunk] = {}
        for chunk in chunks:
            self._by_path.setdefault(chunk.path_key, chunk)
        self._unavailable = tuple(unavailable)
        self._unavailable_set = frozenset(unavailable)

    def compressed(self) -> PreparedDiff:
        """Return a cache copy without modifying any active reader's snapshot."""
        try:
            return PreparedDiff([chunk.compressed() for chunk in self._chunks], list(self._unavailable))
        except (MemoryError, zlib.error):
            # A failed cache optimization must not discard a verified read.
            return self

    @property
    def retained_bytes(self) -> int:
        # Count Python string storage, containers, and records, including Unicode.
        # The indexes reuse the same path objects. Their containers include the references.
        return (
            sys.getsizeof(self) + sys.getsizeof(self.__dict__)
            + sys.getsizeof(self._chunks) + sys.getsizeof(self._by_path)
            + sys.getsizeof(self._unavailable) + sys.getsizeof(self._unavailable_set)
            + sum(sys.getsizeof(chunk) + sys.getsizeof(chunk.path_key)
                  + _storage_bytes(chunk.data) + sys.getsizeof(chunk.chars)
                  + sys.getsizeof(chunk.content_sha256)
                  for chunk in self._chunks)
            + sum(sys.getsizeof(path) for path in self._unavailable)
        )

    def assemble_paths(
        self,
        paths: Sequence[str],
        *,
        max_chars: int,
        max_cost: int,
        cost: Callable[[str], int],
    ) -> AssembledBatch:
        """Pack requested file diffs in order without ever returning a partial file.

        ``max_chars`` bounds the diff text and ``max_cost`` its transport size as
        measured by ``cost``. A file that can never fit needs an exact-path read.
        """
        parts: list[str] = []
        exposed: list[str] = []
        deferred: list[str] = []
        exact: list[str] = []
        unavailable: list[str] = []
        used = spent = 0
        for path in paths:
            chunk = self._by_path.get(_path_key(path))
            if chunk is None:
                (unavailable if path in self._unavailable_set else exact).append(path)
                continue
            # Measure transport size only for a file that can still fit the page.
            if chunk.chars > max_chars:
                exact.append(path)
                continue
            text = chunk.read()
            if (size := cost(text)) > max_cost:
                exact.append(path)
            elif used + chunk.chars > max_chars or spent + size > max_cost:
                deferred.append(path)
            else:
                parts.append(text)
                exposed.append(path)
                used += chunk.chars
                spent += size
        return AssembledBatch("".join(parts), exposed, deferred, exact, unavailable)

    def assemble(
        self, *, only_path: str | None, max_chars: int, start_char: int = 0
    ) -> AssembledDiff:
        if only_path is not None:
            selected_unavailable = [only_path] if only_path in self._unavailable_set else []
            match = self._by_path.get(_path_key(only_path))
            if match is None:
                return AssembledDiff(
                    "",
                    [],
                    [],
                    selected_unavailable,
                    False,
                    path_present=only_path in self._unavailable_set,
                )
            if start_char >= match.chars and start_char > 0:
                raise DiffPageError("start_char is past the end of this path diff")
            end_char = min(start_char + max_chars, match.chars)
            if start_char > 0 or match.chars > max_chars:
                return AssembledDiff(
                    match.read(start_char, end_char),
                    [],
                    [only_path],
                    selected_unavailable,
                    False,
                    path_present=True,
                    next_start_char=end_char if end_char < match.chars else None,
                    path_total_chars=match.chars,
                    page=DiffPage(
                        path=only_path,
                        content_sha256=match.content_sha256.hex(),
                        start_char=start_char,
                        end_char=end_char,
                        total_chars=match.chars,
                    ),
                )
            return AssembledDiff(
                match.read(),
                [only_path],
                [],
                selected_unavailable,
                False,
                path_present=True,
                path_total_chars=match.chars,
            )

        parts: list[str] = []
        exposed: dict[str, None] = {}
        truncated: list[str] = []
        used = 0
        more = False
        page = None
        for chunk in self._chunks:
            if used + chunk.chars > max_chars:
                if not parts:
                    parts.append(chunk.read(0, max_chars))
                    truncated.append(chunk.path)
                    page = DiffPage(
                        path=chunk.path,
                        content_sha256=chunk.content_sha256.hex(),
                        start_char=0,
                        end_char=max_chars,
                        total_chars=chunk.chars,
                    )
                more = True
                break
            parts.append(chunk.read())
            exposed[chunk.path] = None
            used += chunk.chars
        return AssembledDiff(
            "".join(parts),
            list(exposed),
            truncated,
            list(self._unavailable),
            more,
            path_present=True,
            page=page,
        )

@dataclass(frozen=True)
class _RightSideHunk:
    start_line: int
    end_line: int
    added_lines: frozenset[int]


HUNK_HEADER_RE = re.compile(
    r"^@@ -(?P<old_start>[0-9]+)(?:,(?P<old_count>[0-9]+))? "
    r"\+(?P<new_start>[0-9]+)(?:,(?P<new_count>[0-9]+))? @@(?: .*)?$"
)
_NO_NEWLINE_MARKER = "\\ No newline at end of file"


def _parse_right_side_hunks(patch: str) -> list[_RightSideHunk] | None:
    """Parse GitHub's per-file patch, rejecting incomplete or malformed hunks."""
    lines = patch.splitlines()
    if not lines:
        return None

    hunks: list[_RightSideHunk] = []
    index = 0
    while index < len(lines):
        header = HUNK_HEADER_RE.fullmatch(lines[index])
        if header is None:
            return None

        old_start = int(header.group("old_start"))
        old_count = int(header.group("old_count") or "1")
        new_start = int(header.group("new_start"))
        new_count = int(header.group("new_count") or "1")
        if (old_count > 0 and old_start == 0) or (
            new_count > 0 and new_start == 0
        ):
            return None

        index += 1
        old_seen = 0
        new_seen = 0
        new_line = new_start
        added_lines: set[int] = set()
        previous_was_content = False

        while index < len(lines) and not lines[index].startswith("@@"):
            line = lines[index]
            if line == _NO_NEWLINE_MARKER:
                if not previous_was_content:
                    return None
                previous_was_content = False
                index += 1
                continue
            if not line or line[0] not in {" ", "+", "-"}:
                return None

            prefix = line[0]
            if prefix in {" ", "-"}:
                old_seen += 1
            if prefix in {" ", "+"}:
                if prefix == "+":
                    added_lines.add(new_line)
                new_seen += 1
                new_line += 1
            if old_seen > old_count or new_seen > new_count:
                return None

            previous_was_content = True
            index += 1

        if old_seen != old_count or new_seen != new_count:
            return None

        hunks.append(
            _RightSideHunk(
                start_line=new_start,
                end_line=new_start + new_count - 1,
                added_lines=frozenset(added_lines),
            )
        )

    return hunks or None


def suggestible_right_side_ranges(
    patch: str | None, ranges: Iterable[tuple[int, int]],
) -> set[tuple[int, int]]:
    """Parse a file's patch once and return the requested eligible RIGHT-side ranges.

    Each inclusive range must fit in exactly one valid hunk and touch at least
    one added line. Context-only ranges are ineligible.
    """
    if not patch:
        return set()
    try:
        hunks = _parse_right_side_hunks(patch)
    except ValueError:
        # Even a numeric header may be too long to represent as a line number.
        return set()
    if not hunks:
        return set()
    eligible: set[tuple[int, int]] = set()
    for start, end in ranges:
        if isinstance(start, bool) or isinstance(end, bool) or start < 1 or end < start:
            continue
        matches = [hunk for hunk in hunks if hunk.start_line <= start and end <= hunk.end_line]
        if len(matches) != 1:
            continue
        added = matches[0].added_lines
        # Review edits span at most eight lines. Avoid scanning every addition
        # in a large hunk for each edit, even when it targets the last line.
        touches_change = (
            any(line in added for line in range(start, end + 1))
            if end - start < len(added) else any(start <= line <= end for line in added)
        )
        if touches_change:
            eligible.add((start, end))
    return eligible


_GIT_ESCAPE_BYTES = {
    "a": 0x07,
    "b": 0x08,
    "t": 0x09,
    "n": 0x0A,
    "v": 0x0B,
    "f": 0x0C,
    "r": 0x0D,
    '"': 0x22,
    "\\": 0x5C,
}


def _parse_quoted_git_token(value: str) -> tuple[str, int] | None:
    """Decode one Git C-quoted path token and return its end position."""
    if not value.startswith('"'):
        return None
    decoded = bytearray()
    index = 1
    while index < len(value):
        character = value[index]
        if character == '"':
            try:
                return decoded.decode("utf-8"), index + 1
            except UnicodeDecodeError:
                return None
        if character != "\\":
            decoded.extend(character.encode("utf-8"))
            index += 1
            continue

        index += 1
        if index >= len(value):
            return None
        escaped = value[index]
        if escaped in _GIT_ESCAPE_BYTES:
            decoded.append(_GIT_ESCAPE_BYTES[escaped])
            index += 1
            continue
        if escaped in "01234567":
            end = index + 1
            while end < len(value) and end < index + 3 and value[end] in "01234567":
                end += 1
            byte = int(value[index:end], 8)
            if byte > 0xFF:
                return None
            decoded.append(byte)
            index = end
            continue
        return None
    return None


def _decode_git_path(value: str) -> str | None:
    """Decode one complete quoted or unquoted Git path value."""
    if value.startswith('"'):
        parsed = _parse_quoted_git_token(value)
        if parsed is None:
            return None
        decoded, end = parsed
        if value[end:].strip():
            return None
        return decoded
    # Marker lines may carry a tab-separated timestamp. Git quotes real tabs in
    # paths, so a literal tab is safe to treat as the metadata boundary here.
    return value.split("\t", 1)[0]


def _validated_path(value: str, *, prefix: str = "") -> str | None:
    decoded = _decode_git_path(value)
    if decoded is None or (prefix and not decoded.startswith(prefix)):
        return None
    candidate = decoded[len(prefix) :] if prefix else decoded
    try:
        return resolve_review_path(candidate)
    except ReviewDomainError:
        return None


def _header_destination_path(header: str) -> str | None:
    prefix = "diff --git "
    if not header.startswith(prefix):
        return None
    payload = header[len(prefix) :]
    if payload.startswith('"'):
        old_token = _parse_quoted_git_token(payload)
        if old_token is None:
            return None
        _, old_end = old_token
        destination = payload[old_end:].lstrip()
        if not destination.startswith('"'):
            return None
        return _validated_path(destination, prefix="b/")

    if not payload.startswith("a/"):
        return None
    markers: list[int] = []
    offset = 0
    while True:
        marker = payload.find(" b/", offset)
        if marker < 0:
            break
        markers.append(marker)
        offset = marker + 1
    if not markers:
        return None

    # Git leaves spaces unquoted in diff headers. For ordinary modifications,
    # the real separator is the candidate where the a/ and b/ paths are equal;
    # this also handles names containing the literal substring " b/".
    equal_candidates = [
        marker
        for marker in markers
        if payload[2:marker] == payload[marker + len(" b/") :]
    ]
    marker = equal_candidates[0] if len(equal_candidates) == 1 else markers[-1]
    return _validated_path(payload[marker + 1 :], prefix="b/")


def _chunk_destination_path(chunk: str) -> str | None:
    """Resolve the registered (post-rename) path for one rendered diff block."""
    old_marker: str | None = None
    new_marker: str | None = None
    # With core.quotePath=false, Unicode line separators can occur in paths.
    # Stop at the first hunk without allocating one string per source line.
    lines = (match[0] for match in re.finditer(r"^[^\n]*", chunk, re.MULTILINE))
    header = next(lines).removesuffix("\r")
    for line in lines:
        if line.startswith("@@"):
            break
        line = line.removesuffix("\r")
        if line.startswith("rename to "):
            return _validated_path(line[len("rename to ") :])
        if line.startswith("copy to "):
            return _validated_path(line[len("copy to ") :])
        if line.startswith("--- "):
            old_marker = line[len("--- ") :]
        elif line.startswith("+++ "):
            new_marker = line[len("+++ ") :]

    if new_marker and new_marker != "/dev/null":
        parsed = _validated_path(new_marker, prefix="b/")
        if parsed is not None:
            return parsed
    if new_marker == "/dev/null" and old_marker and old_marker != "/dev/null":
        parsed = _validated_path(old_marker, prefix="a/")
        if parsed is not None:
            return parsed
    return _header_destination_path(header)


def _rendered_chunks(text: str) -> list[_DiffChunk]:
    starts = [
        match.start()
        for match in re.finditer(r"^diff --git ", text, flags=re.MULTILINE)
    ]
    chunks: list[_DiffChunk] = []
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(text)
        chunk_text = text[start:end]
        path = _chunk_destination_path(chunk_text)
        if path is not None:
            chunks.append(_DiffChunk.create(path, chunk_text))
    return chunks



def prepare_rendered_diff(text: str) -> PreparedDiff:
    """Parse a complete rendering once, preserving its exact block order."""
    return PreparedDiff(_rendered_chunks(text), [])


def synthesize_file_diff(changed_file: ChangedFile) -> str | None:
    path = changed_file["path"]
    previous = changed_file["previous_path"] or path
    status = changed_file["status"]
    if changed_file["patch_state"] == "rename_only":
        if "git_header" in changed_file:
            return changed_file["git_header"]
        header = f"diff --git a/{previous} b/{path}\n"
        return f"{header}rename from {previous}\nrename to {path}\n"

    patch = changed_file["patch"]
    if changed_file["patch_state"] != "available" or patch is None:
        return None

    if "git_header" in changed_file:
        return changed_file["git_header"] + patch
    return _frame_patch(path, previous, status, patch)


def _frame_patch(path: str, previous: str, status: str, patch: str) -> str:
    header = f"diff --git a/{previous} b/{path}\n"
    old_marker = "/dev/null" if status == "added" else f"a/{previous}"
    new_marker = "/dev/null" if status == "removed" else f"b/{path}"
    body = patch if patch.endswith("\n") else patch + "\n"
    return f"{header}--- {old_marker}\n+++ {new_marker}\n{body}"


def prepare_added_diff(path: str, patch: str | None) -> PreparedDiff:
    if patch is None:
        return PreparedDiff([], [path])
    text = _frame_patch(path, path, "added", patch)
    return PreparedDiff([_DiffChunk.create(path, text)], [])


def prepare_fallback_diff(files: Iterable[ChangedFile]) -> PreparedDiff:
    """Frame per-file patches once for the 406 fallback.

    Files whose patch GitHub omitted are kept as explicit unavailable paths and
    never silently dropped.
    """
    chunks: list[_DiffChunk] = []
    unavailable: list[str] = []
    for changed_file in files:
        synthesized = synthesize_file_diff(changed_file)
        if synthesized is None:
            unavailable.append(changed_file["path"])
            continue
        chunks.append(_DiffChunk.create(changed_file["path"], synthesized))
    return PreparedDiff(chunks, unavailable)
