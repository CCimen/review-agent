"""Finding-history context and append-only finding observation tools."""

from __future__ import annotations

from hashlib import sha256
from typing import Any, cast

from .. import capacity
from ..review import (
    findings as review_findings,
    parts as review_parts,
    runs as review_runs,
)
from . import parts as part_tools
from ..domain.finding import FindingDomainError
from ..domain.review import ReviewRunId
from ..github.gateway import GitHubGatewayError
from ..postgres import findings as postgres_findings, jobs as postgres_jobs
from ..postgres.runtime import PostgreSQLRuntimeError
from ..review.source_initialization import load_changed_files, registered_git_changes
from ..review.tool_runtime import (
    JsonObject,
    ReviewRunTerminal,
    ToolInputError,
    error_output,
    gateway_source_session,
    output_json,
    parse_path,
    postgres_runtime,
    pull_request_identity,
    pull_head_sha,
    review_run_snapshot,
    run_subject,
    run_terminal_payload,
    session_part,
    source_error,
    worker_lease_fence,
)


def _history_page(
    history: review_findings.FindingHistoryContext, *, run_id: int, cursor: object
) -> str:
    """Keep whole findings and reject continuation across changes to the evidence."""
    limits = capacity.current()
    limit = min(limits.result_max_chars, limits.response_max_chars)
    raw = output_json(history)
    if cursor is None and len(raw) <= limit:
        return raw

    # Decisions or prior publications may have changed between tool calls.
    stamp = sha256(f"{run_id}:{raw}".encode())

    def continuation(position: int) -> str:
        key = stamp.copy()
        key.update(f":{position}".encode())
        return f"{key.hexdigest()}:{position}"

    sections = ("repeat_review_findings", "recent_findings", "historical_suppressions")
    items = [(key, item) for key in sections for item in history[key]]
    start = 0
    if cursor is not None:
        offset = cursor.partition(":")[2] if isinstance(cursor, str) else ""
        if len(offset) <= len(str(len(items))) and offset.isdecimal():
            start = int(offset)
        if not 0 < start < len(items) or cursor != continuation(start):
            raise ToolInputError("invalid cursor or changed history; restart without cursor")

    # Reserve the actual cursor size, without re-encoding growing pages.
    page: JsonObject = dict(history)
    for key in sections:
        page[key] = []
    page["next_cursor"] = None
    room = limit - len(output_json(page))
    if room < 0:
        raise ToolInputError("history paths exceed the result limit; request fewer paths")
    for pos in range(start, len(items)):
        key, item = items[pos]
        room -= len(output_json(item)) + bool(page[key])
        following = continuation(pos + 1) if pos + 1 < len(items) else None
        if room >= len(output_json(following)) - len("null"):
            page[key].append(item)
            continue
        if pos > start:
            page["next_cursor"] = continuation(pos)
            break
        # A single escaped entry can exceed even an otherwise empty page.
        # Keep its identity separate from the evidence and advance past it.
        page["oversized_entry"] = {
            "section": key,
            "fingerprint": item["fingerprint"],
            "local_reference": item.get("local_reference"),
            "warning": "Evidence exceeds this page. Leave unverified findings not_checked.",
        }
        page["next_cursor"] = following
        if len(output_json(page)) > limit:
            raise ToolInputError("history paths exceed the result limit; request fewer paths")
        break
    return output_json(page)


@worker_lease_fence()
def finding_history(args: dict[str, Any], **context: Any) -> str:
    try:
        source = gateway_source_session(args, context)
        raw_paths_value = args.get("paths", [])
        if not isinstance(raw_paths_value, list):
            raise ToolInputError("paths must be an array")
        raw_paths = cast(list[Any], raw_paths_value)
        if len(raw_paths) > capacity.CHANGED_FILE_PAGE_MAX_ITEMS:
            raise ToolInputError(
                f"paths exceeds {capacity.CHANGED_FILE_PAGE_MAX_ITEMS} entries"
            )
        scope = args.get("scope")
        if scope not in (None, "prior", "paths"):
            raise ToolInputError("scope must be prior or paths")
        part = session_part(context)
        if not raw_paths and (scope == "paths" or (part and scope is None)):
            raise ToolInputError("path history requires at least one changed path")
        if scope == "prior" and (part or raw_paths):
            raise ToolInputError("prior history requires the main session and an empty paths array")
        cursor = args.get("cursor")
        if cursor is None:
            repository, pr_number, _ = pull_request_identity(source)
        else:
            # Authorize each page without fetching the same live PR from GitHub.
            try:
                identity = source.client.get_review_identity(
                    run_id=source.run_id, job_id=source.lease.job_id,
                    lease_generation=source.lease.lease_generation,
                )
            except GitHubGatewayError as exc:
                raise source_error(exc) from exc
            repository, pr_number = identity.repository, identity.pr_number
        history = review_findings.load_live_context(
            postgres_runtime(),
            review_findings.FindingContextQuery(
                repository=repository,
                paths=tuple(parse_path(item) for item in raw_paths),
                pr_number=None if part or scope == "paths" else pr_number,
                include_recent=scope != "prior",
            ),
        )
        return _history_page(history, run_id=source.run_id, cursor=cursor)
    except (
        ToolInputError,
        review_findings.ReviewFindingError,
        PostgreSQLRuntimeError,
    ) as exc:
        return error_output(exc)
    except Exception:
        return error_output("unexpected memory read failure")


