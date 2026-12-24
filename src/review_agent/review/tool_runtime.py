"""Shared runtime and lifecycle adapters for model-facing review tools."""

from __future__ import annotations

import atexit
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
import json
import logging
import re
import threading
from typing import Any, Callable, TypeVar, cast

from .. import capacity, settings
from ..domain import failure_codes, review_validation
from ..domain.model_execution import ModelWindow
from . import contract as review_contract, runs as review_runs
from ..domain.review import ReviewDomainError, ReviewRunId, resolve_review_path
from ..github.gateway import (
    GitHubGatewayError,
    GitHubGatewayRejected,
    GitHubGatewayRetryable,
)
from ..github.gateway_client import ReviewGitHubGatewayClient
from ..postgres import jobs as postgres_jobs
from ..postgres.runtime import (
    PostgreSQLRuntime,
    PostgreSQLRuntimeError,
    PostgreSQLRuntimeRole,
)

SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
JsonObject = dict[str, Any]
ApplicationResult = TypeVar("ApplicationResult")
_process_runtime: PostgreSQLRuntime | None = None
_process_runtime_lock = threading.Lock()
logger = logging.getLogger(__name__)
ReviewRunTerminal = review_runs.ReviewRunTerminal
_REVIEW_PART = "review_part"
_MODEL_WINDOW = "model_window"


class ToolInputError(ValueError):
    pass


class RetryableSourceError(ToolInputError):
    """A source read failed without invalidating the review snapshot."""

    def __init__(self, *, retry_at: datetime | None) -> None:
        super().__init__("GitHub source read is temporarily unavailable")
        self.retry_at = retry_at


# One window per admitted execution, so every tool call of a session uses the
# value resolved once at admission. Admission registers it after its commit; the
# engine handler's confirmed return removes it, whether or not the completion
# is then recorded. The registry lives in the process that runs the tools.
_execution_windows: dict[tuple[int, int], ModelWindow] = {}
_execution_windows_lock = threading.Lock()


def register_execution_window(
    job_id: int, lease_generation: int, window: ModelWindow
) -> None:
    with _execution_windows_lock:
        _execution_windows[(job_id, lease_generation)] = window


def release_execution_window(job_id: int, lease_generation: int) -> None:
    with _execution_windows_lock:
        _execution_windows.pop((job_id, lease_generation), None)


def execution_window(job_id: int, lease_generation: int) -> ModelWindow:
    with _execution_windows_lock:
        window = _execution_windows.get((job_id, lease_generation))
    if window is None:
        raise ToolInputError("this review execution was not admitted by this runtime")
    return window


def worker_lease_fence(
    *, run_id_field: str = "run_id"
) -> Callable[[Callable[..., str]], Callable[..., str]]:
    """Fence each mutable tool entry against the worker's current lease."""

    def decorate(handler: Callable[..., str]) -> Callable[..., str]:
        @wraps(handler)
        def fenced(args: dict[str, Any], **context: Any) -> str:
            try:
                lease = postgres_jobs.WorkerLeaseSession.parse(
                    context.get("session_id")
                )
                if lease is None:
                    raise postgres_jobs.ReviewJobError(
                        "a live review worker lease is required"
                    )
                run_id = _positive_id(args.get(run_id_field), field=run_id_field)
                with postgres_runtime().transaction() as connection:
                    job = postgres_jobs.require_live_lease(
                        connection,
                        job_id=lease.job_id,
                        review_run_id=ReviewRunId(run_id),
                        lease_generation=lease.lease_generation,
                    )
                window = execution_window(lease.job_id, lease.lease_generation)
            except (
                ToolInputError,
                postgres_jobs.ReviewJobError,
                PostgreSQLRuntimeError,
            ) as exc:
                return error_output(f"{exc}; stop this review turn")
            except Exception:
                logger.exception("Worker lease verification failed unexpectedly")
                return error_output(
                    "worker lease could not be verified; stop this review turn"
                )
            with capacity.execution(capacity.for_window(window)):
                return handler(
                    args, **{**context, _REVIEW_PART: job.part, _MODEL_WINDOW: window}
                )

        return fenced

    return decorate


def session_window(context: dict[str, Any]) -> ModelWindow:
    """The window admitted for the calling session's execution.

    The lease fence takes it from the execution's admission, never from the model.
    """
    window = context.get(_MODEL_WINDOW)
    if not isinstance(window, ModelWindow):
        raise ToolInputError("the review execution's model window is unavailable")
    return window


def session_part(context: dict[str, Any]) -> int:
    """The review part of the calling session; zero is the review's main session.

    The lease fence takes it from the leased job, never from the model.
    """
    part = context.get(_REVIEW_PART)
    return part if type(part) is int and part > 0 else 0


def output_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def error_output(message: str | Exception) -> str:
    if isinstance(message, RetryableSourceError):
        return output_json({
            "error": str(message),
            "retryable": True,
            "retry_at": message.retry_at.isoformat() if message.retry_at else None,
            "next_action": (
                "The review remains open. Do not publish an empty result because this read failed. "
                "Stop this turn if a retry time is supplied or the failure persists."
            ),
        })
    return output_json({"error": str(message)})


