"""Immutable review-subject values and canonicalization."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import NewType, TypeAlias, cast


JsonValue: TypeAlias = (
    None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
)
JsonObject: TypeAlias = Mapping[str, JsonValue]

RepositoryId = NewType("RepositoryId", int)
PullRequestId = NewType("PullRequestId", int)
ReviewSubjectId = NewType("ReviewSubjectId", int)
ReviewRunId = NewType("ReviewRunId", int)


class ReviewStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class FailureStatusDelivery(StrEnum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    POSTING = "posting"
    PUBLISH_FAILED = "publish_failed"
    POSTED = "posted"
    SUPPRESSED = "suppressed"
    FAILED = "failed"


class ReviewPhase(StrEnum):
    ACCEPTED = "accepted"
    FETCHING_PR = "fetching_pr"
    COLLECTING_DIFF = "collecting_diff"
    REVIEWING = "reviewing"
    RENDERING = "rendering"
    PUBLISHING = "publishing"
    POSTED = "posted"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class CoverageState(StrEnum):
    UNKNOWN = "unknown"
    INCOMPLETE = "incomplete"
    COMPLETE = "complete"


class DiffState(StrEnum):
    UNSEEN = "unseen"
    COMPLETE = "complete"
    TRUNCATED = "truncated"
    UNAVAILABLE = "unavailable"


class FileSide(StrEnum):
    BASE = "base"
    HEAD = "head"


class FileDomain(StrEnum):
    BACKEND = "backend"
    FRONTEND = "frontend"
    INFRASTRUCTURE = "infrastructure"
    GENERAL = "general"


class ReviewMode(StrEnum):
    NORMAL = "normal"
    MIGRATION = "migration"
    CONFIGURATION = "configuration"
    GENERATED_CONTRACT = "generated-contract"


class ReviewPurpose(StrEnum):
    CODE = "code"
    DOCUMENTATION = "documentation"


_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")


class ReviewDomainError(ValueError):
    """A review value violates the persisted domain contract."""


@dataclass(frozen=True, slots=True)
class ResolvedConfig:
    schema_version: int
    canonical_json: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ReviewSubjectDefinition:
    base_sha: str
    head_sha: str
    policy_revision: str
    resolved_config: ResolvedConfig
    purpose: ReviewPurpose = ReviewPurpose.CODE


@dataclass(frozen=True, slots=True)
class ChangedFileDefinition:
    path: str
    change_status: str
    previous_path: str | None
    domain: FileDomain
    review_mode: ReviewMode


@dataclass(frozen=True, slots=True)
class FileReadDefinition:
    path: str
    side: FileSide
    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class DiffObservation:
    paths: tuple[str, ...]
    state: DiffState
    unavailable_reason: str


@dataclass(frozen=True, slots=True)
class DiffCoverageExample:
    path: str
    revision: str
    state: DiffState
    unavailable_reason: str


@dataclass(frozen=True, slots=True)
class DiffCoverageGroup:
    """Diff coverage of the changed files under one directory."""

    directory: str
    changed: int
    complete: int
    unseen: int
    truncated: int
    unavailable: int

    @property
    def incomplete(self) -> int:
        return self.unseen + self.truncated + self.unavailable


def group_diff_coverage(
    files: Iterable[tuple[str, DiffState]], *, depth: int = 3, limit: int = 10
) -> tuple[DiffCoverageGroup, ...]:
    """Summarise where diffs are incomplete, largest gap first.

    Files are grouped by the first ``depth`` segments of their directory; a
    directory whose diffs are all complete is omitted.
    """
    counts: dict[str, dict[DiffState, int]] = {}
    for path, state in files:
        directory = "/".join(path.split("/")[:-1][:depth])
        states = counts.setdefault(directory, {})
        states[state] = states.get(state, 0) + 1
    groups = (
        DiffCoverageGroup(
            directory=directory,
            changed=sum(states.values()),
            complete=states.get(DiffState.COMPLETE, 0),
            unseen=states.get(DiffState.UNSEEN, 0),
            truncated=states.get(DiffState.TRUNCATED, 0),
            unavailable=states.get(DiffState.UNAVAILABLE, 0),
        )
        for directory, states in counts.items()
    )
    incomplete = sorted(
        (group for group in groups if group.incomplete),
        key=lambda group: (-group.incomplete, group.directory),
    )
    return tuple(incomplete[:limit])


MAX_REVIEW_PARTS = 12
# Part sizes follow the session's context window. This initial empirical policy
# comes from the first split review in production (2026-10-13, reasoning
# xhigh, 500K-token window): 11 parts of 302K-400K diff
# characters peaked at 174K-258K prompt tokens and none compacted.
# The session's prompt before it reads any diff.
PART_SESSION_OVERHEAD_TOKENS = 14_000
# The largest observed (peak prompt - overhead) / part diff characters.
PART_TOKENS_PER_DIFF_CHAR = 0.635
# The preferred part reaches about half the window at that ratio, which matches
# the parts measured above (worst peak 52% of the window).
PART_TARGET_WINDOW_FRACTION = 0.5
# GitHub omits the patch of a very large or binary file. Measured on a 662-file
# production pull request: 48 patch characters per changed line.
MISSING_PATCH_CHARS_PER_LINE = 48
# Listing, request and response framing beyond the patch and escaped paths.
# Measured across 1,000 tiny changes: about 200 chars per file in batches,
# compared with about 650 for an isolated file fetched to fill a gap.
BATCHED_FILE_OVERHEAD_CHARS = 200


def part_sizes(*, context_tokens: int, compaction_tokens: int) -> tuple[int, int]:
    """Preferred total estimate and patch character limit for one session.

    The patch limit uses the compaction threshold. The estimated cost including
    tool calls may exceed it to keep files assigned within MAX_REVIEW_PARTS.
    """

    def diff_chars(tokens: float) -> int:
        return max(
            1,
            int((tokens - PART_SESSION_OVERHEAD_TOKENS) / PART_TOKENS_PER_DIFF_CHAR),
        )

    limit = diff_chars(compaction_tokens)
    return min(limit, diff_chars(context_tokens * PART_TARGET_WINDOW_FRACTION)), limit


def changed_file_diff_size(*, patch_chars: int, changes: int) -> int:
    return patch_chars or max(1, changes * MISSING_PATCH_CHARS_PER_LINE)


def batched_file_overhead(*, path: str, previous_path: str | None, status: str) -> int:
    """Listing, request and response framing in addition to the patch."""
    # The path appears in the index, request and echo, then in two pairs
    # of diff markers. Added/removed files have one /dev/null instead.
    current = len(json.dumps(path, ensure_ascii=False)) - 2
    if previous_path:
        previous = len(json.dumps(previous_path, ensure_ascii=False)) - 2
        paths = 5 * current + 3 * previous
    else:
        paths = (6 if status in {"added", "removed"} else 7) * current
    return BATCHED_FILE_OVERHEAD_CHARS + paths


@dataclass(frozen=True, slots=True)
class ReviewPartPlan:
    """Changed paths per review part, and the paths no part could take."""

    parts: tuple[tuple[str, ...], ...]
    unassigned: tuple[str, ...]


def _pack_in_order(
    files: Sequence[tuple[str, int]],
    patch_limit: int,
    *,
    costs: Mapping[str, int] | None = None,
    budget: int | None = None,
) -> list[tuple[str, ...]]:
    parts: list[tuple[str, ...]] = []
    current: list[str] = []
    used = estimated = 0
    for path, size in files:
        cost = costs[path] if costs is not None else size
        if current and (
            used + size > patch_limit or (budget is not None and estimated + cost > budget)
        ):
            parts.append(tuple(current))
            current, used, estimated = [], 0, 0
        current.append(path)
        used += size
        estimated += cost
    parts.append(tuple(current))
    return parts


def _fill_part_gaps(
    parts: list[tuple[str, ...]],
    ordered: Sequence[tuple[str, int]],
    priority: set[str],
    limit: int,
) -> ReviewPartPlan:
    """Add whole files to spare space without moving an existing assignment."""
    pending = dict(ordered)
    encoder = json.JSONEncoder(ensure_ascii=False)

    def cost(path: str) -> int:
        # One measured listing, request and response add about 650 characters
        # plus the path in the index, request, echo and four diff markers.
        escaped_length = len(encoder.encode(path)) - 2  # Exclude enclosing quotes.
        return pending[path] + 650 + 7 * escaped_length

    selected = [list(part) for part in parts]
    room = [limit] * len(parts)
    for index, part in enumerate(parts):
        for path in part:
            room[index] -= cost(path)
            del pending[path]

    # Deletion preserves the inventory's path order. Keep looking past files
    # too large for any gap, without scanning every part for each such file.
    largest = max(room)
    for path in sorted(pending, key=lambda path: path not in priority):
        if pending[path] > largest:
            continue
        size = cost(path)
        if size > largest:
            continue
        index = next(i for i, available in enumerate(room) if size <= available)
        selected[index].append(path)
        room[index] -= size
        largest = max(room)
        del pending[path]
    return ReviewPartPlan(tuple(tuple(part) for part in selected), tuple(pending))


def _infrastructure_path(path: str) -> bool:
    return path.startswith(".github/") or path in {"compose.yaml", "Dockerfile"}


def _migration_path(path: str) -> bool:
    return "alembic" in path or "migration" in path.lower()


def plan_review_parts(
    files: Iterable[tuple[str, int]],
    *,
    part_target: int,
    part_limit: int,
    max_parts: int = MAX_REVIEW_PARTS,
    overhead: Mapping[str, int] | None = None,
) -> ReviewPartPlan:
    """Split changed files into parts one reviewer session can read.

    ``files`` pairs each changed path with its patch size. Use estimated
    batch overhead to balance sessions without excluding more files.
    Paths are packed in path order unless putting migration and infrastructure
    paths first fits more of them without reducing the file count. Smaller
    files may fill gaps within the selected parts. A file larger than the
    patch limit stays unassigned when the other patches require a split.
    """
    ordered = sorted(files)
    oversized = tuple(path for path, size in ordered if size > part_limit)
    readable = [(path, size) for path, size in ordered if size <= part_limit]
    raw = sum(size for _, size in readable)
    if len(readable) < 2 or (oversized and raw <= part_limit):
        # A split would leave the oversized path out of every part.
        return ReviewPartPlan(parts=(), unassigned=())
    parts = _pack_in_order(readable, part_limit)
    if len(parts) > max_parts:
        priority = {
            path for path, _ in readable
            if _migration_path(path) or _infrastructure_path(path)
        }

        def filled(groups: list[tuple[str, ...]]) -> ReviewPartPlan:
            return _fill_part_gaps(groups, ordered, priority, part_limit)

        def assigned_priority(groups: list[tuple[str, ...]]) -> int:
            return sum(path in priority for group in groups for path in group)

        parts = parts[:max_parts]
        assigned = assigned_priority(parts)
        if assigned == len(priority):
            return filled(parts)

        # Stable within each tier. Keep neighbours together on a tie.
        readable.sort(key=lambda item: item[0] not in priority)
        candidate = _pack_in_order(readable, part_limit)[:max_parts]
        original = filled(parts)
        if candidate == parts:
            return original
        alternative = filled(candidate)
        missing = priority.intersection(original.unassigned)
        other_missing = priority.intersection(alternative.unassigned)

        # Filling gaps can give path order more priority files at the same
        # coverage or better, or more files with the same priority paths.
        path_order_gain = len(alternative.unassigned) - len(original.unassigned)
        if (path_order_gain >= 0 and missing < other_missing) or (
            path_order_gain > 0 and missing == other_missing
        ):
            return original
        if (
            assigned_priority(candidate) > assigned
            and sum(map(len, candidate)) >= sum(map(len, parts))
        ):
            return alternative

        # A shorter or tied prefix can catch up. Only switch if it keeps every
        # priority file the filled path-order plan would have covered.
        if path_order_gain <= 0 and other_missing < missing:
            return alternative
        return original

    # The patch limit is calibrated on real reviews. The estimated cost of
    # tool calls is a balancing target, not a reason to drop assigned paths.
    framing = overhead or {}
    costs = {path: size + framing.get(path, 0) for path, size in readable}
    total = sum(costs.values())
    if total <= part_limit:
        return ReviewPartPlan(parts=(), unassigned=())
    low = max(part_target, -(-total // max_parts))
    high = max(low, max(sum(costs[path] for path in part) for part in parts))
    # The initial patch-only packing is feasible. A larger tool budget never
    # needs more parts in fixed path order, so search for the smallest fit.
    while low < high:
        middle = (low + high) // 2
        if len(_pack_in_order(readable, part_limit, costs=costs, budget=middle)) <= max_parts:
            high = middle
        else:
            low = middle + 1
    parts = _pack_in_order(readable, part_limit, costs=costs, budget=low)
    return ReviewPartPlan(parts=tuple(parts), unassigned=oversized)


@dataclass(frozen=True, slots=True)
class DiffPage:
    """One exposed half-open character range of an exact path diff."""

    path: str
    content_sha256: str
    start_char: int
    end_char: int
    total_chars: int

    def __post_init__(self) -> None:
        resolve_review_path(self.path)
        if re.fullmatch(r"[0-9a-f]{64}", self.content_sha256) is None:
            raise ReviewDomainError("diff page requires a SHA-256 content digest")
        if (
            any(
                isinstance(value, bool)
                for value in (self.start_char, self.end_char, self.total_chars)
            )
            or not 0 <= self.start_char < self.end_char <= self.total_chars < 2**63
        ):
            raise ReviewDomainError("diff page requires a nonempty range within its extent")


def _normalize_json(value: object) -> JsonValue:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ReviewDomainError("resolved_config must contain finite JSON values")
        return value
    if isinstance(value, Mapping):
        raw = cast(Mapping[object, object], value)
        normalized: dict[str, JsonValue] = {}
        for key, item in raw.items():
            if not isinstance(key, str):
                raise ReviewDomainError("resolved_config object keys must be strings")
            normalized[key] = _normalize_json(item)
        return normalized
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        raw_sequence = cast(Sequence[object], value)
        return [_normalize_json(item) for item in raw_sequence]
    raise ReviewDomainError("resolved_config must contain only JSON values")


def _commit_sha(value: str, *, field: str) -> str:
    normalized = value.strip().lower()
    if not _SHA_RE.fullmatch(normalized):
        raise ReviewDomainError(
            f"{field} must be a 40 to 64 character hexadecimal commit SHA"
        )
    return normalized


def _policy_revision(value: str) -> str:
    normalized = " ".join(value.strip().split())
    if not normalized:
        raise ReviewDomainError("policy_revision is required")
    if len(normalized) > 120:
        raise ReviewDomainError("policy_revision exceeds 120 characters")
    return normalized


def resolve_review_path(value: str) -> str:
    """Validate one repository-relative path without changing its identity."""
    if not value or len(value) > 500:
        raise ReviewDomainError("path must contain at most 500 characters")
    if "\x00" in value:
        raise ReviewDomainError("path must not contain NUL")
    if value.startswith("/") or value.endswith("/") or "//" in value:
        raise ReviewDomainError("path must be repository-relative and normalized")
    if "\\" in value or any(part in {".", ".."} for part in value.split("/")):
        raise ReviewDomainError("path must be repository-relative and normalized")
    return value


def classify_file_domain(path: str) -> FileDomain:
    resolved = resolve_review_path(path)
    if resolved.startswith("backend/"):
        return FileDomain.BACKEND
    if resolved.startswith("frontend/"):
        return FileDomain.FRONTEND
    if _infrastructure_path(resolved):
        return FileDomain.INFRASTRUCTURE
    return FileDomain.GENERAL


def classify_review_mode(path: str, change_status: str) -> ReviewMode:
    resolved = resolve_review_path(path)
    if change_status == "removed":
        return ReviewMode.NORMAL
    if _migration_path(resolved):
        return ReviewMode.MIGRATION
    if resolved.endswith((".yaml", ".yml", ".toml", ".json")) or resolved.startswith(
        ".github/"
    ):
        return ReviewMode.CONFIGURATION
    if "generated" in resolved or resolved.endswith(".d.ts"):
        return ReviewMode.GENERATED_CONTRACT
    return ReviewMode.NORMAL


def _bounded_label(
    value: str,
    *,
    field: str,
    limit: int,
) -> str:
    normalized = " ".join(value.strip().split())
    if not normalized:
        raise ReviewDomainError(f"{field} is required")
    if "\x00" in normalized or len(normalized) > limit:
        raise ReviewDomainError(f"{field} exceeds {limit} characters")
    return normalized


def resolve_changed_file(
    *,
    path: str,
    change_status: str,
    previous_path: str | None = None,
    domain: FileDomain = FileDomain.GENERAL,
    review_mode: ReviewMode = ReviewMode.NORMAL,
) -> ChangedFileDefinition:
    """Validate changed-file metadata before a transaction is opened."""
    normalized_status = _bounded_label(
        change_status, field="change_status", limit=40
    )
    return ChangedFileDefinition(
        path=resolve_review_path(path),
        change_status=normalized_status,
        previous_path=(
            resolve_review_path(previous_path) if previous_path else None
        ),
        domain=domain,
        review_mode=review_mode,
    )


def resolve_file_read(
    *,
    path: str,
    side: FileSide,
    start_line: int,
    end_line: int,
) -> FileReadDefinition:
    """Validate one inclusive source-read range before pool checkout."""
    if (
        isinstance(start_line, bool)
        or isinstance(end_line, bool)
        or start_line < 1
        or end_line < start_line
    ):
        raise ReviewDomainError("line range must be positive and inclusive")
    return FileReadDefinition(
        path=resolve_review_path(path),
        side=side,
        start_line=start_line,
        end_line=end_line,
    )


def resolve_diff_reason(state: DiffState, unavailable_reason: str) -> str:
    """Validate the reason attached to one observed diff state."""
    reason = " ".join(unavailable_reason.strip().split())
    if state is DiffState.UNAVAILABLE:
        if not reason or "\x00" in reason or len(reason) > 80:
            raise ReviewDomainError(
                "unavailable diff observation requires a bounded reason"
            )
    elif reason:
        raise ReviewDomainError(
            "unavailable_reason requires unavailable diff state"
        )
    return reason


def resolve_diff_observation(
    *,
    paths: Sequence[str],
    state: DiffState,
    unavailable_reason: str = "",
) -> DiffObservation:
    """Validate one batch of diff evidence before pool checkout."""
    if state is DiffState.UNSEEN:
        raise ReviewDomainError("an observed diff state cannot be unseen")
    resolved_paths = tuple(resolve_review_path(path) for path in paths)
    if len(set(resolved_paths)) != len(resolved_paths):
        raise ReviewDomainError("diff observation contains duplicate paths")
    return DiffObservation(
        paths=resolved_paths,
        state=state,
        unavailable_reason=resolve_diff_reason(state, unavailable_reason),
    )


def resolve_changed_file_count(value: int) -> int:
    """Validate the provider-reported changed-file count."""
    if isinstance(value, bool) or value < 0:
        raise ReviewDomainError("changed_files_reported must be zero or greater")
    return value


def _resolved_config(value: object, *, schema_version: int) -> ResolvedConfig:
    if isinstance(schema_version, bool) or schema_version < 1:
        raise ReviewDomainError("resolved_config_schema_version must be positive")
    normalized = _normalize_json(value)
    if not isinstance(normalized, dict):
        raise ReviewDomainError("resolved_config must be a JSON object")
    canonical_json = json.dumps(
        normalized,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return ResolvedConfig(
        schema_version=schema_version,
        canonical_json=canonical_json,
        sha256=hashlib.sha256(canonical_json.encode("utf-8")).hexdigest(),
    )


def resolve_review_subject(
    *,
    base_sha: str,
    head_sha: str,
    policy_revision: str,
    resolved_config_schema_version: int,
    resolved_config: JsonObject,
    purpose: ReviewPurpose = ReviewPurpose.CODE,
) -> ReviewSubjectDefinition:
    """Validate and freeze the exact subject before a transaction is opened."""
    return ReviewSubjectDefinition(
        purpose=ReviewPurpose(purpose),
        base_sha=_commit_sha(base_sha, field="base_sha"),
        head_sha=_commit_sha(head_sha, field="head_sha"),
        policy_revision=_policy_revision(policy_revision),
        resolved_config=_resolved_config(
            resolved_config,
            schema_version=resolved_config_schema_version,
        ),
    )


def decode_resolved_config(value: str, *, schema_version: int) -> ResolvedConfig:
    """Decode a stored JSON object through the same canonical hash contract."""
    try:
        raw = cast(object, json.loads(value))
    except (TypeError, ValueError) as exc:
        raise ReviewDomainError("stored resolved_config is not valid JSON") from exc
    return _resolved_config(raw, schema_version=schema_version)