@worker_lease_fence()
def record_review_findings(args: dict[str, Any], **context: Any) -> str:
    try:
        source = gateway_source_session(args, context)
        repository, number, initial_pull = pull_request_identity(source)
        run_id = source.run_id
        findings_value = args.get("findings", [])
        if not isinstance(findings_value, list):
            raise ToolInputError("findings must be an array")
        findings = cast(list[Any], findings_value)

        # The run owner matches this pull to the run's snapshot: a push after the
        # review started supersedes the run instead of failing it. Recording also
        # reaches reviewing for a session that read only diffs.
        pull = review_run_snapshot(
            source=source,
            repository=repository,
            pr_number=number,
            phase="reviewing",
            observed_pull=initial_pull,
        )
        head_sha = pull_head_sha(pull)
        review_findings.validate_finding_count(len(findings))
        # Render validation may send the same run back for a bounded finding
        # correction; reopen that exact lifecycle edge.
        review_runs.reopen_live_finding_collection(
            postgres_runtime(),
            run_subject(
                repository=repository,
                pr_number=number,
                run_id=run_id,
            ),
            expected_head_sha=head_sha,
        )
        finding_objects: list[JsonObject] = []
        paths: set[str] = set()
        patch_paths: set[str] = set()
        for raw in findings:
            if not isinstance(raw, dict):
                raise ToolInputError("each finding must be an object")
            finding = cast(JsonObject, raw)
            finding_objects.append(finding)
            path = parse_path(finding.get("path"))
            paths.add(path)
            if finding.get("suggestion") is not None:
                patch_paths.add(path)

        files = load_changed_files(
            source,
            paths=paths,
            patch_paths=patch_paths,
            git_files=registered_git_changes(
                source, postgres_runtime(), reported=int(pull.get("changed_files") or 0), pull=pull,
                recheck=lambda: review_run_snapshot(
                    source=source, repository=repository, pr_number=number, phase="reviewing",
                ),
            ),
        ) if findings else []
        changed_by_path = {str(item.get("path", "")): item for item in files}
        if not paths.issubset(changed_by_path):
            raise ToolInputError(
                "every recorded finding must point to a changed pull-request file"
            )

        changed_file_records = tuple(
            review_findings.ChangedFileContext(
                path=path,
                context_hash=str(item.get("context_hash", "")),
                context_hash_source=str(item.get("context_hash_source", "")),
                patch=(
                    patch_value
                    if isinstance((patch_value := item.get("patch")), str)
                    else None
                ),
            )
            for path, item in changed_by_path.items()
        )
        def load_head_file(path: str, start_line: int, end_line: int) -> str | None:
            try:
                page = source.client.get_review_file_page(
                    run_id=source.run_id,
                    job_id=source.lease.job_id,
                    lease_generation=source.lease.lease_generation,
                    path=path,
                    side="head",
                    start_line=start_line,
                    max_lines=end_line - start_line + 1,
                    max_chars=capacity.DEFAULT_RESULT_MAX_CHARS,
                )
                expected_lines = end_line - start_line + 1
                if (
                    page.state != "ok"
                    or page.revision != head_sha
                    or page.partial_line
                    or page.complete_lines != expected_lines
                ):
                    return None
                numbered = page.content.splitlines()
                if len(numbered) != expected_lines:
                    return None
                trusted: list[str] = []
                for line_number, line in enumerate(numbered, start=start_line):
                    prefix = f"{line_number}: "
                    if not line.startswith(prefix):
                        return None
                    trusted.append(line[len(prefix) :])
                return "\n".join(trusted)
            except (ToolInputError, GitHubGatewayError):
                return None

        if session_part(context):
            return part_tools.stage_part(
                source,
                head_sha=head_sha,
                findings=finding_objects,
                changed_files=changed_file_records,
                raw_notes=args.get("part_notes"),
            )
        unread = review_parts.unread_reports(
            postgres_runtime(), run_id=ReviewRunId(run_id), lease=source.lease
        )
        if unread:
            return output_json(part_tools.unread_reports_payload(run_id, unread))
        result = review_findings.record_live_findings(
            postgres_runtime(),
            run_id=ReviewRunId(run_id),
            head_sha=head_sha,
            raw_findings=finding_objects,
            changed_files=changed_file_records,
            head_file_loader=load_head_file,
        )
        return output_json(
            {
                "recorded": [
                    {
                        "finding_id": item.finding_id,
                        "occurrence_id": item.occurrence_id,
                        "fingerprint": item.fingerprint,
                        "fingerprint_short": item.fingerprint[:12],
                        "local_reference": item.local_reference,
                        "context_hash": item.context_hash,
                        "suppressed": item.suppressed,
                        "decision": item.decision,
                        "suggestion_status": item.suggestion_status,
                    }
                    for item in result.items
                ],
                "suggestions_recorded": result.suggestions_recorded,
                "instruction": (
                    "Omit every item whose suppressed field is true. Use fingerprint_short "
                    "only in hidden review metadata for each published item; do not put "
                    "fingerprints in the visible review body. An omitted optional suggestion "
                    "does not invalidate its finding; continue to delivery and leave that "
                    "finding in the coding-agent brief."
                ),
            }
        )
    except ReviewRunTerminal as terminal:
        return output_json(run_terminal_payload(terminal.run_id, terminal.failure_code))
    except (
        ToolInputError,
        review_findings.ReviewFindingError,
        # Name the rejected field so the reviewer can correct the finding.
        FindingDomainError,
        postgres_findings.FindingStoreError,
        review_parts.ReviewPartError,
        review_runs.ReviewRunError,
        postgres_jobs.ReviewJobError,
        PostgreSQLRuntimeError,
    ) as exc:
        return error_output(exc)
    except Exception:
        return error_output("unexpected memory write failure")