def _positive_id(raw: Any, *, field: str) -> int:
    if isinstance(raw, bool):
        raise ToolInputError(f"{field} must be a positive integer")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ToolInputError(f"{field} must be a positive integer") from exc
    if value < 1:
        raise ToolInputError(f"{field} must be a positive integer")
    return value


def parse_path(raw: Any, *, required: bool = True) -> str:
    if not required and (raw is None or raw == ""):
        return ""
    if not isinstance(raw, str):
        raise ToolInputError("path must be text")
    try:
        return resolve_review_path(raw)
    except ReviewDomainError as exc:
        raise ToolInputError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class GatewaySourceSession:
    run_id: int
    lease: postgres_jobs.WorkerLeaseSession
    client: ReviewGitHubGatewayClient
    graph_proof: str = field(repr=False)

    @classmethod
    def for_live_lease(
        cls, runtime: PostgreSQLRuntime, *, run_id: int, lease: postgres_jobs.WorkerLeaseSession,
        client: ReviewGitHubGatewayClient,
    ) -> GatewaySourceSession:
        try:
            with runtime.transaction() as connection:
                access = postgres_jobs.require_source_access(
                    connection, review_run_id=ReviewRunId(run_id),
                    job_id=lease.job_id, lease_generation=lease.lease_generation,
                )
        except postgres_jobs.ReviewJobError as exc:
            raise ToolInputError("review source lease is no longer current") from exc
        return cls(run_id, lease, client.for_review_source(access.review), access.graph)


def gateway_source_session(
    args: dict[str, Any],
    context: dict[str, Any],
    *,
    run_id_field: str = "run_id",
) -> GatewaySourceSession:
    run_id = _positive_id(args.get(run_id_field), field=run_id_field)
    lease = postgres_jobs.WorkerLeaseSession.parse(context.get("session_id"))
    if lease is None:
        raise ToolInputError("a live review worker lease is required")
    try:
        base_url = settings.ReviewAgentSettings.from_environment().github_gateway_url
        client = ReviewGitHubGatewayClient(base_url)
    except (settings.SettingsError, GitHubGatewayError) as exc:
        raise ToolInputError(str(exc)) from exc
    return GatewaySourceSession.for_live_lease(
        postgres_runtime(), run_id=run_id, lease=lease, client=client,
    )


def source_error(exc: GitHubGatewayError) -> ToolInputError:
    if isinstance(exc, GitHubGatewayRetryable):
        return RetryableSourceError(retry_at=exc.retry_at)
    if isinstance(exc, GitHubGatewayRejected) and exc.reason == "review_job_lease_lost":
        return ToolInputError("review worker lease is no longer current; stop this review turn")
    if isinstance(exc, GitHubGatewayRejected) and exc.reason == "repository_not_authorized":
        return ToolInputError("repository access is no longer enabled for this review")
    return ToolInputError("GitHub source read could not be completed")


def installed_review_contract() -> review_contract.ReviewContract:
    try:
        installed = review_contract.load_installed_contract()
    except review_contract.ReviewContractError as exc:
        raise ToolInputError(str(exc)) from exc
    configured = settings.ReviewAgentSettings.from_environment()
    if installed.profile != configured.profile:
        raise ToolInputError("configured profile does not match the installed reviewer")
    return installed


def postgres_runtime() -> PostgreSQLRuntime:
    """Open and cache one healthy reviewer pool; failed opens are never cached."""
    global _process_runtime
    if _process_runtime is not None:
        return _process_runtime
    with _process_runtime_lock:
        if _process_runtime is not None:
            return _process_runtime
        configured = settings.ReviewAgentSettings.from_environment()
        installed_review_contract()
        candidate = PostgreSQLRuntime(
            configured.postgres_database_url,
            role=PostgreSQLRuntimeRole.REVIEWER,
        )
        candidate.open()
        from ..postgres.deployment_settings import apply_at_startup
        try:
            apply_at_startup(candidate, "reviewer")
        except Exception:
            candidate.close()
            raise
        _process_runtime = candidate
        return candidate


def _close_postgres_runtime() -> None:
    global _process_runtime
    with _process_runtime_lock:
        runtime, _process_runtime = _process_runtime, None
    if runtime is not None:
        runtime.close()


atexit.register(_close_postgres_runtime)


def json_object_or_empty(value: Any) -> JsonObject:
    return cast(JsonObject, value) if isinstance(value, dict) else {}


def pull_request_identity(source: GatewaySourceSession) -> tuple[str, int, JsonObject]:
    try:
        result = source.client.get_review_pull(
            run_id=source.run_id,
            job_id=source.lease.job_id,
            lease_generation=source.lease.lease_generation,
        )
    except GitHubGatewayError as exc:
        raise source_error(exc) from exc
    return result.repository, result.pr_number, result.payload


