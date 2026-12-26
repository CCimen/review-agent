"""Read-only application boundary for the operator web panel."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from math import ceil
from uuid import UUID
from typing import Literal, get_args

import psycopg
from psycopg.rows import TupleRow

from ..review import decisions as review_decisions
from ..deployment_settings import DeploymentSettings
from ..domain.documentation_operating_policy import DocumentationMode
from ..postgres import documentation_operating_policy as docs_policy
from ..postgres import deployment_settings as settings_store
from ..domain.feedback import resolve_github_repository, resolve_repository
from ..github import app_auth, app_inventory
from ..postgres import github_app, repository_requests, review_requesters
from ..domain.review import RepositoryId, ReviewPurpose, ReviewRunId
from ..postgres import (
    operations as postgres_operations,
    history as postgres_history,
    usage as postgres_usage,
    quality_feedback as postgres_quality_feedback,
    quality_report as postgres_quality_report,
    quality_triage,
    audit,
    team_access,
    teams,
    integrations,
)
from . import run_actions as console_run_actions
from ..postgres.team_access import (
    AccessDenied,
    AccessRequest,
    AccessScope,
    IntegrationScope,
    IntegrationOperation,
    IntegrationAccessRequest,
    ReadAccessRequest,
    ReadScope,
    TeamRole,
)
from ..postgres.team_access import authorized_transaction as _transaction
from ..postgres.runtime import PostgreSQLRuntime


@contextmanager
def _report_transaction(
    runtime: PostgreSQLRuntime,
    access: ReadAccessRequest,
    operation: IntegrationOperation,
    details: dict[str, str | int | bool | None] | None = None,
) -> Generator[tuple[psycopg.Connection[TupleRow], ReadScope], None, None]:
    with _transaction(runtime, access) as (connection, scope):
        yield connection, scope
        if isinstance(scope, IntegrationScope):
            audit.record(
                connection,
                scope,
                action=audit.AuditAction.INTEGRATION_READ,
                subject=f"integration:{scope.id}",
                reason="Read an authorized integration report",
                details={**(details or {}), "operation": operation},
                team_id=scope.team_id,
            )


def authorize_integration_schema(
    runtime: PostgreSQLRuntime, *, access: IntegrationAccessRequest
) -> None:
    with _report_transaction(runtime, access, "openapi"):
        pass


def list_integrations(
    runtime: PostgreSQLRuntime, *, access: AccessRequest, after_id: int, limit: int
) -> integrations.IntegrationPage:
    with _transaction(runtime, access) as (connection, scope):
        return integrations.list_integrations(
            connection, scope, after_id=after_id, limit=limit
        )


def create_integration(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    name: str,
    team_ids: tuple[int, ...],
    deployment_wide: bool,
    read_review_content: bool,
    expires_at: datetime,
    reason: str,
) -> integrations.IssuedIntegration:
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        return integrations.create(
            connection,
            scope,
            name=name,
            team_ids=team_ids,
            deployment_wide=deployment_wide,
            read_review_content=read_review_content,
            expires_at=expires_at,
            reason=reason,
        )


def revoke_integration(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    integration_id: int,
    reason: str,
) -> integrations.Integration:
    with _transaction(runtime, access, write=True) as (connection, scope):
        return integrations.revoke(
            connection, scope, integration_id=integration_id, reason=reason
        )


def list_teams(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    limit: int,
    after_id: int,
    search: str,
) -> teams.TeamPage:
    with _transaction(runtime, access) as (connection, scope):
        return teams.list_teams(
            connection, scope, limit=limit, after_id=after_id, search=search
        )


def get_team(
    runtime: PostgreSQLRuntime, *, access: AccessRequest, team_id: int
) -> teams.Team:
    with _transaction(runtime, access) as (connection, scope):
        return teams.get_team(connection, scope, team_id)


def create_team(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    name: str,
    description: str,
    reason: str,
) -> teams.Team:
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        return teams.create_team(
            connection, scope, name=name, description=description, reason=reason
        )


def update_team(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    name: str,
    description: str,
    expected_revision: int,
    reason: str,
) -> teams.Team:
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        return teams.update_team(
            connection,
            scope,
            team_id=team_id,
            name=name,
            description=description,
            expected_revision=expected_revision,
            reason=reason,
        )


def team_members(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    limit: int,
    offset: int,
) -> teams.TeamMemberPage:
    with _transaction(runtime, access) as (connection, scope):
        return teams.members(
            connection, scope, team_id=team_id, limit=limit, offset=offset
        )


def put_team_member(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    email: str,
    role: TeamRole,
    reason: str,
) -> teams.TeamMember:
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        return teams.put_member(
            connection, scope, team_id=team_id, email=email, role=role, reason=reason
        )


def remove_team_member(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    user_id: UUID,
    reason: str,
) -> None:
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        teams.remove_member(
            connection, scope, team_id=team_id, user_id=user_id, reason=reason
        )


def team_events(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    limit: int,
    before_id: int | None,
    access_id: UUID | None,
) -> audit.AuditPage:
    with _transaction(runtime, access, write=True) as (connection, scope):
        return audit.events(
            connection,
            scope,
            team_id=team_id,
            limit=limit,
            filters=audit.AuditFilters(before_id=before_id),
            access_id=access_id,
        )


def repositories(
    runtime: PostgreSQLRuntime,
    *,
    access: ReadAccessRequest,
    days: int = 30,
    start: datetime | None = None,
    end: datetime | None = None,
    search: str = "",
    offset: int = 0,
    limit: int = 50,
    after_id: int | None = None,
    watermark_id: int | None = None,
) -> postgres_history.RepositoryPage:
    _bounds(days=days, limit=limit)
    if not 0 <= offset <= 10000 or len(search) > 200:
        raise ValueError("repository filter exceeds its bounds")
    if any(
        value is not None and not 0 <= value <= 9223372036854775807
        for value in (after_id, watermark_id)
    ):
        raise ValueError("repository cursor exceeds its bounds")
    since, until, now = report_window(days=days, start=start, end=end)
    with _report_transaction(
        runtime,
        access,
        "repositories",
        {
            "start": since.isoformat(),
            "end": until.isoformat(),
            "search": search.strip(),
            "offset": offset,
            "limit": limit,
            "after_id": after_id,
            "watermark_id": watermark_id,
        },
    ) as (connection, scope):
        return postgres_history.repositories(
            connection,
            scope=scope,
            since=since,
            until=until,
            now=now,
            days=ceil((until - since) / timedelta(days=1)),
            search=search.strip(),
            offset=offset,
            limit=limit,
            after_id=after_id,
            watermark_id=watermark_id,
        )


def history(
    runtime: PostgreSQLRuntime,
    *,
    access: ReadAccessRequest,
    days: int = 30,
    start: datetime | None = None,
    end: datetime | None = None,
    repository: str | None = None,
    status: postgres_history.HistoryStatus = "all",
    pr_number: int | None = None,
    limit: int = 50,
    before_id: int | None = None,
    watermark_id: int | None = None,
    purpose: ReviewPurpose | None = None,
) -> postgres_history.HistoryPage:
    normalized = _history_scope(
        days=days,
        limit=limit,
        repository=repository,
        status=status,
        pr_number=pr_number,
        before_id=before_id,
    )
    since, until, now = report_window(days=days, start=start, end=end)
    if watermark_id is not None and not 0 <= watermark_id <= 9223372036854775807:
        raise ValueError("history watermark exceeds its bounds")
    with _report_transaction(
        runtime,
        access,
        "reviews",
        {
            "start": since.isoformat(),
            "end": until.isoformat(),
            "repository": normalized,
            "purpose": purpose.value if purpose is not None else None,
            "status": status,
            "pr_number": pr_number,
            "limit": limit,
            "before_id": before_id,
            "watermark_id": watermark_id,
        },
    ) as (connection, scope):
        return postgres_history.history(
            connection,
            scope=scope,
            purpose=purpose,
            since=since,
            until=until,
            now=now,
            days=ceil((until - since) / timedelta(days=1)),
            repository=normalized,
            status=status,
            pr_number=pr_number,
            limit=limit,
            before_id=before_id,
            watermark_id=watermark_id,
        )


def _bounds(*, days: int, limit: int) -> None:
    if not 1 <= days <= 90 or not 1 <= limit <= 100:
        raise ValueError("days must be 1–90 and limit must be 1–100")


def review_detail(
    runtime: PostgreSQLRuntime,
    *,
    access: ReadAccessRequest,
    run_id: int,
    before_id: int | None = None,
    purpose: ReviewPurpose | None = None,
) -> postgres_history.ReviewDetail | None:
    if run_id < 1 or (before_id is not None and before_id < 1):
        raise ValueError("Request ID and cursor must be positive")
    with _report_transaction(
        runtime,
        access,
        "review_content",
        {
            "run_id": run_id,
            "before_id": before_id,
            "purpose": purpose.value if purpose is not None else None,
        },
    ) as (connection, scope):
        if isinstance(scope, IntegrationScope) and not scope.read_review_content:
            raise AccessDenied("This integration does not have review content access")
        result = postgres_history.review_detail(
            connection,
            scope=scope,
            purpose=purpose,
            run_id=ReviewRunId(run_id),
            before_id=before_id,
            now=datetime.now(timezone.utc),
        )
        return (
            replace(
                result,
                can_maintain=team_access.can_maintain(
                    connection, scope, result.item.repository
                ),
            )
            if result is not None
            else None
        )


def report_window(
    *, days: int, start: datetime | None, end: datetime | None
) -> tuple[datetime, datetime, datetime]:
    now = datetime.now(timezone.utc)
    if (start is None) != (end is None):
        raise ValueError("Provide both start and end")
    if start is None or end is None:
        return now - timedelta(days=days), now, now
    if start.utcoffset() is None or end.utcoffset() is None:
        raise ValueError("Use timestamps with a timezone offset")
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    if not start < end or end - start > timedelta(days=366):
        raise ValueError("The time range must be positive and at most 366 days")
    return start, end, now


def overview(
    runtime: PostgreSQLRuntime,
    *,
    access: ReadAccessRequest,
    days: int = 30,
    start: datetime | None = None,
    end: datetime | None = None,
    purpose: ReviewPurpose | None = None,
) -> postgres_operations.Overview:
    _bounds(days=days, limit=1)
    window_start, window_end, now = report_window(days=days, start=start, end=end)
    with _report_transaction(
        runtime,
        access,
        "overview",
        {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "purpose": purpose.value if purpose is not None else None,
        },
    ) as (connection, scope):
        return postgres_operations.overview(
            connection,
            scope=scope,
            purpose=purpose,
            start=window_start,
            end=window_end,
            now=now,
        )


def usage_window(
    *,
    days: int = 30,
    start: datetime | None = None,
    end: datetime | None = None,
    repository: str | None = None,
    requester: str | None = None,
    purpose: ReviewPurpose | None = None,
) -> postgres_usage.UsageWindow:
    _bounds(days=days, limit=1)
    requested_by = (requester or "").strip()
    if len(requested_by) > 200:
        raise ValueError("Usage filter exceeds its bounds")
    return postgres_usage.UsageWindow(
        *report_window(days=days, start=start, end=end),
        repository=resolve_repository(repository) if repository else None,
        requester=requested_by or None,
        purpose=purpose,
    )


def usage(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    days: int = 30,
    start: datetime | None = None,
    end: datetime | None = None,
    dimension: postgres_usage.UsageDimension = "repository",
    sort: postgres_usage.UsageSort = "requests",
    repository: str | None = None,
    requester: str | None = None,
    search: str = "",
    offset: int = 0,
    limit: int = 25,
    purpose: ReviewPurpose | None = None,
) -> postgres_usage.UsageReport:
    _bounds(days=days, limit=limit)
    if dimension not in get_args(postgres_usage.UsageDimension) or sort not in get_args(
        postgres_usage.UsageSort
    ):
        raise ValueError("Unknown usage grouping or sort")
    if not 0 <= offset <= 10000 or len(search) > 200:
        raise ValueError("Usage filter exceeds its bounds")
    window = usage_window(
        days=days, start=start, end=end, repository=repository, requester=requester, purpose=purpose,
    )
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_admin(scope)
        return postgres_usage.usage(
            connection,
            scope=scope,
            window=window,
            dimension=dimension,
            sort=sort,
            search=search.strip(),
            offset=offset,
            limit=limit,
        )


def usage_requests(
    runtime: PostgreSQLRuntime, *, access: AccessRequest, window: postgres_usage.UsageWindow,
    cursor: str | None = None, limit: int = 25,
) -> postgres_usage.UsageRequestPage:
    _bounds(days=1, limit=limit)
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_admin(scope)
        return postgres_usage.usage_requests(
            connection, scope=scope, window=window, cursor=cursor, limit=limit,
        )


def unmatched_grants(
    runtime: PostgreSQLRuntime, *, access: AccessRequest, window: postgres_usage.UsageWindow,
    cursor: str | None = None, limit: int = 25,
) -> postgres_usage.UnmatchedGrantPage:
    _bounds(days=1, limit=limit)
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_admin(scope)
        return postgres_usage.unmatched_grants(
            connection, scope=scope, window=window, cursor=cursor, limit=limit,
        )


def operations(
    runtime: PostgreSQLRuntime, *, access: AccessRequest
) -> postgres_operations.Operations:
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_admin(scope)
        return postgres_operations.operations(connection, now=datetime.now(timezone.utc))


def events(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    limit: int = 50,
    worker_id: UUID | None = None,
    before_id: int | None = None,
) -> postgres_operations.WorkerEventPage:
    _bounds(days=1, limit=limit)
    if before_id is not None and before_id < 1:
        raise ValueError("The cursor must be positive")
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_admin(scope)
        return postgres_operations.events(
            connection, worker_id=worker_id, before_id=before_id, limit=limit
        )


def pull_requests(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    days: int = 30,
    start: datetime | None = None,
    end: datetime | None = None,
    repository: str | None = None,
    status: postgres_history.HistoryStatus = "all",
    pr_number: int | None = None,
    limit: int = 50,
    before_id: int | None = None,
    purpose: ReviewPurpose | None = None,
) -> postgres_history.PullRequestPage:
    normalized = _history_scope(
        days=days,
        limit=limit,
        repository=repository,
        status=status,
        pr_number=pr_number,
        before_id=before_id,
    )
    since, until, now = report_window(days=days, start=start, end=end)
    with _transaction(runtime, access) as (connection, scope):
        return postgres_history.pull_requests(
            connection,
            scope=scope,
            purpose=purpose,
            since=since,
            until=until,
            now=now,
            repository=normalized,
            status=status,
            pr_number=pr_number,
            limit=limit,
            before_id=before_id,
        )


def _history_scope(
    *,
    days: int,
    limit: int,
    repository: str | None,
    status: postgres_history.HistoryStatus,
    pr_number: int | None,
    before_id: int | None,
) -> str | None:
    _bounds(days=days, limit=limit)
    if status not in (
        "all",
        "active",
        "published",
        "failed",
        "latest_failed",
        "superseded",
    ):
        raise ValueError("unsupported history status")
    if any(value is not None and value < 1 for value in (pr_number, before_id)):
        raise ValueError("PR number and cursor must be positive")
    return resolve_repository(repository) if repository is not None else None


def quality_report(
    runtime: PostgreSQLRuntime,
    *,
    access: ReadAccessRequest,
    repository: str | None,
    days: int,
    start: datetime | None = None,
    end: datetime | None = None,
    purpose: ReviewPurpose = ReviewPurpose.CODE,
) -> postgres_quality_report.QualityReport:
    _bounds(days=days, limit=1)
    window_start, window_end, _ = report_window(days=days, start=start, end=end)
    normalized = resolve_repository(repository) if repository is not None else None
    with _report_transaction(
        runtime,
        access,
        "quality",
        {
            "start": window_start.isoformat(),
            "end": window_end.isoformat(),
            "repository": normalized,
            "purpose": purpose.value,
        },
    ) as (connection, scope):
        if normalized is not None:
            team_access.require_repository(connection, scope, normalized)
        return postgres_quality_report.build_report(
            connection,
            scope=scope,
            purpose=purpose,
            repository=normalized,
            window_started_at=window_start,
            window_ended_at=window_end,
            window_days=ceil((window_end - window_start) / timedelta(days=1)),
        )


def quality_feedback(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    repository: str | None,
    limit: int,
    offset: int,
    purpose: ReviewPurpose = ReviewPurpose.CODE,
) -> postgres_quality_feedback.QualityFeedbackPage:
    with _transaction(runtime, access) as (connection, scope):
        return postgres_quality_feedback.feedback_backlog(
            connection,
            scope=scope,
            purpose=purpose,
            repository=repository,
            limit=limit,
            offset=offset,
        )


def show_finding(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    repository: str,
    fingerprint: str,
    occurrence_id: int | None,
    decisions_before_id: int | None,
    purpose: ReviewPurpose = ReviewPurpose.CODE,
) -> postgres_quality_feedback.AdminFindingDetail:
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_repository(connection, scope, repository)
        detail = review_decisions.show_finding_in_transaction(
            connection,
            repository=repository,
            fingerprint=fingerprint,
            purpose=purpose,
            occurrence_id=occurrence_id,
            decision_limit=101,
            decision_before_id=decisions_before_id,
            published_only=True,
        )
        decisions = detail.decisions[:100]
        return postgres_quality_feedback.AdminFindingDetail(
            finding=detail.finding,
            decisions=decisions,
            can_decide=team_access.can_maintain(connection, scope, repository),
            has_more_decisions=len(detail.decisions) > 100,
            next_decision_before_id=int(decisions[-1].id)
            if len(detail.decisions) > 100
            else None,
        )


def review_findings(
    runtime: PostgreSQLRuntime, *, access: AccessRequest, run_id: int
) -> postgres_quality_feedback.ReviewFindingPage:
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_run(connection, scope, run_id)
        return postgres_quality_feedback.review_findings(connection, run_id=run_id)


def decide_finding(
    runtime: PostgreSQLRuntime,
    request: review_decisions.DecisionRequest,
    *,
    access: AccessRequest,
) -> review_decisions.OperatorDecisionResult:
    with _transaction(runtime, access, write=True) as (connection, scope):
        repository_id = team_access.require_repository(
            connection, scope, request.repository, maintain=True
        )
        result = review_decisions.decide_finding_in_transaction(
            connection, replace(request, actor=scope.actor), published_only=True
        )
        audit.record(
            connection,
            scope,
            action=audit.AuditAction.FINDING_DECIDED,
            subject=str(result.id),
            reason=request.reason,
            repository_id=repository_id,
            details={
                "occurrence_id": int(result.occurrence_id),
                "decision": result.decision.value,
            },
        )
        return result


def triage_review_feedback(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    feedback_id: int,
    status: str,
    reason: str,
    stable_key: str,
    target_owner: str,
    evidence_reference: str,
    path: str,
    category: str,
) -> quality_triage.QualityFeedbackTriage:
    with _transaction(runtime, access, write=True) as (connection, scope):
        repository_id = team_access.require_feedback(
            connection, scope, feedback_id, maintain=True
        )
        result = review_decisions.triage_review_feedback_in_transaction(
            connection,
            feedback_id=feedback_id,
            status=status,
            reason=reason,
            stable_key=stable_key,
            target_owner=target_owner,
            evidence_reference=evidence_reference,
            path=path,
            category=category,
            actor=scope.actor,
        )
        audit.record(
            connection,
            scope,
            action=audit.AuditAction.FEEDBACK_TRIAGED,
            subject=str(feedback_id),
            reason=reason,
            repository_id=repository_id,
            details={"status": status},
        )
        return result


def _run_controls(
    connection: psycopg.Connection[TupleRow],
    scope: AccessScope,
    run_id: int,
    *,
    stale_after_minutes: int = 15,
) -> console_run_actions.RunControls:
    result = console_run_actions.controls(
        connection,
        run_id=ReviewRunId(run_id),
        stale_after_minutes=stale_after_minutes,
        include_owner_history=scope.is_owner,
    )
    return (
        result
        if scope.is_admin
        else replace(
            result,
            mark_stalled=console_run_actions.ActionAvailability(
                False, "Platform administrator access required"
            ),
        )
    )


def run_controls(
    runtime: PostgreSQLRuntime, *, access: AccessRequest, run_id: int
) -> console_run_actions.RunControls:
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_run(connection, scope, run_id, maintain=True)
        return _run_controls(connection, scope, run_id)


def apply_run_action(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    run_id: int,
    request: console_run_actions.ActionRequest,
) -> console_run_actions.RunControls:
    with _transaction(runtime, access, write=True) as (connection, scope):
        repository_id = team_access.require_run(
            connection, scope, run_id, maintain=True
        )
        if request.action is console_run_actions.RunAction.MARK_STALLED:
            team_access.require_admin(scope)
        console_run_actions.apply_action(
            connection,
            run_id=ReviewRunId(run_id),
            request=replace(request, actor=scope.actor),
        )
        audit.record(
            connection,
            scope,
            action=audit.AuditAction.RUN_ACTION,
            subject=str(run_id),
            reason=request.reason,
            repository_id=repository_id,
            details={"action": request.action.value},
            owner_only=request.action.owner_only_history,
        )
        return _run_controls(
            connection,
            scope,
            run_id,
            stale_after_minutes=request.stale_after_minutes or 15,
        )


def audit_events(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    limit: int,
    filters: audit.AuditFilters,
    access_id: UUID | None,
    export_format: str | None = None,
) -> audit.AuditPage:
    with _transaction(runtime, access, write=True) as (connection, scope):
        team_access.require_admin(scope)
        return audit.events(
            connection,
            scope,
            team_id=scope.team_id,
            limit=limit,
            filters=filters,
            access_id=access_id,
            export_format=export_format,
        )


def start_audit_access(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    purpose: audit.AuditPurpose,
    reason: str,
) -> audit.AuditAccess:
    with _transaction(runtime, access, write=True) as (connection, scope):
        return audit.start_access(connection, scope, purpose=purpose, reason=reason)


def end_audit_access(
    runtime: PostgreSQLRuntime, *, access: AccessRequest, access_id: UUID
) -> None:
    with _transaction(runtime, access, write=True) as (connection, scope):
        audit.end_access(connection, scope, access_id=access_id)


@dataclass(frozen=True, slots=True)
class DeploymentSettingsPage:
    settings: DeploymentSettings
    revision: int
    defaults_revision: str
    history: tuple[settings_store.SettingsRevision, ...]
    next_before_id: int | None
    startup_loads: tuple[settings_store.ServiceSettingsLoad, ...]


def deployment_settings(
    runtime: PostgreSQLRuntime, *, access: AccessRequest, before_id: int | None
) -> DeploymentSettingsPage:
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_owner(scope)
        current = settings_store.latest(connection)
        revisions = settings_store.history(connection, before_id=before_id)
        loads = settings_store.startup_loads(connection)
        return DeploymentSettingsPage(
            current.settings if current else DeploymentSettings.from_environment(),
            current.id if current else 0,
            settings_store.defaults_revision(),
            revisions[:20],
            revisions[19].id if len(revisions) > 20 else None,
            loads,
        )


def save_deployment_settings(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    settings: DeploymentSettings,
    expected_revision: int,
    expected_defaults_revision: str | None = None,
    reason: str,
) -> settings_store.SettingsRevision:
    with _transaction(runtime, access, write=True) as (connection, scope):
        team_access.require_owner(scope)
        saved = settings_store.save(
            connection,
            settings=settings,
            expected_revision=expected_revision,
            expected_defaults_revision=expected_defaults_revision,
            actor=scope.actor,
            reason=reason,
        )
        audit.record(
            connection,
            scope,
            action=audit.AuditAction.SETTINGS_UPDATED,
            subject=str(saved.id),
            reason=reason,
            details={"previous_revision": expected_revision, "revision": saved.id},
            owner_only=True,
        )
        return saved


def repository_request_list(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    status: repository_requests.RequestStatus | None,
    limit: int,
    before_id: int | None,
) -> repository_requests.RepositoryRequestPage:
    with _transaction(runtime, access) as (connection, scope):
        return repository_requests.list_requests(
            connection, scope, status=status, limit=limit, before_id=before_id
        )


def submit_repository_request(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    repository: str,
    reason: str,
) -> repository_requests.RepositoryRequest:
    normalized = resolve_github_repository(repository)
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        return repository_requests.submit(
            connection, scope, team_id=team_id, repository=normalized, reason=reason
        )


def finish_repository_request(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    request_id: int,
    status: repository_requests.RequestStatus,
    reason: str,
) -> repository_requests.RepositoryRequest:
    if status not in (
        repository_requests.RequestStatus.REJECTED,
        repository_requests.RequestStatus.WITHDRAWN,
    ):
        raise ValueError("Use repository approval to enable reviews")
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        return repository_requests.finish(
            connection, scope, request_id=request_id, status=status, reason=reason
        )


def approve_repository_request(
    runtime: PostgreSQLRuntime,
    authenticator: app_auth.GitHubAppAuthenticator,
    *,
    access: AccessRequest,
    request_id: int,
    profile: str,
    reason: str,
) -> repository_requests.RepositoryRequest:
    with _transaction(runtime, access) as (connection, scope):
        team_access.require_admin(scope)
        request = repository_requests.get_request(connection, scope, request_id)
        if request.status is repository_requests.RequestStatus.APPROVED:
            return request
        if request.status is not repository_requests.RequestStatus.PENDING:
            raise teams.TeamConflict("This request already has a different decision")
        observation = github_app.observe_repository_access(
            connection, repository=request.repository_name
        )
    inventory = app_inventory.read_repository_inventory(
        authenticator, repository=request.repository_name
    )
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        team_access.require_admin(scope)
        current = repository_requests.get_request(
            connection, scope, request_id, for_update=True
        )
        if current.status is repository_requests.RequestStatus.APPROVED:
            return current
        if current.status is not repository_requests.RequestStatus.PENDING:
            raise teams.TeamConflict("This request already has a different decision")
        if (
            inventory.repository.full_name.casefold()
            != current.repository_name.casefold()
        ):
            raise teams.TeamConflict(
                "The repository name changed. Withdraw this request and submit its current name"
            )
        _, enabled = github_app.accept_verified_repository(
            connection,
            definition=inventory.installation.definition,
            status=inventory.installation.status,
            repository=inventory.repository,
            observation=observation,
            profile=profile,
            actor=scope.actor,
            reason=reason,
        )
        repository_requests.assign(
            connection,
            scope,
            repository_id=int(enabled.repository_id),
            team_id=current.team_id,
            expected_team_id=None,
            reason=reason,
        )
        return repository_requests.finish(
            connection,
            scope,
            request_id=request_id,
            status=repository_requests.RequestStatus.APPROVED,
            repository_id=int(enabled.repository_id),
            reason=reason,
        )


def team_repositories(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    limit: int,
    after_id: int,
) -> repository_requests.TeamRepositoryPage:
    with _transaction(runtime, access) as (connection, scope):
        return repository_requests.repositories(
            connection, scope, team_id=team_id, limit=limit, after_id=after_id
        )


def assign_team_repository(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    repository_id: int,
    team_id: int,
    expected_team_id: int | None,
    reason: str,
    expected_documentation_revision: str | None = None,
) -> None:
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        settings_store.lock(connection)
        preview = docs_policy.ownership_preview(
            connection, scope, repository_id=repository_id, destination_team_id=team_id
        )
        if expected_documentation_revision is None and (
            preview.before.configured_mode != preview.after.configured_mode
            or preview.before.effective_mode != preview.after.effective_mode
            or preview.account_policy_changed
        ):
            raise teams.TeamConflict(
                "Review the documentation mode and account policy before changing repository ownership."
            )
        repository_requests.assign(
            connection,
            scope,
            repository_id=repository_id,
            team_id=team_id,
            expected_team_id=expected_team_id,
            reason=reason,
            expected_documentation_revision=expected_documentation_revision,
        )


def remove_team_repository(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    repository_id: int,
    team_id: int,
    reason: str,
) -> None:
    with _transaction(runtime, access, access_change=True) as (connection, scope):
        repository_requests.remove(
            connection,
            scope,
            repository_id=repository_id,
            team_id=team_id,
            reason=reason,
        )


def team_documentation_policy(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    proposed_mode: DocumentationMode | None = None,
    after_id: int = 0,
    limit: int = 50,
) -> docs_policy.TeamDocumentationPolicy:
    with _transaction(runtime, access) as (connection, scope):
        return docs_policy.team_policy(
            connection,
            scope,
            team_id=team_id,
            proposed_mode=proposed_mode,
            after_id=after_id,
            limit=limit,
        )


def save_team_documentation_policy(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    team_id: int,
    mode: DocumentationMode,
    expected_revision: str,
) -> docs_policy.TeamDocumentationPolicy:
    with _transaction(runtime, access, write=True) as (connection, scope):
        return docs_policy.save_team_policy(
            connection,
            scope,
            team_id=team_id,
            mode=mode,
            expected_revision=expected_revision,
        )


def repository_review_requesters(
    runtime: PostgreSQLRuntime, *, access: AccessRequest,
    repository_id: int, limit: int, after_user_id: int,
) -> review_requesters.RepositoryReviewRequesters:
    with _transaction(runtime, access) as (connection, scope):
        return review_requesters.list_requesters(connection, scope,
            repository_id=repository_id, limit=limit, after_user_id=after_user_id)


def grant_review_requester(
    runtime: PostgreSQLRuntime, authenticator: app_auth.GitHubAppAuthenticator, *,
    access: AccessRequest, repository_id: int, login: str,
) -> review_requesters.ReviewRequester:
    # Resolve permissions before network work, then recheck them in the write.
    with _transaction(runtime, access) as (connection, scope):
        name, provider_id, _ = review_requesters.repository(connection, scope,
            repository_id, maintain=True)
        authorization = github_app.authorize_review_read(connection, provider_id)
    token = authenticator.installation_token(authorization.provider_installation_id,
        repository_ids=(provider_id,), permissions={"metadata": "read"})
    user = app_inventory.read_user(authenticator, token=token, login=login)
    with _transaction(runtime, access, write=True) as (connection, scope):
        current = review_requesters.repository(connection, scope, repository_id, maintain=True)
        if current[:2] != (name, provider_id):
            raise teams.TeamConflict("Repository identity changed. Refresh and try again")
        github_app.authorize_review_read(connection, provider_id)
        return review_requesters.grant(connection, scope, repository_id=repository_id,
            github_user_id=user.id, github_login=user.login)


def revoke_review_requester(
    runtime: PostgreSQLRuntime, *, access: AccessRequest,
    repository_id: int, github_user_id: int,
) -> None:
    with _transaction(runtime, access, write=True) as (connection, scope):
        review_requesters.revoke(connection, scope, repository_id=repository_id,
            github_user_id=github_user_id)


def repository_documentation_policy(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    repository_id: int,
) -> docs_policy.RepositoryDocumentationPolicy:
    with _transaction(runtime, access) as (connection, scope):
        return _documentation_readiness(connection, docs_policy.repository_policy(
            connection, scope, repository_id=repository_id
        ))


def save_repository_documentation_policy(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    repository_id: int,
    mode: DocumentationMode | None,
    expected_revision: str,
) -> docs_policy.RepositoryDocumentationPolicy:
    with _transaction(runtime, access, write=True) as (connection, scope):
        return _documentation_readiness(connection, docs_policy.save_repository_policy(
            connection,
            scope,
            repository_id=repository_id,
            mode=mode,
            expected_revision=expected_revision,
        ))


def repository_ownership_documentation_preview(
    runtime: PostgreSQLRuntime,
    *,
    access: AccessRequest,
    repository_id: int,
    destination_team_id: int | None,
) -> docs_policy.OwnershipDocumentationPreview:
    # A recovery read must wait for an in-flight transfer before resolving
    # access. Otherwise a pre-commit snapshot can report the previous owner.
    with _transaction(runtime, access, write=True) as (connection, scope):
        return docs_policy.ownership_preview(
            connection,
            scope,
            repository_id=repository_id,
            destination_team_id=destination_team_id,
        )


def refresh_repository_documentation_configuration(
    runtime: PostgreSQLRuntime,
    authenticator: app_auth.GitHubAppAuthenticator,
    *,
    access: AccessRequest,
    repository_id: int,
) -> docs_policy.RepositoryDocumentationPolicy:
    from ..documentation.configuration import read_configuration
    from ..github.client import GitHubReadClient
    from ..postgres import documentation_configuration

    started = datetime.now(timezone.utc)
    with _transaction(runtime, access, write=True) as (connection, scope):
        before = docs_policy.repository_policy(connection, scope, repository_id=repository_id, maintain=True)
        repository_access = github_app.get_repository_access(connection, RepositoryId(repository_id))
        authorization = github_app.authorize_review_read(connection, repository_access.provider_repository_id)
    token = authenticator.installation_token(
        authorization.provider_installation_id,
        repository_ids=(authorization.provider_repository_id,),
        permissions={"contents": "read"},
    )
    snapshot = read_configuration(
        GitHubReadClient(token.value, request_timeout_seconds=15, max_attempts=1),
        repository=before.repository,
        provider_repository_id=authorization.provider_repository_id,
    )
    with _transaction(runtime, access, write=True) as (connection, scope):
        current = docs_policy.repository_policy(connection, scope, repository_id=repository_id, maintain=True)
        current_authorization = github_app.authorize_review_read(connection, authorization.provider_repository_id)
        if current.revision != before.revision or current_authorization != authorization:
            raise teams.TeamConflict("Repository ownership or access changed during refresh. Refresh again.")
        documentation_configuration.save(
            connection, repository_id=repository_id, snapshot=snapshot, refresh_started_at=started,
        )
        return _documentation_readiness(connection, docs_policy.repository_policy(connection, scope, repository_id=repository_id))



def _documentation_readiness(
    connection: psycopg.Connection[TupleRow], policy: docs_policy.RepositoryDocumentationPolicy,
) -> docs_policy.RepositoryDocumentationPolicy:
    capability: Literal["ready", "missing_checks", "access_unavailable"] = "access_unavailable"
    try:
        repository_access = github_app.get_repository_access(connection, RepositoryId(policy.repository_id))
        authorization = github_app.authorize_review_publication(connection, repository_access.provider_repository_id)
        installation = github_app.get_installation_by_provider_id(connection, authorization.provider_installation_id)
    except (github_app.GitHubAppRepositoryNotFound, github_app.GitHubAppRepositoryUnauthorized):
        pass
    else:
        capability = "ready" if installation.checks_permission is github_app.PermissionLevel.WRITE else "missing_checks"
    return replace(policy, capability=capability)
