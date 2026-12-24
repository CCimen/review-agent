"""Deterministic review validation and publication handoff tool."""

from __future__ import annotations

from typing import Any

from ..domain import failure_codes
from .. import settings
from . import parts as part_tools
from ..review import diff_cache, parts as review_parts, runs as review_runs
from ..publication import planner as publication_planner, publish
from ..domain.review import ReviewRunId
from ..postgres.coverage import CoverageSummary
from ..postgres.jobs import ReviewJobLeaseLost
from ..postgres.runtime import PostgreSQLRuntimeError, TRANSIENT_DATABASE_ERRORS
from ..review.tool_runtime import (
    LEASE_LOST_MESSAGE,
    SourceLeaseLost,
    ReviewRunTerminal,
    ToolInputError,
    RetryableSourceError,
    GatewaySourceSession,
    error_output,
    gateway_source_session,
    mark_run_failed,
    tool_failure_detail,
    output_json,
    postgres_runtime,
    pull_request_identity,
    review_run_snapshot,
    run_subject,
    run_terminal_payload,
    session_part,
    worker_lease_fence,
)


def _recoverable_diff_gap(coverage: CoverageSummary) -> int:
    """Count registered paths Hermes can still diff-review before delivery."""
    if (
        not coverage.registration_complete
        or coverage.changed_files_reported != coverage.changed_files_registered
    ):
        return 0
    return coverage.unseen_paths


@worker_lease_fence()
def review_deliver(args: dict[str, Any], **context: Any) -> str:
    repository = ""
    number = 0
    run_id = 0
    source: GatewaySourceSession | None = None
    if session_part(context):
        return error_output(
            "this session reviews one part of the pull request; finish it with "
            "review_agent_memory_record and stop"
        )
    try:
        source = gateway_source_session(args, context)
        repository, number, initial_pull = pull_request_identity(source)
        run_id = source.run_id

        persisted = review_runs.load_live_run_state(
            postgres_runtime(),
            run_subject(
                repository=repository,
                pr_number=number,
                run_id=run_id,
            ),
        )
        # Advancing to rendering consumes the single coverage recovery attempt.
        # Read first so a transient database failure cannot skip that request.
        coverage = None
        if not persisted.parts and persisted.phase not in {"rendering", "publishing"}:
            coverage = review_runs.summarize_coverage(postgres_runtime(), ReviewRunId(run_id))
        # Validate the pull before returning a gap or preparing publication.
        review_run_snapshot(
            source=source,
            repository=repository,
            pr_number=number,
            # A frozen publication plan is already in the publishing phase and
            # can be replayed idempotently after a worker reclaim.
            phase=(
                "publishing" if persisted.phase == "publishing" else "rendering"
            ),
            # A push after the review started supersedes the run.
            observed_pull=initial_pull,
        )
        if persisted.parts:
            unread = review_parts.unread_reports(
                postgres_runtime(), run_id=ReviewRunId(run_id), lease=source.lease
            )
            if unread:
                return output_json(
                    part_tools.unread_reports_payload(run_id, unread)
                )
        elif coverage is not None:
            recoverable_paths = _recoverable_diff_gap(coverage)
            if recoverable_paths:
                return output_json(
                    {
                        "stage": "validation_failed",
                        "published": False,
                        "retryable": True,
                        "run_id": run_id,
                        "error": (
                            f"{recoverable_paths} registered changed path(s) "
                            "have not been diff-reviewed"
                        ),
                        "changed_paths_registered": (
                            coverage.changed_files_registered
                        ),
                        "changed_paths_with_complete_diff": (
                            coverage.changed_paths_with_complete_diff
                        ),
                        "changed_paths_unseen": coverage.unseen_paths,
                        "next_action": (
                            "Page review_agent_pr_files with diff_state unseen. Pass "
                            "each page's paths to review_agent_pr_diff in paths "
                            "batches and follow deferred, exact-path, and "
                            "continuation outcomes. Examine what they show, then "
                            "call review_agent_deliver again with this same run_id."
                        ),
                    }
                )
        configured = settings.ReviewAgentSettings.from_environment()
        prepared = publish.prepare_review_publication(
            postgres_runtime(),
            run_id=run_id,
            previous_verdicts=args.get("previous_verdicts"),
            finding_relationships=args.get("finding_relationships"),
            feedback_enabled=configured.feedback_enabled,
            max_comment_bytes=configured.publish_max_bytes,
            delivery_max_attempts=configured.publication_max_attempts,
            review_job_id=source.lease.job_id,
            review_lease_generation=source.lease.lease_generation,
        )
        diff_cache.snapshots.release_run(run_id)
        return output_json(
            {
                "stage": "queued_for_publication",
                "published": False,
                "run_id": run_id,
                "publication_id": prepared.publication_id,
                "delivery_status": "generated",
                "findings_count": prepared.findings_count,
                "suggestions_count": prepared.suggestions_count,
                "resolved_count": prepared.resolved_count,
                "ignored_previous_verdicts": list(
                    prepared.ignored_previous_verdicts
                ),
            }
        )
    except ReviewRunTerminal as terminal:
        return output_json(run_terminal_payload(terminal.run_id, terminal.failure_code))
    except (ReviewJobLeaseLost, SourceLeaseLost):
        return error_output(LEASE_LOST_MESSAGE)
    except TRANSIENT_DATABASE_ERRORS:
        return error_output(RetryableSourceError(retry_at=None, message="Review storage is temporarily busy"))
    except publication_planner.PublicationPlanningError as exc:
        if repository and number and run_id:
            if source is None:
                return error_output("review source session is unavailable")
            try:
                review_run_snapshot(
                    source=source,
                    repository=repository,
                    pr_number=number,
                    phase="rendering",
                )
            except ReviewRunTerminal as terminal:
                return output_json(run_terminal_payload(terminal.run_id, terminal.failure_code))
            except (
                ToolInputError,
                review_runs.ReviewRunError,
                PostgreSQLRuntimeError,
            ) as phase_error:
                return error_output(phase_error)
            return output_json(
                {
                    "stage": "validation_failed",
                    "published": False,
                    "retryable": True,
                    "run_id": run_id,
                    "error": str(exc),
                    "next_action": (
                        "Align finding_relationships and previous_verdicts with the recorded findings. Re-record "
                        "any omitted still-current finding or use not_checked when it "
                        "was not rechecked, then call review_agent_deliver again with "
                        "this same run_id."
                    ),
                }
            )
        return error_output(exc)
    except RetryableSourceError as exc:
        return error_output(exc)
    except (
        ToolInputError,
        review_runs.ReviewRunError,
        PostgreSQLRuntimeError,
    ) as exc:
        if source is not None and repository and number:
            mark_run_failed(
                repository=repository,
                pr_number=number,
                run_id=source.run_id,
                lease=source.lease,
                failure_code=failure_codes.REVIEW_DELIVER_ERROR,
                failure_detail=tool_failure_detail(exc),
            )
        return error_output(exc)
    except Exception as exc:
        if source is not None and repository and number:
            mark_run_failed(
                repository=repository,
                pr_number=number,
                run_id=source.run_id,
                lease=source.lease,
                failure_code=failure_codes.UNEXPECTED_REVIEW_DELIVER_FAILURE,
                failure_detail=tool_failure_detail(exc),
            )
        return error_output("unexpected review-deliver failure")
