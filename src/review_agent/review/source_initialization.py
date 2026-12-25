"""Initialize one leased review's exact source snapshot and changed-file inventory."""

from __future__ import annotations

from collections.abc import Callable, Set
import hashlib
import json
import logging
import zlib
from dataclasses import dataclass
from typing import cast

from .. import capacity
from ..github import changed_files, git_changes, git_snapshot
from ..postgres import coverage, jobs
from . import (
    contract as review_contract,
    parts as review_parts,
    runs as review_runs,
)
from ..domain.diff import ChangedFile
from ..domain.part_locality import patch_imports
from ..domain.review import (
    ReviewRunId,
    ReviewPurpose,
    batched_file_overhead,
    changed_file_diff_size,
    part_sizes,
    plan_review_parts,
    resolve_review_path,
)
from ..domain.model_execution import ModelWindow
from ..domain.review_validation import ReviewValidationError
from ..github.gateway import GitHubGatewayError, GitHubGatewayRejected, GitHubGatewayRetryable
from ..postgres.coverage import FileIndexSummary
from ..postgres.runtime import PostgreSQLRuntime
from .tool_runtime import (
    GatewaySourceSession,
    JsonObject,
    RetryableSourceError,
    SHA_RE,
    ToolInputError,
    pull_request_identity,
    review_run_snapshot,
    run_subject,
    source_error,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InitializedReview:
    repository: str
    pr_number: int
    subject: review_runs.RunSubject
    pull: JsonObject
    file_index: FileIndexSummary
    changed_files_reported: int
    phase: review_runs.RunPhase
    started_at: str
    # Review parts this run already had when the call started.
    parts: int = 0
    # Set when this call split the review: the calling session must stop.
    parts_planned: int = 0


def _page_reader(source: GatewaySourceSession) -> changed_files.RequestFn:
    # ChangedFilePager owns offset-safe enumeration and its honest coverage state.
    # This adapter replaces only the transport with the fixed App gateway operation.
    def request_page(per_page: int, page: int) -> tuple[bytes, bool, dict[str, str]]:
        try:
            result = source.client.get_changed_files_page(
                run_id=source.run_id,
                job_id=source.lease.job_id,
                lease_generation=source.lease.lease_generation,
                per_page=per_page,
                page=page,
            )
        except GitHubGatewayError as exc:
            raise source_error(exc) from exc
        if result.state != "ok":
            raise ToolInputError("GitHub changed-file page is unavailable")
        return result.body, result.truncated, result.headers

    return request_page


def _large_changes(
    source: GatewaySourceSession,
    pull: JsonObject,
    *,
    initial_registration: PostgreSQLRuntime | None = None,
) -> list[ChangedFile] | None:
    if not changed_files.GITHUB_PR_FILES_LIMIT < pull["changed_files"] <= git_snapshot.MAX_FILES:
        return None
    try:
        for field in ("additions", "deletions"):
            count = pull.get(field)
            if type(count) is not int or count < 0:
                raise GitHubGatewayRetryable("large_diff_interrupted")
        packed = source.client.get_large_review_diff(
            run_id=source.run_id, job_id=source.lease.job_id,
            lease_generation=source.lease.lease_generation,
        )
        stream = zlib.decompressobj(wbits=31)
        try:
            raw = stream.decompress(packed, git_snapshot.MAX_DIFF + 1)
        except zlib.error as exc:
            raise GitHubGatewayRetryable("large_diff_interrupted") from exc
        if len(raw) > git_snapshot.MAX_DIFF:
            return None
        if not stream.eof or stream.unused_data:
            raise GitHubGatewayRetryable("large_diff_interrupted")
    except GitHubGatewayError as exc:
        if isinstance(exc, GitHubGatewayRejected) and exc.reason == "large_diff_unavailable":
            return None
        if (
            initial_registration is not None
            and isinstance(exc, GitHubGatewayRetryable)
            and exc.reason in {"large_diff_interrupted", "large_diff_busy"}
        ):
            # A persistent Git failure should still leave the final attempt
            # the ordinary REST prefix. Never change an existing inventory.
            with initial_registration.transaction() as connection:
                job = jobs.require_live_lease(
                    connection, review_run_id=ReviewRunId(source.run_id),
                    job_id=source.lease.job_id, lease_generation=source.lease.lease_generation,
                )
            if job.attempt_count >= job.max_attempts:
                return None
        raise source_error(exc) from exc
    try:
        return git_changes.parse_changes(
            raw, reported=pull["changed_files"], additions=pull["additions"],
            deletions=pull["deletions"],
        )
    except ValueError:
        logger.info("Git comparison did not match the inventory for review %s", source.run_id)
        return None


def require_matching_pull_counts(
    original: JsonObject, current: JsonObject, *, allow_new_line_totals: bool = False,
) -> None:
    for field in ("changed_files", "additions", "deletions"):
        if allow_new_line_totals and field != "changed_files" and field not in original:
            continue
        if current.get(field) != original.get(field):
            raise RetryableSourceError(retry_at=None)


class GitInventoryMismatch(ToolInputError):
    """The registered paths cannot be restored for this exact review."""


def registered_git_changes(
    source: GatewaySourceSession,
    runtime: PostgreSQLRuntime,
    *,
    reported: int,
    pull: JsonObject,
    recheck: Callable[[], JsonObject],
) -> list[ChangedFile] | None:
    """A full inventory beyond the REST ceiling can only come from Git.

    After registration, never fall back to a different set of paths or rename
    pairs, including on another worker after gateway cache eviction.
    """
    if reported <= changed_files.GITHUB_PR_FILES_LIMIT:
        return None
    with runtime.transaction() as connection:
        inventory = coverage.registered_inventory(connection, run_id=ReviewRunId(source.run_id))
    if len(inventory) <= changed_files.GITHUB_PR_FILES_LIMIT:
        return None
    files = _large_changes(source, pull)
    # A cold read may fail precisely because the PR changed. Stop obsolete
    # work before interpreting a mismatch or accepting the restored files.
    require_matching_pull_counts(pull, recheck())
    if (files is None or len(files) != reported or len(files) != len(inventory)
            or any(inventory.get(f["path"]) != (f["status"], f["previous_path"]) for f in files)):
        raise GitInventoryMismatch("could not restore the registered Git comparison")
    return files


def enumerate_changed_file_index(
    source: GatewaySourceSession,
    *,
    reported: int,
    maximum: int = changed_files.GITHUB_PR_FILES_LIMIT,
    track_pages: bool = False,
) -> changed_files.ChangedFileIndex:
    return changed_files.enumerate_changed_files(
        _page_reader(source), reported=reported, max_files=maximum, track_pages=track_pages
    )


def read_matching_pages(
    source: GatewaySourceSession, pages: tuple[changed_files.PageHint, ...],
) -> list[ChangedFile] | None:
    request = _page_reader(source)
    files: list[ChangedFile] = []
    for page in pages:
        entries = changed_files.read_matching_page(request, page)
        if entries is None:
            return None
        files.extend(entries)
    return files


def load_changed_files(
    source: GatewaySourceSession,
    maximum: int = changed_files.GITHUB_PR_FILES_LIMIT,
    *,
    paths: Set[str] | None = None,
    patch_paths: Set[str] = frozenset(),
    planning_window: ModelWindow | None = None,
    git_files: list[ChangedFile] | None = None,
) -> list[JsonObject]:
    """Keep lengths for planning and bodies only for requested suggestions."""
    def context(entry: ChangedFile) -> JsonObject:
        blob_sha = entry["blob_sha"]
        patch_text = entry["patch"] or ""
        is_blob = bool(SHA_RE.fullmatch(blob_sha))
        # GitHub normally supplies the file blob SHA. If it does not, keep a
        # deterministic patch hash as a diagnostic value; the persistence path
        # will fall back to the authoritative PR head SHA for safe suppression.
        context_hash = (
            blob_sha
            if is_blob
            else hashlib.sha256(
                (
                    f"{entry['path']}\n{entry['status']}\n"
                    f"{entry['additions']}\n{entry['deletions']}\n{patch_text}"
                ).encode("utf-8")
            ).hexdigest()
        )
        item: JsonObject = {
            "path": entry["path"],
            "status": entry["status"],
            "previous_path": entry["previous_path"],
            "additions": entry["additions"],
            "deletions": entry["deletions"],
            "changes": entry["changes"],
            "patch_available": bool(patch_text),
            "patch_chars": len(patch_text),
            "patch": entry["patch"] if entry["path"] in patch_paths else None,
            "patch_state": entry["patch_state"],
            "context_hash": context_hash,
            "context_hash_source": "blob" if is_blob else "patch",
        }

        if (
            planning_window is not None and entry["status"] != "removed"
            and entry["path"].endswith(".py")
        ):
            item["imports"] = patch_imports(patch_text)
        return item

    if git_files is not None:
        # Skip import extraction entirely if even the raw Git patches
        # exceed all parts together. The overflow planner cannot use it.
        if planning_window is not None:
            _, limit = _part_sizes(planning_window)
            max_parts = capacity.for_window(planning_window).review_part_limit
            if sum(len(f["patch"] or "") for f in git_files) > max_parts * limit:
                planning_window = None
        # Git parsing and registration already verified the full inventory.
        return [context(entry) for entry in git_files if paths is None or entry["path"] in paths]

    def project(entry: ChangedFile) -> JsonObject | None:
        # Keep one slot per REST item until the pager has chosen a complete pass.
        if paths is not None and resolve_review_path(entry["path"]) not in paths:
            return None
        return context(entry)

    files, _ = changed_files.collect_changed_files(
        _page_reader(source), project, max_files=maximum
    )
    return [item for item in files if item is not None]


def _part_sizes(window: ModelWindow) -> tuple[int, int]:
    return part_sizes(
        context_tokens=window.context_tokens,
        compaction_tokens=window.compaction_tokens,
    )


def _split_large_review(
    source: GatewaySourceSession,
    runtime: PostgreSQLRuntime,
    inventory: list[JsonObject],
    window: ModelWindow,
) -> int:
    """Split a review too large for one session; return the number of parts."""
    target, limit = _part_sizes(window)
    plan = plan_review_parts(
        (
            (
                str(item["path"]),
                changed_file_diff_size(
                    patch_chars=item["patch_chars"],
                    changes=int(item.get("changes") or 0),
                ),
            )
            for item in inventory
        ),
        part_target=target,
        part_limit=limit,
        max_parts=capacity.for_window(window).review_part_limit,
        imports={item["path"]: item["imports"] for item in inventory if "imports" in item},
        overhead={
            item["path"]: batched_file_overhead(
                path=item["path"], previous_path=item.get("previous_path"), status=item["status"]
            )
            for item in inventory
        },
    )
    planned = review_parts.split_review(
        runtime, run_id=ReviewRunId(source.run_id), lease=source.lease, plan=plan
    )
    if planned:
        # Unassigned files stay unseen and the published review reports partial
        # coverage for them.
        logger.info(
            "Review run %s split into %s parts for a %s-token window "
            "(target %s estimated chars, patch limit %s chars), %s changed files unassigned",
            source.run_id,
            planned,
            window.context_tokens,
            target,
            limit,
            len(plan.unassigned),
        )
    return planned


def initialize_review(
    source: GatewaySourceSession,
    runtime: PostgreSQLRuntime,
    installed_contract: review_contract.ReviewContract,
    *,
    pull_identity: tuple[str, int, JsonObject] | None = None,
    split_window: ModelWindow | None = None,
) -> InitializedReview:
    """Validate and resume source collection without invoking a model or graph.

    ``split_window`` is set by the main session of a code review: its first
    initialization is the one point where a large review is split into parts
    sized for that window.
    """
    repository, number, pull = pull_identity or pull_request_identity(source)
    subject = run_subject(repository=repository, pr_number=number, run_id=source.run_id)
    persisted = review_runs.load_live_run_state(runtime, subject)
    review_contract.require_matching_execution_contract(
        cast(JsonObject, json.loads(persisted.resolved_config.canonical_json)),
        installed_contract,
    )

    def snapshot(phase: review_runs.RunPhase) -> JsonObject:
        return review_run_snapshot(
            source=source, repository=repository, pr_number=number, phase=phase, runtime=runtime,
        )

    def recheck_counts(original: JsonObject, phase: review_runs.RunPhase) -> JsonObject:
        current = snapshot(phase)
        require_matching_pull_counts(original, current)
        return current

    def inventory(
        original: JsonObject, phase: review_runs.RunPhase, git_files: list[ChangedFile] | None,
    ) -> tuple[list[JsonObject], JsonObject]:
        planning_window = split_window if phase == "fetching_pr" else None
        if git_files is not None:
            return load_changed_files(source, git_files=git_files, planning_window=planning_window), original
        # REST pages follow the PR number, not a pinned revision. Check the
        # subject even on malformed data before blaming this review for it.
        reported = original.get("changed_files")
        if type(reported) is not int or reported < 0:
            raise RetryableSourceError(retry_at=None)
        try:
            if reported == 0:
                # The normal pager may skip an oversized entry. Require an
                # explicit empty list before registering an empty review.
                raw, truncated, _ = _page_reader(source)(1, 1)
                empty = not truncated and json.loads(raw.decode("utf-8")) == []
                current = recheck_counts(original, phase)
                if not empty:
                    raise RetryableSourceError(retry_at=None)
                return [], current
            files = load_changed_files(
                source, maximum=min(reported + 1, changed_files.GITHUB_PR_FILES_LIMIT),
                planning_window=planning_window,
            )
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            recheck_counts(original, phase)
            raise RetryableSourceError(retry_at=None) from exc
        except ReviewValidationError:
            recheck_counts(original, phase)
            raise
        current = recheck_counts(original, phase)
        if len(files) > reported:
            raise RetryableSourceError(retry_at=None)
        return files, current

    phase = persisted.phase
    pull = snapshot(phase)
    if phase == "accepted":
        review_runs.advance_live_phase(runtime, subject, "fetching_pr")
        phase = "fetching_pr"

    file_index = persisted.file_index
    files: list[JsonObject] | None = None
    # Once planning is over, another listing cannot extend a capped inventory.
    # A shorter pass can still recover. Neither case proves complete coverage.
    reported_count = file_index.changed_files_reported
    capped = (
        phase == "collecting_diff"
        and file_index.changed_files_registered == changed_files.GITHUB_PR_FILES_LIMIT
        and reported_count is not None
        and reported_count > file_index.changed_files_registered
        and pull.get("changed_files") == reported_count
    )
    if not file_index.registration_complete and not capped and phase in {
        "fetching_pr", "collecting_diff",
    }:
        git_files = None
        if (
            persisted.purpose is ReviewPurpose.CODE
            and not file_index.changed_files_registered
            and changed_files.GITHUB_PR_FILES_LIMIT < pull.get("changed_files", 0) <= git_snapshot.MAX_FILES
        ):
            git_files = _large_changes(source, pull, initial_registration=runtime)
            # Before the first REST page, GitHub may supply a missing line
            # total. Once we have read any files, all counts must stay fixed.
            current = snapshot(phase)
            require_matching_pull_counts(pull, current, allow_new_line_totals=git_files is None)
            pull = current
        files, pull = inventory(pull, phase, git_files)
        del git_files
        changed_files_reported = int(pull["changed_files"])
        file_index = review_runs.register_live_changed_files(
            runtime,
            subject,
            lease=source.lease,
            files=cast(list[dict[str, object]], files),
            changed_files_reported=changed_files_reported,
        )
    else:
        changed_files_reported = reported_count or 0

    if phase == "fetching_pr":
        # A split releases the calling session's lease, so nothing may follow it.
        planned = 0
        if split_window is not None:
            if files is None:
                git_files = registered_git_changes(
                    source, runtime, reported=changed_files_reported, pull=pull,
                    recheck=lambda: snapshot("fetching_pr"),
                )
                files, pull = inventory(pull, phase, git_files)
                del git_files
            planned = _split_large_review(source, runtime, files, split_window)
        if planned:
            return InitializedReview(
                repository=repository,
                pr_number=number,
                subject=subject,
                pull=pull,
                file_index=file_index,
                changed_files_reported=changed_files_reported,
                phase="collecting_diff",
                started_at=persisted.started_at,
                parts_planned=planned,
            )
        review_runs.advance_live_phase(runtime, subject, "collecting_diff")
        phase = "collecting_diff"

    return InitializedReview(
        repository=repository,
        pr_number=number,
        subject=subject,
        pull=pull,
        file_index=file_index,
        changed_files_reported=changed_files_reported,
        phase=phase,
        started_at=persisted.started_at,
        parts=persisted.parts,
    )