def pull_base_sha(pull: dict[str, Any]) -> str:
    base_sha = (
        str(json_object_or_empty(pull.get("base")).get("sha", "")).strip().lower()
    )
    if not SHA_RE.fullmatch(base_sha):
        raise ToolInputError("GitHub did not provide a valid base SHA")
    return base_sha


def pull_head_sha(pull: dict[str, Any]) -> str:
    head_sha = (
        str(json_object_or_empty(pull.get("head")).get("sha", "")).strip().lower()
    )
    if not SHA_RE.fullmatch(head_sha):
        raise ToolInputError("GitHub did not provide a valid head SHA")
    return head_sha


def run_terminal_payload(
    run_id: int, failure_code: str = failure_codes.SNAPSHOT_SUPERSEDED
) -> JsonObject:
    if failure_code == failure_codes.PR_NOT_OPEN:
        return {
            "run_id": run_id,
            "run_state": failure_code,
            "status": "failed",
            "terminal": True,
            "retryable": False,
            "failure_code": failure_code,
            "message": (
                "The pull request was closed or merged, so this review ends "
                "without publishing findings."
            ),
            "next_action": "Stop this review turn now.",
        }
    return {
        "run_id": run_id,
        "run_state": "snapshot_superseded",
        "status": "superseded",
        "terminal": True,
        "retryable": False,
        "failure_code": failure_codes.SNAPSHOT_SUPERSEDED,
        "message": (
            "This review snapshot is no longer current, so no findings from it "
            "will be published."
        ),
        "next_action": (
            "Stop this review turn now. A newer review may already be running. "
            "If not, the developer must post /review as a new top-level PR comment."
        ),
    }


def run_subject(
    *,
    repository: str,
    pr_number: int,
    run_id: int,
) -> review_runs.RunSubject:
    return review_runs.RunSubject(
        repository=repository,
        pr_number=pr_number,
        run_id=run_id,
    )


def pull_snapshot(
    pull: JsonObject,
) -> review_runs.RunPullSnapshot[JsonObject]:
    return review_runs.RunPullSnapshot(
        payload=pull,
        base_sha=pull_base_sha(pull),
        head_sha=pull_head_sha(pull),
        open=pull.get("state") == "open",
    )


def _load_pull_snapshot(
    source: GatewaySourceSession,
) -> review_runs.RunPullSnapshot[JsonObject]:
    _, _, pull = pull_request_identity(source)
    return pull_snapshot(pull)


def load_application_snapshot(
    operation: Callable[[], ApplicationResult],
) -> ApplicationResult:
    """Translate terminal snapshots and application errors for model tools."""
    try:
        return operation()
    except review_runs.ReviewRunError as exc:
        raise ToolInputError(str(exc)) from exc


def review_run_snapshot(
    *,
    source: GatewaySourceSession,
    repository: str,
    pr_number: int,
    phase: review_runs.RunPhase,
    expected_head_sha: str | None = None,
    observed_pull: JsonObject | None = None,
) -> JsonObject:
    """Adapt the GitHub pull loader and failure-status effect to the run owner."""
    result = load_application_snapshot(
        lambda: review_runs.load_live_snapshot(
            postgres_runtime(),
            run_subject(
                repository=repository,
                pr_number=pr_number,
                run_id=source.run_id,
            ),
            phase=phase,
            # The caller may reuse a pull just read through the authorized gateway.
            # The run owner still checks live scope and validates the exact subject.
            pull_loader=lambda: (
                pull_snapshot(observed_pull)
                if observed_pull is not None
                else _load_pull_snapshot(source)
            ),
            expected_head_sha=expected_head_sha,
        )
    )
    return result.pull


def tool_failure_detail(exc: BaseException) -> str:
    """The message of our own validation errors; only the type of anything else.

    Database, provider, and unexpected exception text stays out of durable
    state and logs, as for the model-facing error.
    """
    if isinstance(
        exc,
        (
            ToolInputError,
            review_validation.ReviewValidationError,
            review_runs.ReviewRunError,
        ),
    ):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


def mark_run_failed(
    *,
    repository: str,
    pr_number: int,
    run_id: int,
    findings_count: int | None = None,
    failure_code: str = failure_codes.REVIEW_FAILED,
    failure_detail: str | None = None,
) -> None:
    """Fail a live run from a tool, keeping a code-owned cause for operators."""
    try:
        failed = review_runs.fail_live_run(
            postgres_runtime(),
            run_subject(
                repository=repository,
                pr_number=pr_number,
                run_id=run_id,
            ),
            findings_count=findings_count,
            failure_code=failure_code,
            failure_detail=failure_detail,
        )
        if failed:
            logger.warning(
                "Review run failed: run_id=%d failure_code=%s detail=%s",
                run_id,
                failure_code,
                failure_codes.failure_detail(failure_detail),
            )
    except Exception as exc:
        # Keep the primary tool error public while making lost durable state
        # visible without serializing provider or database exception details.
        logger.error(
            "Review run failure state could not be persisted: "
            "run_id=%d failure_code=%s error_type=%s",
            run_id,
            failure_code,
            type(exc).__name__,
        )
