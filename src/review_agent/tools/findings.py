"""Finding-history context and append-only finding observation tools."""

from __future__ import annotations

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
    worker_lease_fence,
)


@worker_lease_fence()
def finding_history(args: dict[str, Any], **context: Any) -> str:
    try:
        source = gateway_source_session(args, context)
        repository, pr_number, _ = pull_request_identity(source)
        raw_paths_value = args.get("paths", [])
        if not isinstance(raw_paths_value, list):
            raise ToolInputError("paths must be an array")
        raw_paths = cast(list[Any], raw_paths_value)
        if len(raw_paths) > capacity.CHANGED_FILE_PAGE_MAX_ITEMS:
            raise ToolInputError(
                f"paths exceeds {capacity.CHANGED_FILE_PAGE_MAX_ITEMS} entries"
            )
        paths = [parse_path(item) for item in raw_paths]
        return output_json(
            review_findings.load_live_context(
                postgres_runtime(),
                review_findings.FindingContextQuery(
                    repository=repository,
                    paths=tuple(paths),
                    pr_number=pr_number,
                )
            )
        )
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
        # Keep the entire inventory for validation even on an incomplete
        # review. Only suggestions need patch bodies after a page is decoded.
        patch_paths: set[str] = set()
        for raw in findings:
            if isinstance(raw, dict):
                candidate = cast(JsonObject, raw)
                path = candidate.get("path")
                if isinstance(path, str) and candidate.get("suggestion") is not None:
                    patch_paths.add(path)
        files = load_changed_files(
            source,
            patch_paths=patch_paths,
            git_files=registered_git_changes(
                source, postgres_runtime(), reported=int(pull.get("changed_files") or 0), pull=pull,
                recheck=lambda: review_run_snapshot(
                    source=source, repository=repository, pr_number=number, phase="reviewing",
                ),
            ),
        ) if findings else []
        changed_by_path = {str(item.get("path", "")): item for item in files}
        finding_objects: list[JsonObject] = []
        for raw_finding in findings:
            if not isinstance(raw_finding, dict):
                raise ToolInputError("each finding must be an object")
            finding = cast(JsonObject, raw_finding)
            finding_objects.append(finding)
            finding_path = parse_path(finding.get("path"))
            if finding_path not in changed_by_path:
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
