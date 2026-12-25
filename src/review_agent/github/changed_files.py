"""Offset-safe enumeration of a pull request's changed files.

The PR-files endpoint inlines per-file ``patch`` text, so a page can exceed the
transport byte budget. GitHub couples ``page`` with ``per_page``, so the page
size must never change *within* a pass — doing so would redefine page
boundaries and silently skip or duplicate files. This owner therefore drives
enumeration as a series of full passes at a *constant* ``per_page``: if any page
overflows the byte budget, the whole pass is discarded and retried at the next
smaller page size, preserving the invariant that a successful pass yields
exactly files ``1..N`` with no gaps or duplicates. A terminal single-file pass
keeps partial progress and surfaces an honest incomplete index rather than
claiming coverage it could not obtain.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Literal, Protocol, TypeVar, cast

from ..domain.diff import ChangedFile, PatchState
from ..domain.repository_paths import MAX_REPOSITORY_PATH_CHARS
from ..domain.review_validation import ReviewValidationError

JsonObject = dict[str, Any]
_T = TypeVar("_T")

IndexState = Literal["complete", "incomplete", "api_limit", "budget_exceeded"]

# Descending page sizes tried in order; every full pass uses one constant size.
DEFAULT_PER_PAGE_SEQUENCE: tuple[int, ...] = (100, 50, 25, 10, 5, 2)
# GitHub's PR-files API contract returns at most this many files.
GITHUB_PR_FILES_LIMIT = 3000
# Per-page transport budget for enumeration (patches inline can be large).
ENUMERATION_MAX_BYTES = 3_000_000


class RequestFn(Protocol):
    """The bounded GitHub GET used for enumeration: returns (body, truncated, headers)."""

    def __call__(
        self, per_page: int, page: int
    ) -> tuple[bytes, bool, dict[str, str]]: ...


@dataclass(frozen=True, slots=True)
class PageHint:
    per_page: int
    page: int
    digest: bytes


@dataclass(frozen=True)
class ChangedFileIndex:
    files: list[ChangedFile]
    index_state: IndexState
    reported: int
    registered: int
    page_hints: dict[str, PageHint] = field(default_factory=dict[str, PageHint])


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(default if value is None else value)
    except (TypeError, ValueError):
        return default


def _filename(value: object) -> str:
    # A prefix can itself name an unchanged file. Never clip a Git identity.
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_REPOSITORY_PATH_CHARS:
        raise ReviewValidationError(
            f"GitHub changed-file names must contain 1 to {MAX_REPOSITORY_PATH_CHARS} characters"
        )
    return value


def _to_changed_file(item: JsonObject) -> ChangedFile:
    status = str(item.get("status", ""))[:40]
    additions = _int(item.get("additions"))
    deletions = _int(item.get("deletions"))
    changes = _int(item.get("changes"))
    raw_patch = item.get("patch")
    patch = raw_patch if isinstance(raw_patch, str) else None
    if patch == "" and changes > 0:
        patch = None
    if patch is not None and (additions > 0 or deletions > 0):
        # A patch can end between intact hunks. Count only LF-prefixed changes
        # after the first hunk header, including source lines starting +++ or ---.
        start = 0 if patch.startswith("@@ ") else patch.find("\n@@ ")
        if (
            start < 0
            or (additions > 0 and patch.count("\n+", start) != additions)
            or (deletions > 0 and patch.count("\n-", start) != deletions)
        ):
            patch = None
    previous = item.get("previous_filename")
    if patch is not None:
        patch_state: PatchState = "available"
    elif status == "renamed" and changes == additions == deletions == 0:
        patch_state = "rename_only"
    else:
        patch_state = "missing"
    return ChangedFile(
        path=_filename(item.get("filename")),
        status=status,
        previous_path=None if previous in (None, "") else _filename(previous),
        blob_sha=str(item.get("sha", "")).strip().lower(),
        patch=patch,
        patch_available=patch is not None,
        patch_state=patch_state,
        additions=additions,
        deletions=deletions,
        changes=changes,
    )


def _project_page(
    raw: bytes, project: Callable[[ChangedFile], _T], remaining: int
) -> list[_T]:
    decoded = json.loads(raw.decode("utf-8"))
    if not isinstance(decoded, list):
        raise ReviewValidationError("GitHub returned an unexpected changed-files response")
    items: list[_T] = []
    for entry in cast("list[Any]", decoded):
        if isinstance(entry, dict):
            items.append(project(_to_changed_file(cast(JsonObject, entry))))
            if len(items) == remaining:
                break
    return items


def collect_changed_files(
    request: RequestFn,
    project: Callable[[ChangedFile], _T],
    *,
    max_files: int = GITHUB_PR_FILES_LIMIT,
    per_page_sequence: tuple[int, ...] = DEFAULT_PER_PAGE_SEQUENCE,
    pages: list[PageHint] | None = None,
) -> tuple[list[_T], bool]:
    """Project each page before fetching more. Return results and terminal-pass flag.

    The projection must be side-effect free. A later overflow discards all the
    results of this pass, including already projected pages.
    """
    sizes = iter(per_page_sequence)
    while True:
        size = next(sizes, None)
        terminal = size is None
        per_page = 1 if size is None else size
        items: list[_T] = []
        if pages is not None:
            pages.clear()
        for page in range(1, max_files + 1):
            raw, truncated, _ = request(per_page, page)
            if truncated:
                if terminal:
                    continue
                break
            entries = _project_page(raw, project, max_files - len(items))
            if pages is not None and not terminal and entries:
                hint = PageHint(per_page, page, hashlib.sha256(raw).digest())
                pages.extend([hint] * len(entries))
            items.extend(entries)
            if len(entries) < per_page or len(items) >= max_files:
                return items, terminal
        else:
            return items, terminal


def read_matching_page(request: RequestFn, hint: PageHint) -> list[ChangedFile] | None:
    """A fresh response must match the complete pass, including the patch text."""
    raw, truncated, _ = request(hint.per_page, hint.page)
    if truncated or hashlib.sha256(raw).digest() != hint.digest:
        return None
    return _project_page(raw, lambda entry: entry, hint.per_page)


def enumerate_changed_files(
    request: RequestFn,
    *,
    reported: int,
    max_files: int = GITHUB_PR_FILES_LIMIT,
    per_page_sequence: tuple[int, ...] = DEFAULT_PER_PAGE_SEQUENCE,
    track_pages: bool = False,
) -> ChangedFileIndex:
    pages: list[PageHint] = []
    files, terminal = collect_changed_files(
        request, lambda entry: entry, max_files=max_files,
        per_page_sequence=per_page_sequence, pages=pages if track_pages else None,
    )
    registered = len(files)
    if registered >= reported and registered > 0:
        state: IndexState = "complete"
    elif registered >= max_files:
        state = "api_limit"
    elif terminal:
        state = "budget_exceeded"
    else:
        state = "incomplete"
    hints: dict[str, PageHint] = {}
    if pages and registered == reported and pages[0] != pages[-1]:
        hints = {f["path"]: page for f, page in zip(files, pages, strict=True)}
    return ChangedFileIndex(files, state, reported, registered, hints)
