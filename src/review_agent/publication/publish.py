"""Application orchestration for the existing publication lifecycle."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
import threading
import re
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from ..domain.review import ReviewRunId
    from ..postgres.publications import HistoricalPublication
    from ..postgres.runtime import PostgreSQLRuntime

from ..domain import failure_codes
from ..review import runs as review_runs
from ..domain.publication import DOCUMENTATION_CHECK_NAME, PublicationPartType, SuggestionReviewDelivery
from ..domain.review import ReviewPurpose
from ..github.publication import (
    COMMENT_RECOVERY_UNCONFIRMED,
    GitHubPublicationAuthorityLost,
    GitHubPublicationError,
    GitHubPublicationGateway,
    InlineReviewComment,
    IssueComment,
    PullRequestReviewComment,
    PullRequestState,
    PUBLICATION_REQUEST_MAX_PAGES,
)
from .partition import (
    HistoricalPublicationBody,
    extra_superseded_body,
    historical_bodies,
)
from .identity import REVIEW_COMMENT_TITLE
from .renderer import ReviewBlock

_COMMENT_RECOVERY_SCAN_PAGES = PUBLICATION_REQUEST_MAX_PAGES


class SupersessionGateway(Protocol):
    """The only provider operations allowed after a publication is posted."""

    def list_issue_comments(
        self,
        repository: str,
        issue_number: int,
        *,
        max_pages: int,
        newest_first: bool,
    ) -> list[IssueComment]: ...

    def update_issue_comment(
        self, repository: str, comment_id: int, body: str
    ) -> IssueComment: ...


class SupersessionGatewayFactory(Protocol):
    def for_posted_publication(
        self, *, publication_id: int, finalization_token: str
    ) -> SupersessionGateway: ...


@dataclass(frozen=True, slots=True)
class PublishedPart:
    part_type: PublicationPartType
    external_id: int


@dataclass(frozen=True, slots=True)
class PublicationOutcome:
    publication_id: int
    status: str
    published_parts: tuple[PublishedPart, ...]
    recovered_parts: int
    superseded_publication_id: int | None = None
    supersession_rendered: bool | None = None
    supersession_failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class SupersessionOutcome:
    publication_id: int
    rendered: bool
    failure_code: str | None = None


@dataclass(frozen=True, slots=True)
class FailureStatusResult:
    run_id: int
    # Both are None when the delivery was suppressed for a closed pull request.
    comment_id: int | None
    failure_code: str
    posted_at: str | None
    delivery_status: Literal["posted", "suppressed"]


@dataclass(frozen=True, slots=True)
class PreparedPublication:
    publication_id: int
    findings_count: int
    suggestions_count: int
    resolved_count: int
    ignored_previous_verdicts: tuple[str, ...]


def prepare_review_publication(
    runtime: "PostgreSQLRuntime",
    *,
    run_id: int,
    previous_verdicts: object,
    finding_relationships: object = None,
    feedback_enabled: bool,
    max_comment_bytes: int,
    delivery_max_attempts: int = 3,
    review_job_id: int | None = None,
    review_lease_generation: int | None = None,
) -> PreparedPublication:
    """Build and freeze one exact plan in a single bounded transaction."""
    from ..domain.publication import (
        PublicationFindingOutcome,
        SuggestionReviewDelivery,
    )
    from ..domain.review import ReviewRunId
    from ..postgres import publications as postgres_publications
    from ..postgres import findings as postgres_findings
    from ..domain.finding import FindingDomainError, resolve_finding_relationships
    from .planner import PublicationPlanningError, build_publication

    resolved_run_id = ReviewRunId(run_id)
    with runtime.transaction() as connection:
        existing = postgres_publications.publication_id_for_run(
            connection, resolved_run_id
        )
        if existing is not None:
            stored = postgres_publications.get_publication(connection, existing)
            return PreparedPublication(
                publication_id=int(stored.id),
                findings_count=sum(
                    item.outcome is PublicationFindingOutcome.CURRENT
                    for item in stored.plan.findings
                ),
                suggestions_count=sum(
                    len(part.delivery.comments)
                    for part in stored.parts
                    if isinstance(part.delivery, SuggestionReviewDelivery)
                ),
                resolved_count=sum(
                    item.outcome is PublicationFindingOutcome.RESOLVED
                    for item in stored.plan.findings
                ),
                ignored_previous_verdicts=(),
            )
        try:
            relationships = resolve_finding_relationships(finding_relationships)
            postgres_findings.stage_finding_relationships(
                connection, run_id=resolved_run_id, relationships=relationships,
            )
        except (FindingDomainError, postgres_findings.FindingConflict) as exc:
            raise PublicationPlanningError(str(exc)) from exc
        context = postgres_publications.preparation_context(
            connection, run_id=resolved_run_id
        )
        planned = build_publication(
            context,
            previous_verdicts=previous_verdicts,
            feedback_enabled=feedback_enabled,
            max_comment_bytes=max_comment_bytes,
        )
        stored = postgres_publications.prepare_publication(
            connection,
            run_id=resolved_run_id,
            plan=planned.plan,
            delivery_max_attempts=delivery_max_attempts,
            review_job_id=review_job_id,
            review_lease_generation=review_lease_generation,
        )
    return PreparedPublication(
        publication_id=int(stored.id),
        findings_count=planned.findings_count,
        suggestions_count=planned.suggestions_count,
        resolved_count=planned.resolved_count,
        ignored_previous_verdicts=planned.ignored_previous_verdicts,
    )


def prepare_documentation_publication(
    runtime: "PostgreSQLRuntime",
    *,
    run_id: int,
    report_blocks: Sequence[ReviewBlock] = (),
    max_comment_bytes: int,
    delivery_max_attempts: int = 3,
    review_job_id: int | None = None,
    review_lease_generation: int | None = None,
) -> PreparedPublication:
    from ..domain.review import ReviewPhase, ReviewRunId
    from ..postgres import (
        documentation_reviews,
        jobs,
        publications,
        registry,
        review_runs as postgres_review_runs,
    )
    from .planner import (
        build_documentation_publication,
        PublicationPlanningError,
    )

    resolved_id = ReviewRunId(run_id)
    with runtime.transaction() as connection:
        run = postgres_review_runs.get_run(connection, resolved_id)
        registry.lock_pull_request(connection, run.pull_request_id)
        postgres_review_runs.lock_run(connection, resolved_id)
        if review_job_id is not None or review_lease_generation is not None:
            if review_job_id is None or review_lease_generation is None:
                raise jobs.ReviewJobError("job_id and lease_generation must be supplied together")
            jobs.require_live_lease(connection, job_id=review_job_id, review_run_id=resolved_id,
                                    lease_generation=review_lease_generation)
        result = documentation_reviews.get_result(connection, run_id=resolved_id)
        if result is None or not result.frozen:
            raise PublicationPlanningError("documentation result must be finalized before publication")
        run = postgres_review_runs.get_run(connection, resolved_id)
        phases = (ReviewPhase.ACCEPTED, ReviewPhase.FETCHING_PR, ReviewPhase.COLLECTING_DIFF, ReviewPhase.REVIEWING, ReviewPhase.RENDERING)
        if run.phase in phases:
            for phase in phases[phases.index(run.phase) + 1:]:
                postgres_review_runs.advance_phase(connection, resolved_id, phase)
        context = publications.preparation_context(connection, run_id=resolved_id)
        planned = build_documentation_publication(context, result, report_blocks=report_blocks, max_comment_bytes=max_comment_bytes)
        stored = publications.prepare_publication(
            connection, run_id=resolved_id, plan=planned.plan,
            delivery_max_attempts=delivery_max_attempts,
            review_job_id=review_job_id, review_lease_generation=review_lease_generation,
        )
    return PreparedPublication(
        int(stored.id), planned.findings_count, 0, planned.resolved_count, ()
    )


def target_failure(
    *, base_sha: str, head_sha: str, pull: PullRequestState
) -> str | None:
    if pull.state != "open":
        return failure_codes.PR_NOT_OPEN
    if pull.base_sha != base_sha:
        return failure_codes.BASE_SHA_CHANGED
    if pull.head_sha != head_sha:
        return failure_codes.HEAD_SHA_CHANGED
    return None


def supersession_bodies(historical: "HistoricalPublication") -> tuple[str, ...]:
    """Render the frozen historical body for each originally acknowledged comment."""
    from ..domain.publication import PublicationDomainError

    if historical.max_comment_bytes is None:
        raise PublicationDomainError("supersession_unclaimed")
    partition_input: HistoricalPublicationBody = {
        "review_number": historical.review_number,
        "repository": historical.repository,
        "pr_number": historical.pr_number,
        "head_sha": historical.head_sha,
        "publication_key": historical.publication_key,
        "rendered_markdown": historical.rendered_markdown,
        "rendered_blocks_json": historical.rendered_blocks_json,
        "current_findings_count": historical.current_findings_count,
        "superseded_by_review_number": historical.superseding_review_number,
        "superseded_by_comment_id": historical.superseding_comment_id,
    }
    count = len(historical.comment_ids)
    parts = historical_bodies(
        partition_input, max_comment_bytes=historical.max_comment_bytes, target_parts=count
    )
    if len(parts) > count:
        raise PublicationDomainError("superseded_body_needs_more_parts")
    return tuple(part.body for part in parts) + tuple(
        extra_superseded_body(partition_input, part_number=number, total_parts=count)
        for number in range(len(parts) + 1, count + 1)
    )


def _render_supersession(
    runtime: "PostgreSQLRuntime",
    *,
    github: SupersessionGateway,
    posted_github: SupersessionGatewayFactory | None,
    superseding_publication_id: int,
    max_comment_bytes: int,
) -> SupersessionOutcome | None:
    """Rewrite one prior PostgreSQL publication without holding a checkout."""
    from ..domain.publication import PublicationDomainError, PublicationId
    from ..postgres import publications as postgres_publications

    with runtime.transaction() as connection:
        historical = postgres_publications.publication_for_supersession(
            connection, superseding_publication_id=PublicationId(superseding_publication_id),
            claim_max_comment_bytes=max_comment_bytes,
        )
    if historical is None:
        return None
    if posted_github is not None:
        assert historical.finalization_token is not None
        github = posted_github.for_posted_publication(
            publication_id=superseding_publication_id, finalization_token=historical.finalization_token
        )

    code = None
    try:
        comments = github.list_issue_comments(
            historical.repository,
            historical.pr_number,
            max_pages=_COMMENT_RECOVERY_SCAN_PAGES,
            newest_first=True,
        )
        targets = _comments_by_id(comments, list(historical.comment_ids))
        if len(targets) != len(historical.comment_ids):
            raise PublicationDomainError("superseded_comment_missing")
        for target, body in zip(targets, supersession_bodies(historical), strict=True):
            if target.body != body:
                github.update_issue_comment(
                    historical.repository,
                    target.comment_id,
                    body,
                )
    except (GitHubPublicationError, PublicationDomainError, ValueError) as exc:
        code = (
            exc.code
            if isinstance(exc, (GitHubPublicationError, PublicationDomainError))
            else "supersession_failed"
        )
    with runtime.transaction() as connection:
        recorded = postgres_publications.record_supersession_result(
            connection,
            publication_id=historical.publication_id,
            failure_code=code,
        )
    return SupersessionOutcome(
        publication_id=int(historical.publication_id),
        rendered=recorded.failure_code is None,
        failure_code=recorded.failure_code,
    )


def publish_failure_status(
    runtime: "PostgreSQLRuntime",
    *,
    run_id: int,
    github: GitHubPublicationGateway,
    lease_owner: str | None = None,
    lease_generation: int | None = None,
    retry_delay: timedelta = timedelta(minutes=1),
    lease_lost: threading.Event | None = None,
) -> FailureStatusResult:
    """Deliver one leased deterministic terminal status with exact recovery."""
    from ..domain.review import FailureStatusDelivery, ReviewRunId
    from ..postgres import review_runs as postgres_review_runs

    resolved_id = ReviewRunId(run_id)
    owner = lease_owner
    generation = lease_generation
    if owner is None or generation is None:
        with runtime.transaction() as connection:
            existing_target = postgres_review_runs.failure_status_target(
                connection, resolved_id
            )
        if (
            existing_target.delivery_status is FailureStatusDelivery.POSTED
            and existing_target.comment_id is not None
            and existing_target.posted_at is not None
        ):
            return FailureStatusResult(
                run_id=run_id, comment_id=existing_target.comment_id,
                failure_code=existing_target.failure_code,
                posted_at=existing_target.posted_at.isoformat().replace("+00:00", "Z"),
                delivery_status="posted",
            )
        owner = f"operator-recovery-{run_id}"
        with runtime.transaction() as connection:
            claim = postgres_review_runs.claim_failure_status(
                connection, run_id=resolved_id, lease_owner=owner,
                lease_duration=timedelta(minutes=5),
            )
        generation = claim.target.delivery_lease_generation
    with runtime.transaction() as connection:
        target = postgres_review_runs.require_live_failure_status_lease(
            connection, run_id=resolved_id, lease_owner=owner,
            lease_generation=generation,
        )
        purpose = postgres_review_runs.get_run(connection, resolved_id).purpose
    body = failure_status_body(run_id, target.head_sha, target.failure_code, purpose=purpose)
    try:
        listed_markers = _my_failure_status_comments(
            github, target.repository, target.pr_number, purpose=purpose
        )
        current_markers = _cleanup_failure_status(
            runtime, github=github, repository=target.repository,
            pr_number=target.pr_number, exclude_run_id=resolved_id,
            purpose=purpose,
            known_markers=listed_markers,
        )
        marker = failure_status_marker(run_id, target.head_sha, purpose=purpose)
        existing = next(
            (item for item in current_markers if item.body.rstrip().endswith(marker)), None
        )
        # Nobody acts on a failure notice after a close or merge. A comment an
        # earlier delivery created before closing is still recorded, not edited.
        pull_open = (
            github.get_pull_request(target.repository, target.pr_number).state
            == "open"
        )
        if lease_lost is not None and lease_lost.is_set():
            raise postgres_review_runs.FailureStatusLeaseLost("failure-status lease was lost")
        if not pull_open and existing is None:
            with runtime.transaction() as connection:
                suppressed = postgres_review_runs.suppress_failure_status(
                    connection, run_id=resolved_id, lease_owner=owner,
                    lease_generation=generation,
                )
            return FailureStatusResult(
                run_id=run_id, comment_id=None,
                failure_code=suppressed.failure_code, posted_at=None,
                delivery_status="suppressed",
            )
        with runtime.transaction() as connection:
            postgres_review_runs.require_live_failure_status_lease(
                connection, run_id=resolved_id, lease_owner=owner,
                lease_generation=generation,
            )
        if lease_lost is not None and lease_lost.is_set():
            raise postgres_review_runs.FailureStatusLeaseLost("failure-status lease was lost")
        if not pull_open and existing is not None:
            comment = existing
        elif existing is not None:
            comment = github.update_issue_comment(
                target.repository, existing.comment_id, body
            )
        else:
            comment = github.create_issue_comment(
                target.repository, target.pr_number, body
            )
    except GitHubPublicationAuthorityLost as exc:
        raise postgres_review_runs.FailureStatusLeaseLost(
            "failure-status gateway authority was lost"
        ) from exc
    except GitHubPublicationError as exc:
        if exc.code == failure_codes.PR_NOT_OPEN:
            with runtime.transaction() as connection:
                suppressed = postgres_review_runs.suppress_failure_status(
                    connection, run_id=resolved_id, lease_owner=owner, lease_generation=generation,
                )
            return FailureStatusResult(
                run_id=run_id, comment_id=None, failure_code=suppressed.failure_code,
                posted_at=None, delivery_status="suppressed",
            )
        with runtime.transaction() as connection:
            postgres_review_runs.retry_failure_status(
                connection, run_id=resolved_id, lease_owner=owner,
                lease_generation=generation,
                failure_code=exc.code,
                retry_delay=retry_delay,
                retry_at=exc.retry_at,
                retryable=exc.retryable,
            )
        raise
    with runtime.transaction() as connection:
        recorded = postgres_review_runs.complete_failure_status(
            connection, run_id=resolved_id, lease_owner=owner,
            lease_generation=generation, comment_id=comment.comment_id,
        )
    if recorded.posted_at is None:
        raise postgres_review_runs.ReviewRunError(
            "failure-status comment has no recorded timestamp"
        )
    return FailureStatusResult(
        run_id=run_id,
        comment_id=comment.comment_id,
        failure_code=recorded.failure_code,
        posted_at=recorded.posted_at.isoformat().replace("+00:00", "Z"),
        delivery_status="posted",
    )


def _cleanup_failure_status(
    runtime: "PostgreSQLRuntime",
    *,
    github: GitHubPublicationGateway,
    repository: str,
    pr_number: int,
    scan_markers: bool = True,
    exclude_run_id: "ReviewRunId | None" = None,
    known_markers: Sequence[IssueComment] | None = None,
    purpose: ReviewPurpose = ReviewPurpose.CODE,
) -> tuple[IssueComment, ...]:
    """Remove stored and marker-recovered failure statuses after a real review."""
    from ..postgres import review_runs as postgres_review_runs

    with runtime.transaction() as connection:
        postgres_review_runs.suppress_unposted_failure_statuses_for_pull_request(
            connection,
            repository=repository,
            pr_number=pr_number,
            exclude_run_id=exclude_run_id,
            purpose=purpose,
        )
        targets = postgres_review_runs.failure_status_comments_for_pull_request(
            connection,
            repository=repository,
            pr_number=pr_number,
            exclude_run_id=exclude_run_id,
            purpose=purpose,
        )
    deleted: set[int] = set()
    retained: set[int] = set()
    for target in targets:
        try:
            github.delete_issue_comment(repository, target.comment_id)
        except GitHubPublicationError as exc:
            if exc.status != 404:
                retained.add(target.comment_id)
                continue
        deleted.add(target.comment_id)
        with runtime.transaction() as connection:
            postgres_review_runs.clear_failure_status_comment(
                connection,
                run_id=target.run_id,
            )
    if not scan_markers:
        return ()
    if known_markers is None:
        try:
            marker_comments = _my_failure_status_comments(github, repository, pr_number, purpose=purpose)
        except GitHubPublicationError:
            return ()
    else:
        marker_comments = known_markers
    current_markers: list[IssueComment] = []
    for comment in marker_comments:
        marker_run = failure_status_marker_run(comment.body, purpose)
        if marker_run is None:
            continue
        if marker_run == exclude_run_id:
            current_markers.append(comment)
            continue
        if comment.comment_id in deleted or comment.comment_id in retained:
            continue
        try:
            github.delete_issue_comment(repository, comment.comment_id)
        except GitHubPublicationError:
            pass
    return tuple(current_markers)


def publish_publication(
    runtime: "PostgreSQLRuntime",
    *,
    publication_id: int,
    github: GitHubPublicationGateway,
    max_comment_bytes: int,
    recover_posting: bool = False,
    lease_owner: str | None = None,
    lease_generation: int | None = None,
    retry_delay: timedelta = timedelta(seconds=30),
    lease_lost: threading.Event | None = None,
    posted_github: SupersessionGatewayFactory | None = None,
) -> PublicationOutcome:
    """Deliver one prepared PostgreSQL plan without holding a database checkout.

    ``recover_posting`` requires the caller to establish that the prior poster
    is no longer running.
    """
    from ..domain.publication import (
        CheckRunDelivery,
        IssueCommentDelivery,
        PublicationFindingOutcome,
        PublicationId,
        PublicationPartStatus,
        PublicationPartType,
        PublicationStatus,
        SuggestionReviewDelivery,
    )
    from ..postgres import publications as postgres_publications
    from ..postgres import review_runs as postgres_review_runs
    from ..postgres import findings as postgres_findings

    if lease_owner is not None and posted_github is None:
        raise postgres_publications.PublicationStoreError(
            "leased publication requires a posted-publication finalizer"
        )

    resolved_id = PublicationId(publication_id)
    with runtime.transaction() as connection:
        if lease_owner is None and lease_generation is None:
            claim = postgres_publications.claim_publication(
                connection,
                resolved_id,
                recover_expired=recover_posting,
            )
        elif lease_owner is not None and lease_generation is not None:
            publication = postgres_publications.get_publication(
                connection, resolved_id
            )
            postgres_publications.require_live_publication_lease(
                connection,
                publication_id=resolved_id,
                lease_owner=lease_owner,
                lease_generation=lease_generation,
            )
            claim = postgres_publications.PublicationClaim(
                publication=publication, acquired=True
            )
        else:
            raise postgres_publications.PublicationStoreError(
                "lease_owner and lease_generation must be supplied together"
            )
    publication = claim.publication
    if publication.status is PublicationStatus.POSTED:
        supersession = _render_supersession(
            runtime,
            github=github, posted_github=posted_github,
            superseding_publication_id=publication_id,
            max_comment_bytes=max_comment_bytes,
        )
        _cleanup_failure_status(
            runtime,
            github=github,
            repository=publication.repository,
            pr_number=publication.pr_number,
            scan_markers=False,
            purpose=publication.purpose,
        )
        return PublicationOutcome(
            publication_id=publication_id,
            status=PublicationStatus.POSTED.value,
            published_parts=tuple(
                PublishedPart(part.part_type, part.external_id)
                for part in publication.parts
                if part.external_id is not None
            ),
            recovered_parts=0,
            superseded_publication_id=(
                supersession.publication_id if supersession is not None else None
            ),
            supersession_rendered=(
                supersession.rendered if supersession is not None else None
            ),
            supersession_failure_code=(
                supersession.failure_code if supersession is not None else None
            ),
        )
    if not claim.acquired:
        return PublicationOutcome(
            publication_id=publication_id,
            status=publication.status.value,
            published_parts=tuple(
                PublishedPart(part.part_type, part.external_id)
                for part in publication.parts
                if part.external_id is not None
            ),
            recovered_parts=0,
        )
    resolved_lease_owner = publication.delivery_lease_owner
    if resolved_lease_owner is None:
        raise postgres_publications.InvalidPublicationTransition(
            "posting publication has no delivery lease owner"
        )
    resolved_lease_generation = publication.delivery_lease_generation
    posting_started_at = publication.posting_started_at
    if posting_started_at is None:
        raise postgres_publications.InvalidPublicationTransition(
            "posting publication has no generation timestamp"
        )

    recovered = 0
    findings_count = sum(
        finding.outcome is PublicationFindingOutcome.CURRENT
        for finding in publication.plan.findings
    )
    author_login = ""
    issue_comments: dict[int, list[IssueComment]] | None = None
    review_comments: list[PullRequestReviewComment] | None = None
    check_external_id = next((part.external_id for part in publication.parts if part.part_type is PublicationPartType.CHECK_RUN), None)

    def verify_recovery(expected: IssueComment) -> None:
        current = github.verify_issue_comment(
            publication.repository, publication.pr_number, expected.comment_id
        )
        if (
            current.comment_id != expected.comment_id
            or current.author_login.casefold() != author_login.casefold()
            or current.body != expected.body
        ):
            raise GitHubPublicationError(COMMENT_RECOVERY_UNCONFIRMED, retryable=True)

    def acknowledge(
        part_type: PublicationPartType, part_number: int, external_id: int
    ) -> None:
        with runtime.transaction() as connection:
            postgres_publications.acknowledge_part(
                connection,
                publication_id=resolved_id,
                part_type=part_type,
                part_number=part_number,
                external_id=external_id,
                posting_started_at=posting_started_at,
                lease_owner=resolved_lease_owner,
                lease_generation=resolved_lease_generation,
            )

    def prove_provider_write(*, cancelling_stale_check: bool = False) -> None:
        if lease_lost is not None and lease_lost.is_set():
            raise postgres_publications.PublicationLeaseLost(
                "publication delivery lease is no longer current"
            )
        with runtime.transaction() as connection:
            postgres_publications.require_live_publication_lease(
                connection,
                publication_id=resolved_id,
                lease_owner=resolved_lease_owner,
                lease_generation=resolved_lease_generation,
            )
            if not cancelling_stale_check and not postgres_findings.finding_relationships_are_current(connection, run_id=publication.review_run_id):
                raise postgres_publications.PublicationFindingDecisionsChanged(
                    "human finding decisions changed before a provider write"
                )
        if lease_lost is not None and lease_lost.is_set():
            raise postgres_publications.PublicationLeaseLost(
                "publication delivery lease is no longer current"
            )

    def stale_failure() -> str | None:
        with runtime.transaction() as connection:
            if not postgres_findings.finding_relationships_are_current(connection, run_id=publication.review_run_id):
                return failure_codes.FINDING_DECISIONS_CHANGED
        pull = github.get_pull_request(publication.repository, publication.pr_number)
        return target_failure(
            base_sha=publication.base_sha,
            head_sha=publication.head_sha,
            pull=pull,
        )

    def record_provider_failure(exc: GitHubPublicationError) -> PublicationOutcome:
        if isinstance(exc, GitHubPublicationAuthorityLost):
            raise postgres_publications.PublicationLeaseLost(
                "publication gateway authority was lost"
            ) from exc
        with runtime.transaction() as connection:
            postgres_review_runs.lock_run(connection, publication.review_run_id)
            failed = postgres_publications.fail_publication(
                connection,
                publication_id=resolved_id,
                posting_started_at=posting_started_at,
                failure_code=exc.code,
                # A reopened PR can make a pending cancellation unnecessary.
                retryable=exc.retryable or exc.code == "publication_check_not_stale",
                retry_delay=retry_delay,
                retry_at=exc.retry_at,
                lease_owner=resolved_lease_owner,
                lease_generation=resolved_lease_generation,
            )
            if failed.status is PublicationStatus.FAILED:
                review_runs.fail_run_after_publication_in_transaction(
                    connection,
                    publication.review_run_id,
                    failure_code=exc.code,
                    findings_count=findings_count,
                )
        return PublicationOutcome(
            publication_id=publication_id,
            status=failed.status.value,
            published_parts=tuple(
                PublishedPart(part.part_type, part.external_id)
                for part in failed.parts
                if part.external_id is not None
            ),
            recovered_parts=recovered,
        )

    def terminalize_stale(failure_code: str) -> PublicationOutcome:
        if check_external_id is not None:
            prove_provider_write(cancelling_stale_check=True)
            try:
                github.update_check_run(publication.repository, check_external_id, cancelled=True)
            except GitHubPublicationError as exc:
                return record_provider_failure(exc)
        with runtime.transaction() as connection:
            postgres_review_runs.lock_run(connection, publication.review_run_id)
            postgres_publications.fail_publication(
                connection,
                publication_id=resolved_id,
                posting_started_at=posting_started_at,
                failure_code=failure_code,
                stale=True,
                retryable=False,
                lease_owner=resolved_lease_owner,
                lease_generation=resolved_lease_generation,
            )
            review_runs.fail_run_after_publication_in_transaction(
                connection,
                publication.review_run_id,
                failure_code=failure_code,
                findings_count=findings_count,
            )
        return PublicationOutcome(
            publication_id=publication_id,
            status=PublicationStatus.STALE.value,
            published_parts=(),
            recovered_parts=recovered,
        )

    try:
        for part in publication.parts:
            if part.status is PublicationPartStatus.POSTED and part.part_type is not PublicationPartType.CHECK_RUN:
                continue
            if not author_login and part.part_type is not PublicationPartType.CHECK_RUN:
                author_login = github.current_user_login()
            external_id: int | None = None
            if part.part_type is PublicationPartType.CHECK_RUN:
                if not isinstance(part.delivery, CheckRunDelivery):
                    raise postgres_publications.PublicationConflict("stored check has the wrong delivery shape")
                scan = github.list_check_runs(publication.repository, max_pages=_COMMENT_RECOVERY_SCAN_PAGES)
                matches = [item for item in scan.check_runs if (
                    item.app_id == scan.app_id and item.head_sha == publication.head_sha
                    and item.name == part.delivery.name and item.external_id == part.delivery.external_id
                )]
                if not scan.complete or len(matches) > 1:
                    raise GitHubPublicationError("check_recovery_unresolved", retryable=True)
                if part.status is PublicationPartStatus.POSTED:
                    # A cancellation may have succeeded before its response was lost.
                    if not matches or matches[0].check_run_id != part.external_id or matches[0].status != "completed":
                        raise GitHubPublicationError("check_recovery_unresolved", retryable=True)
                    if matches[0].conclusion == part.delivery.conclusion:
                        continue
                    if matches[0].conclusion != "cancelled":
                        raise GitHubPublicationError("check_recovery_unresolved", retryable=True)
                if matches:
                    check_external_id = matches[0].check_run_id
                stale_code = stale_failure()
                if stale_code is not None:
                    return terminalize_stale(stale_code)
                prove_provider_write()
                if matches:
                    check = github.update_check_run(publication.repository, matches[0].check_run_id)
                    recovered += 1
                else:
                    check = github.create_check_run(publication.repository)
                if (
                    (check.app_id, check.head_sha, check.name, check.external_id)
                    != (scan.app_id, publication.head_sha, part.delivery.name, part.delivery.external_id)
                    or (matches and check.check_run_id != matches[0].check_run_id)
                ):
                    raise GitHubPublicationError("github_check_subject_mismatch")
                if check.status != "completed" or check.conclusion != part.delivery.conclusion:
                    raise GitHubPublicationError("check_recovery_unresolved", retryable=True)
                external_id = check_external_id = check.check_run_id
            elif part.part_type in {
                PublicationPartType.SUMMARY,
                PublicationPartType.CONTINUATION,
            }:
                if not isinstance(part.delivery, IssueCommentDelivery):
                    raise postgres_publications.PublicationConflict("stored comment has the wrong delivery shape")
                if issue_comments is None:
                    listed = github.list_issue_comments(
                        publication.repository,
                        publication.pr_number,
                        max_pages=_COMMENT_RECOVERY_SCAN_PAGES,
                        newest_first=True,
                    )
                    # Newest first, so the first match per part is the newest.
                    issue_comments = issue_comments_by_part(
                        listed,
                        author_login=author_login,
                        publication_key=publication.plan.publication_key,
                    )
                candidates = issue_comments.get(part.part_number, [])
                existing = existing_part_comment(candidates, part.delivery.body)
                if existing is not None:
                    if existing.body == part.delivery.body:
                        verify_recovery(existing)
                    else:
                        stale_code = stale_failure()
                        if stale_code is not None:
                            return terminalize_stale(stale_code)
                        prove_provider_write()
                        existing = github.update_issue_comment(
                            publication.repository,
                            existing.comment_id,
                            part.delivery.body,
                        )
                    external_id = existing.comment_id
                    recovered += 1
                else:
                    stale_code = stale_failure()
                    if stale_code is not None:
                        return terminalize_stale(stale_code)
                    prove_provider_write()
                    try:
                        created = github.create_issue_comment(
                            publication.repository,
                            publication.pr_number,
                            part.delivery.body,
                        )
                    except GitHubPublicationError as exc:
                        if (
                            isinstance(exc, GitHubPublicationAuthorityLost)
                            or exc.code == COMMENT_RECOVERY_UNCONFIRMED
                            or not exc.retryable
                            or exc.retry_at is not None
                        ):
                            raise
                        # A failed response can follow a successful POST. Reconcile
                        # even on the last attempt, without issuing another write.
                        issue_comments = issue_comments_by_part(
                            github.list_issue_comments(
                                publication.repository, publication.pr_number,
                                max_pages=_COMMENT_RECOVERY_SCAN_PAGES, newest_first=True,
                            ),
                            author_login=author_login,
                            publication_key=publication.plan.publication_key,
                        )
                        confirmed = next((
                            comment for comment in issue_comments.get(part.part_number, [])
                            if comment.body == part.delivery.body
                        ), None)
                        if confirmed is None:
                            raise
                        verify_recovery(confirmed)
                        created = confirmed
                        recovered += 1
                    external_id = created.comment_id
                    issue_comments[part.part_number] = [created]
            else:
                if not isinstance(part.delivery, SuggestionReviewDelivery):
                    raise postgres_publications.PublicationConflict(
                        "stored suggestion part has the wrong delivery shape"
                    )
                expected = suggestion_comments(part.delivery)
                if review_comments is None:
                    review_comments = github.list_pull_request_review_comments(
                        publication.repository,
                        publication.pr_number,
                        max_pages=_COMMENT_RECOVERY_SCAN_PAGES,
                    )
                exact_review_ids = reviews_with_exact_suggestions(
                    review_comments,
                    expected,
                    author_login=author_login,
                    head_sha=publication.head_sha,
                    publication_key=publication.plan.publication_key,
                )
                if exact_review_ids:
                    external_id = exact_review_ids[-1]
                    recovered += 1
                else:
                    stale_code = stale_failure()
                    if stale_code is not None:
                        return terminalize_stale(stale_code)
                    prove_provider_write()
                    review = github.create_pull_request_review(
                        publication.repository,
                        publication.pr_number,
                        commit_id=publication.head_sha,
                        body=part.delivery.body,
                        comments=expected,
                    )
                    external_id = review.review_id
            acknowledge(part.part_type, part.part_number, external_id)
        markers: Sequence[IssueComment] | None = None
        if publication.purpose is ReviewPurpose.DOCUMENTATION:
            # Scan before validating the final target, but keep old notices until it is current.
            try:
                markers = _my_failure_status_comments(
                    github, publication.repository, publication.pr_number, purpose=publication.purpose,
                )
            except GitHubPublicationError:
                markers = ()
            stale_code = stale_failure()
            if stale_code is not None:
                return terminalize_stale(stale_code)
    except postgres_publications.PublicationFindingDecisionsChanged:
        return terminalize_stale(failure_codes.FINDING_DECISIONS_CHANGED)
    except GitHubPublicationError as exc:
        if exc.code in {failure_codes.PR_NOT_OPEN, failure_codes.BASE_SHA_CHANGED, failure_codes.HEAD_SHA_CHANGED,
                        failure_codes.FINDING_DECISIONS_CHANGED, failure_codes.FINDING_GROUPS_CHANGED}:
            return terminalize_stale(exc.code)
        return record_provider_failure(exc)

    _cleanup_failure_status(
        runtime,
        github=github,
        repository=publication.repository,
        pr_number=publication.pr_number,
        purpose=publication.purpose,
        known_markers=markers,
    )
    try:
        with runtime.transaction() as connection:
            posted = postgres_publications.complete_publication(
                connection,
                publication_id=resolved_id,
                posting_started_at=posting_started_at,
                lease_owner=resolved_lease_owner,
                lease_generation=resolved_lease_generation,
            )
            review_runs.complete_run_after_publication_in_transaction(
                connection,
                publication.review_run_id,
                findings_count=findings_count,
            )
    except postgres_publications.PublicationFindingDecisionsChanged:
        return terminalize_stale(failure_codes.FINDING_DECISIONS_CHANGED)
    except postgres_findings.FindingGroupsChanged:
        return terminalize_stale(failure_codes.FINDING_GROUPS_CHANGED)
    supersession = _render_supersession(
        runtime,
        github=github, posted_github=posted_github,
        superseding_publication_id=publication_id,
        max_comment_bytes=max_comment_bytes,
    )
    return PublicationOutcome(
        publication_id=publication_id,
        status=posted.status.value,
        published_parts=tuple(
            PublishedPart(part.part_type, part.external_id)
            for part in posted.parts
            if part.external_id is not None
        ),
        recovered_parts=recovered,
        superseded_publication_id=(
            supersession.publication_id if supersession is not None else None
        ),
        supersession_rendered=(
            supersession.rendered if supersession is not None else None
        ),
        supersession_failure_code=(
            supersession.failure_code if supersession is not None else None
        ),
    )


def issue_comments_by_part(
    comments: Sequence[IssueComment], *, author_login: str, publication_key: str
) -> dict[int, list[IssueComment]]:
    """The publisher's own comments for one publication, by part number.

    A comment belongs to the publication when the publisher wrote it and its
    closing marker carries the publication key; the part number is read from
    that marker. Comments keep their input order within a part.
    """
    from ..domain.publication import publication_marker

    marker = re.compile(
        r"<!-- " + re.escape(publication_marker(publication_key)) + r" part=([1-9][0-9]{0,8})/[1-9][0-9]{0,8} -->$"
    )
    found: dict[int, list[IssueComment]] = {}
    for comment in comments:
        if comment.author_login.casefold() == author_login.casefold():
            match = marker.search(comment.body.rstrip())
            if match is not None:
                found.setdefault(int(match[1]), []).append(comment)
    return found


def existing_part_comment(comments: Sequence[IssueComment], body: str) -> IssueComment | None:
    return next((comment for comment in comments if comment.body == body), comments[0] if comments else None)


def suggestion_comments(delivery: SuggestionReviewDelivery) -> tuple[InlineReviewComment, ...]:
    return tuple(
        InlineReviewComment(
            path=comment.path, body=comment.body, line=comment.line, side=comment.side.value,
            start_line=comment.start_line, start_side=comment.start_side.value if comment.start_side else None,
        )
        for comment in delivery.comments
    )


def _inline_comment_signature(
    comment: InlineReviewComment | PullRequestReviewComment,
) -> tuple[object, ...]:
    return (
        comment.body,
        comment.path,
        comment.line,
        comment.side,
        comment.start_line,
        comment.start_side,
    )


def reviews_with_exact_suggestions(
    review_comments: Sequence[PullRequestReviewComment],
    expected: Sequence[InlineReviewComment],
    *,
    author_login: str,
    head_sha: str,
    publication_key: str,
) -> list[int]:
    """Ids of the publisher's reviews that hold exactly the expected suggestions.

    A review matches when its inline comments for this publication and head
    commit are the same multiset as ``expected``: one comment more, fewer or
    different does not match. Ids are returned in ascending order.
    """
    from ..domain.publication import extract_publication_key

    wanted = Counter(_inline_comment_signature(comment) for comment in expected)
    comments_by_review: dict[int, list[PullRequestReviewComment]] = {}
    for comment in review_comments:
        if (
            comment.author_login.casefold() == author_login.casefold()
            and comment.commit_id.lower() == head_sha.lower()
            and extract_publication_key(comment.body) == publication_key
        ):
            comments_by_review.setdefault(comment.review_id, []).append(comment)
    return sorted(
        review_id
        for review_id, comments in comments_by_review.items()
        if Counter(_inline_comment_signature(comment) for comment in comments)
        == wanted
    )


def _comments_by_id(
    comments: Sequence[IssueComment], comment_ids: Sequence[int]
) -> list[IssueComment]:
    from ..domain.publication import extract_publication_key

    indexed = {comment.comment_id: comment for comment in comments}
    return [
        indexed[comment_id]
        for comment_id in comment_ids
        if comment_id in indexed
        and extract_publication_key(indexed[comment_id].body) is not None
    ]


_FAILURE_STATUS_TOKEN = "review-agent:failure-status"
_FAILURE_REASONS = {
    failure_codes.STALE_TIMEOUT: (
        "the review run stopped responding and was marked stale"
    ),
    failure_codes.GITHUB_DIFF_UNAVAILABLE: (
        "GitHub could not render this pull request's diff (it is very large)"
    ),
    failure_codes.REVIEW_DELIVER_ERROR: "the review failed during delivery",
    failure_codes.UNEXPECTED_REVIEW_DELIVER_FAILURE: (
        "the review failed unexpectedly during delivery"
    ),
    failure_codes.JOB_RETRY_EXHAUSTED: (
        "the review worker exhausted its configured recovery attempts"
    ),
    failure_codes.JOB_EXECUTION_FAILED: (
        "the review worker encountered a non-retryable execution failure"
    ),
    failure_codes.PUBLICATION_ATTEMPTS_EXHAUSTED: (
        "the publisher exhausted its configured recovery attempts"
    ),
}


def _failure_status_prefix(purpose: ReviewPurpose) -> str:
    # Retained code comments use the original marker; purpose remains readable
    # after the corresponding run has expired from database retention.
    qualifier = "" if purpose is ReviewPurpose.CODE else f" purpose={purpose.value}"
    return f"<!-- {_FAILURE_STATUS_TOKEN}{qualifier} run="


def failure_status_marker(
    run_id: int, head_sha: str, *, purpose: ReviewPurpose = ReviewPurpose.CODE,
) -> str:
    return f"{_failure_status_prefix(purpose)}{run_id} head={head_sha} -->"


def failure_status_marker_run(body: str, purpose: ReviewPurpose) -> int | None:
    marker = re.search(
        re.escape(_failure_status_prefix(purpose)) + r"([1-9][0-9]{0,18}) head=[a-f0-9]{40,64} -->$",
        body.rstrip(),
    )
    return int(marker[1]) if marker else None


def _my_failure_status_comments(
    gateway: GitHubPublicationGateway, repository: str, pr_number: int,
    *, purpose: ReviewPurpose = ReviewPurpose.CODE,
) -> list[IssueComment]:
    login = gateway.current_user_login().casefold()
    comments = gateway.list_issue_comments(
        repository,
        pr_number,
        max_pages=PUBLICATION_REQUEST_MAX_PAGES,
        newest_first=True,
    )
    return [
        comment
        for comment in comments
        if comment.author_login.casefold() == login
        and failure_status_marker_run(comment.body, purpose) is not None
    ]


def failure_status_body(
    run_id: int, head_sha: str, failure_code: str, *, purpose: ReviewPurpose = ReviewPurpose.CODE,
) -> str:
    if purpose is ReviewPurpose.DOCUMENTATION:
        title, command = DOCUMENTATION_CHECK_NAME, "/review docs"
    else:
        title, command = REVIEW_COMMENT_TITLE, "/review"
    if failure_code == failure_codes.SNAPSHOT_SUPERSEDED:
        return (
            f"## {title} — review snapshot was superseded\n\n"
            f"**Requested commit:** `{head_sha}`\n\n"
            "The pull request base or head changed while this review was running, "
            "so no findings from the older snapshot were published.\n\n"
            f"If a newer review is not already running, post `{command}` as a new "
            "top-level PR comment after the latest changes are ready. Deterministic "
            "CI remains the merge gate.\n\n"
            f"- Status code: `{failure_code}`\n\n"
            f"{failure_status_marker(run_id, head_sha, purpose=purpose)}\n"
        )
    reason = _FAILURE_REASONS.get(
        failure_code, "the review did not complete; see operator logs"
    )
    return (
        f"## {title} — could not be completed\n\n"
        f"**Requested commit:** `{head_sha}`\n\n"
        "Review Agent could not confirm successful completion of this request. "
        "Review comments may already be present; check them before requesting another review.\n\n"
        f"- Reason: {reason}\n"
        f"- Status code: `{failure_code}`\n\n"
        "This is an automated status, not a review result; deterministic CI remains "
        f"the merge gate. After correcting the cause, post `{command}` again as a new "
        "top-level PR comment. If it fails again, share the status code with the "
        "reviewer operator.\n\n"
        f"{failure_status_marker(run_id, head_sha, purpose=purpose)}\n"
    )
