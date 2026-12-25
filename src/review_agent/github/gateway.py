"""Closed GitHub App operations backed by durable Review Agent authority."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from collections.abc import Callable, Mapping
import hashlib
from http.client import IncompleteRead
import re
from threading import Lock
import time
from typing import Literal, TypeVar, cast
import urllib.parse
import psycopg
from psycopg.rows import TupleRow

from .. import capacity
from . import changed_files, git_snapshot
from ..code_graph.contract import (
    ARCHIVE_MAX_BYTES,
    GraphError,
    GraphIdentity,
    GraphPolicy,
    GraphSubject,
)
from ..code_graph.embeddings import embedding_inputs, openai_embeddings
from ..domain.review import ReviewDomainError, ReviewPurpose, ReviewRunId, resolve_review_path
from ..domain.documentation_review import DocumentationReviewError, EvidenceRead, EvidenceRole
from ..postgres import (
    documentation_admissions,
    documentation_reviews,
    github_app,
    jobs,
    review_runs,
    review_requesters,
    webhook_deliveries,
)
from ..postgres.runtime import PostgreSQLRuntime
from .client import (
    GitHubReadClient,
    GitHubReadError,
    PullSnapshot,
    read_pull_snapshot,
)
from ..domain.feedback_commands import usage_lines
from ..publication.identity import (
    FEEDBACK_COMMAND_NOT_RECOGNIZED,
    FEEDBACK_NO_CURRENT_REVIEW,
    FEEDBACK_NOT_CURRENT_REVIEW,
    FEEDBACK_STALE_CONTEXT,
    FEEDBACK_UNSUPPORTED_COMMAND,
)
from .app_auth import (
    GitHubAppTokenPermanent,
    GitHubAppTokenRetryable,
    GitHubAppTokenService,
    VerifiedInstallationRepository,
)
from .source import (
    GIT_BLOB_SHA_RE,
    GitHubSourceError,
    GitHubComparisonUnavailable,
    ReviewComparison,
    ReviewComparisonKey,
    ReviewPolicySource,
    ReviewFilePage,
    ReviewFilePatch,
    ReviewFileCache,
    ReviewPullIdentity,
    ReviewPullSource,
    ReviewSourceBytes,
    read_added_file_patch,
    read_changed_files_page,
    read_review_diff,
    read_review_file_page,
    read_review_pull,
    read_review_comparison,
    read_documentation_policy,
)
from .publication import GitHubIssueCommentGateway, GitHubPublicationError


AUTHORIZE_REVIEW_DELIVERY_PATH = "/v1/review-deliveries/authorize"
ACKNOWLEDGE_REVIEW_PATH = "/v1/review-runs/acknowledge"
AUTHORIZE_FEEDBACK_DELIVERY_PATH = "/v1/review-feedback/authorize"
ACKNOWLEDGE_FEEDBACK_PATH = "/v1/review-feedback/acknowledge"
READ_REVIEW_SOURCE_PATH = "/v1/review-sources/read"
OPERATOR_STATUS_PATH = "/v1/operator/status"
OPERATOR_SMOKE_PATH = "/v1/operator/smoke"
_FEEDBACK_AUTHORIZATION_VERSION = "sha256:" + hashlib.sha256(
    b"github-app-feedback:v1:write-or-admin:exact-user:open-same-repository-pr"
).hexdigest()
FeedbackAcknowledgementStatus = Literal[
    "recorded", "invalid", "no_mapping", "not_current", "stale", "unsupported"
]


class GitHubGatewayError(RuntimeError):
    """The internal GitHub gateway could not complete a fixed operation."""


class GitHubGatewayProtocolError(GitHubGatewayError):
    """A gateway request or response violated the closed operation contract."""


class GitHubGatewayRejected(GitHubGatewayError):
    """Current durable or provider authority rejects the requested operation."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class GitHubGatewayRetryable(GitHubGatewayError):
    """A transient provider or internal dependency failure can be retried."""

    def __init__(self, reason: str, *, retry_at: datetime | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_at = retry_at


class _RequesterGrantRevoked(Exception):
    """Roll back an activation whose admitting grant was revoked meanwhile."""


def _positive(value: object, field: str) -> int:
    if type(value) is not int or value < 1:
        raise GitHubGatewayProtocolError(f"{field} must be a positive integer")
    return value


def _source_path(value: object) -> str:
    if not isinstance(value, str):
        raise GitHubGatewayProtocolError("path must be text")
    try:
        return resolve_review_path(value)
    except ReviewDomainError as exc:
        raise GitHubGatewayProtocolError(str(exc)) from exc


def _text(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise GitHubGatewayProtocolError(f"{field} must be text")
    normalized = value.strip()
    if not normalized or len(normalized) > maximum:
        raise GitHubGatewayProtocolError(f"{field} is invalid")
    return normalized


@dataclass(frozen=True, slots=True)
class DeliveryLeaseIdentity:
    """The only caller-controlled authority accepted by the gateway."""

    delivery_id: int
    lease_owner: str
    lease_generation: int

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "DeliveryLeaseIdentity":
        expected = {"delivery_id", "lease_owner", "lease_generation"}
        if set(value) != expected:
            raise GitHubGatewayProtocolError(
                "gateway request fields do not match the authorize contract"
            )
        return cls(
            delivery_id=_positive(value.get("delivery_id"), "delivery_id"),
            lease_owner=_text(value.get("lease_owner"), "lease_owner", 120),
            lease_generation=_positive(
                value.get("lease_generation"), "lease_generation"
            ),
        )


@dataclass(frozen=True, slots=True)
class ReviewAcknowledgementRequest:
    """One admitted run whose trigger comment may receive an eyes reaction."""

    run_id: int

    @classmethod
    def from_mapping(
        cls, value: Mapping[str, object]
    ) -> "ReviewAcknowledgementRequest":
        if set(value) != {"run_id"}:
            raise GitHubGatewayProtocolError(
                "gateway request fields do not match the review acknowledgement"
            )
        return cls(run_id=_positive(value.get("run_id"), "run_id"))


@dataclass(frozen=True, slots=True)
class FeedbackAcknowledgementRequest:
    """One code-owned feedback outcome under a live delivery lease."""

    delivery_id: int
    lease_owner: str
    lease_generation: int
    status: FeedbackAcknowledgementStatus

    @classmethod
    def from_mapping(
        cls, value: Mapping[str, object]
    ) -> "FeedbackAcknowledgementRequest":
        expected = {"delivery_id", "lease_owner", "lease_generation", "status"}
        if set(value) != expected:
            raise GitHubGatewayProtocolError(
                "gateway request fields do not match the feedback contract"
            )
        status = value.get("status")
        if status not in {
            "recorded",
            "invalid",
            "no_mapping",
            "not_current",
            "stale",
            "unsupported",
        }:
            raise GitHubGatewayProtocolError("feedback status is invalid")
        return cls(
            delivery_id=_positive(value.get("delivery_id"), "delivery_id"),
            lease_owner=_text(value.get("lease_owner"), "lease_owner", 120),
            lease_generation=_positive(
                value.get("lease_generation"), "lease_generation"
            ),
            status=cast(FeedbackAcknowledgementStatus, status),
        )


@dataclass(frozen=True, slots=True)
class OperatorSmokeResult:
    repository_id: int
    repository: str
    pr_number: int
    base_sha: str
    head_sha: str
    publication_permission: bool

    def to_mapping(self) -> dict[str, object]:
        return {
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
            "pr_number": self.pr_number,
            "publication_permission": self.publication_permission,
            "repository": self.repository,
            "repository_id": self.repository_id,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "OperatorSmokeResult":
        expected = {
            "base_sha",
            "head_sha",
            "pr_number",
            "publication_permission",
            "repository",
            "repository_id",
        }
        if set(value) != expected or value.get("publication_permission") is not True:
            raise GitHubGatewayProtocolError(
                "gateway response fields do not match the operator smoke contract"
            )
        return cls(
            repository_id=_positive(value.get("repository_id"), "repository_id"),
            repository=_text(value.get("repository"), "repository", 260),
            pr_number=_positive(value.get("pr_number"), "pr_number"),
            base_sha=_text(value.get("base_sha"), "base_sha", 128),
            head_sha=_text(value.get("head_sha"), "head_sha", 128),
            publication_permission=True,
        )


@dataclass(frozen=True, slots=True)
class OperatorSmokeRequest:
    repository: str
    pr_number: int

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "OperatorSmokeRequest":
        if set(value) != {"repository", "pr_number"}:
            raise GitHubGatewayProtocolError(
                "gateway request fields do not match the operator smoke contract"
            )
        return cls(
            repository=_text(value.get("repository"), "repository", 260),
            pr_number=_positive(value.get("pr_number"), "pr_number"),
        )


@dataclass(frozen=True, slots=True)
class OperatorAppStatus:
    provider_app_id: int
    slug: str
    owner: str
    permissions: tuple[tuple[str, str], ...]
    events: tuple[str, ...]

    def to_mapping(self) -> dict[str, object]:
        return {
            "app_id": self.provider_app_id,
            "events": list(self.events),
            "owner": self.owner,
            "permissions": dict(self.permissions),
            "slug": self.slug,
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "OperatorAppStatus":
        if set(value) != {"app_id", "events", "owner", "permissions", "slug"}:
            raise GitHubGatewayProtocolError(
                "gateway response fields do not match the operator status contract"
            )
        raw_permissions = value.get("permissions")
        raw_events = value.get("events")
        if not isinstance(raw_permissions, Mapping) or not isinstance(
            raw_events, list
        ):
            raise GitHubGatewayProtocolError("gateway returned invalid App metadata")
        permission_mapping = cast(Mapping[object, object], raw_permissions)
        event_values = cast(list[object], raw_events)
        if any(
            not isinstance(name, str) or not isinstance(level, str)
            for name, level in permission_mapping.items()
        ) or any(not isinstance(event, str) or not event for event in event_values):
            raise GitHubGatewayProtocolError("gateway returned invalid App metadata")
        return cls(
            provider_app_id=_positive(value.get("app_id"), "app_id"),
            slug=_text(value.get("slug"), "slug", 100),
            owner=_text(value.get("owner"), "owner", 100),
            permissions=tuple(
                sorted(cast(Mapping[str, str], permission_mapping).items())
            ),
            events=tuple(cast(list[str], event_values)),
        )

ReviewSourceOperation = Literal[
    "pull", "pull_identity", "changed_files", "large_diff", "diff", "file", "added_file_patch",
    "graph_subject", "archive", "documentation_comparison", "documentation_file", "documentation_policy",
]


@dataclass(frozen=True, slots=True)
class ReviewSourceRequest:
    """Closed source operation plus durable run and worker lease identity."""

    operation: ReviewSourceOperation
    run_id: int
    job_id: int
    lease_generation: int
    per_page: int | None = None
    page: int | None = None
    path: str | None = None
    side: Literal["head", "base", "comparison"] | None = None
    start_line: int | None = None
    max_lines: int | None = None
    max_chars: int | None = None
    blob_sha: str | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "ReviewSourceRequest":
        operation = value.get("operation")
        if not isinstance(operation, str):
            raise GitHubGatewayProtocolError("source operation must be text")
        common = {"operation", "run_id", "job_id", "lease_generation"}
        expected = {
            "pull": common,
            "pull_identity": common,
            "graph_subject": common,
            "archive": common,
            "documentation_comparison": common,
            "documentation_policy": common | {"side"},
            "changed_files": common | {"per_page", "page"},
            "diff": common,
            "large_diff": common,
            "file": common
            | {"path", "side", "start_line", "max_lines", "max_chars"},
            "documentation_file": common
            | {"path", "side", "start_line", "max_lines", "max_chars"},
            "added_file_patch": common | {"path", "blob_sha"},
        }.get(operation)
        if expected is None or set(value) != expected:
            raise GitHubGatewayProtocolError(
                "gateway request fields do not match a source operation"
            )
        request = cls(
            operation=cast(ReviewSourceOperation, operation),
            run_id=_positive(value.get("run_id"), "run_id"),
            job_id=_positive(value.get("job_id"), "job_id"),
            lease_generation=_positive(
                value.get("lease_generation"), "lease_generation"
            ),
        )
        if operation == "documentation_policy":
            policy_side = value.get("side")
            if policy_side not in {"head", "base"}:
                raise GitHubGatewayProtocolError("policy side must be head or base")
            return cls(operation="documentation_policy", run_id=request.run_id,
                       job_id=request.job_id, lease_generation=request.lease_generation,
                       side=cast(Literal["head", "base"], policy_side))
        if operation == "changed_files":
            per_page = _positive(value.get("per_page"), "per_page")
            allowed_page_sizes = frozenset(
                (*changed_files.DEFAULT_PER_PAGE_SEQUENCE, 1)
            )
            if per_page not in allowed_page_sizes:
                raise GitHubGatewayProtocolError("per_page is not supported")
            page = _positive(value.get("page"), "page")
            if page > changed_files.GITHUB_PR_FILES_LIMIT:
                raise GitHubGatewayProtocolError("page exceeds the provider limit")
            return cls(
                operation="changed_files",
                run_id=request.run_id,
                job_id=request.job_id,
                lease_generation=request.lease_generation,
                per_page=per_page,
                page=page,
            )
        if operation == "added_file_patch":
            blob_sha = value.get("blob_sha")
            if not isinstance(blob_sha, str) or not GIT_BLOB_SHA_RE.fullmatch(blob_sha):
                raise GitHubGatewayProtocolError("blob_sha must be a lowercase Git blob SHA")
            return cls(
                operation="added_file_patch",
                run_id=request.run_id,
                job_id=request.job_id,
                lease_generation=request.lease_generation,
                path=_source_path(value.get("path")),
                blob_sha=blob_sha,
            )
        if operation in {"file", "documentation_file"}:
            path = _source_path(value.get("path"))
            # Documentation evidence requires a normalized path. Never rewrite a Git name.
            if operation == "documentation_file" and path != path.strip():
                raise GitHubGatewayProtocolError("documentation evidence path must be exact")
            side = value.get("side")
            allowed_sides = {"head", "base", "comparison"} if operation == "documentation_file" else {"head", "base"}
            if side not in allowed_sides:
                raise GitHubGatewayProtocolError("side is not supported by this source operation")
            start_line = _positive(value.get("start_line"), "start_line")
            max_lines = _positive(value.get("max_lines"), "max_lines")
            if max_lines > capacity.SOURCE_PAGE_MAX_LINES:
                raise GitHubGatewayProtocolError("max_lines exceeds the source page limit")
            max_chars = _positive(value.get("max_chars"), "max_chars")
            if not (
                capacity.MIN_TEXT_PAGE_CHARS
                <= max_chars
                <= capacity.DEFAULT_RESULT_MAX_CHARS
            ):
                raise GitHubGatewayProtocolError("max_chars is outside the source page limit")
            return cls(
                operation=cast(Literal["file", "documentation_file"], operation),
                run_id=request.run_id,
                job_id=request.job_id,
                lease_generation=request.lease_generation,
                path=path,
                side=cast(Literal["head", "base", "comparison"], side),
                start_line=start_line,
                max_lines=max_lines,
                max_chars=max_chars,
            )
        return request


SourceResult = ReviewPullIdentity | ReviewPullSource | ReviewSourceBytes | ReviewFilePage | ReviewFilePatch | ReviewComparison | ReviewPolicySource | GraphSubject | bytes
ProviderResult = TypeVar("ProviderResult")


def _feedback_status_message(status: FeedbackAcknowledgementStatus, *, purpose: ReviewPurpose = ReviewPurpose.CODE) -> str:
    if status == "no_mapping":
        return FEEDBACK_NO_CURRENT_REVIEW
    if status == "not_current":
        return FEEDBACK_NOT_CURRENT_REVIEW
    if status == "stale":
        return FEEDBACK_STALE_CONTEXT
    if status == "unsupported":
        return FEEDBACK_UNSUPPORTED_COMMAND
    if status == "invalid":
        return "\n".join((FEEDBACK_COMMAND_NOT_RECOGNIZED, "", *usage_lines(documentation=purpose is ReviewPurpose.DOCUMENTATION)))
    raise GitHubGatewayProtocolError("recorded feedback has no status message")


def _feedback_acknowledgement_marker(comment_id: int) -> str:
    return f"<!-- review-agent:feedback-ack source-comment={comment_id} -->"


@dataclass(frozen=True, slots=True)
class AuthorizedReviewSnapshot:
    """Bounded provider facts verified for one live durable delivery lease."""

    provider_installation_id: int
    provider_repository_id: int
    repository: str
    pr_number: int
    comment_id: int | None
    sender_login: str
    base_sha: str
    head_sha: str
    purpose: ReviewPurpose = ReviewPurpose.CODE
    trigger: Literal["manual", "automatic", "check_rerun"] = "manual"
    state: str = "open"
    draft: bool | None = None
    base_ref: str | None = None

    @classmethod
    def from_mapping(
        cls, value: Mapping[str, object]
    ) -> "AuthorizedReviewSnapshot":
        expected = {
            "provider_installation_id",
            "provider_repository_id",
            "repository",
            "pr_number",
            "comment_id",
            "sender_login",
            "base_sha",
            "head_sha",
        }
        try:
            purpose = ReviewPurpose(str(value.get("purpose", "code")))
        except ValueError as exc:
            raise GitHubGatewayProtocolError("review purpose is invalid") from exc
        if purpose is ReviewPurpose.DOCUMENTATION:
            expected |= {"purpose", "trigger", "state", "draft", "base_ref"}
            if value.get("trigger") not in {"manual", "automatic", "check_rerun"} or (value.get("draft") is not None and type(value["draft"]) is not bool):
                raise GitHubGatewayProtocolError("documentation snapshot trigger/readiness is invalid")
        if set(value) != expected:
            raise GitHubGatewayProtocolError(
                "gateway response fields do not match the authorize contract"
            )
        if (value.get("trigger", "manual") == "manual") != (value.get("comment_id") is not None):
            raise GitHubGatewayProtocolError("review trigger and comment identity do not agree")
        if value.get("state", "open") not in {"open", "closed"}:
            raise GitHubGatewayProtocolError("pull request state is invalid")
        return cls(
            provider_installation_id=_positive(
                value.get("provider_installation_id"), "provider_installation_id"
            ),
            provider_repository_id=_positive(
                value.get("provider_repository_id"), "provider_repository_id"
            ),
            repository=_text(value.get("repository"), "repository", 260),
            pr_number=_positive(value.get("pr_number"), "pr_number"),
            comment_id=_positive(value["comment_id"], "comment_id") if value.get("comment_id") is not None else None,
            sender_login=_text(value.get("sender_login"), "sender_login", 120),
            base_sha=_text(value.get("base_sha"), "base_sha", 128),
            head_sha=_text(value.get("head_sha"), "head_sha", 128),
            purpose=purpose, trigger=cast(Literal["manual", "automatic", "check_rerun"], value.get("trigger", "manual")),
            state=_text(value.get("state", "open"), "state", 20),
            draft=cast(bool | None, value.get("draft")),
            base_ref=_text(value["base_ref"], "base_ref", 255) if value.get("base_ref") is not None else None,
        )

    def to_mapping(self) -> dict[str, object]:
        result: dict[str, object] = {
            "provider_installation_id": self.provider_installation_id,
            "provider_repository_id": self.provider_repository_id,
            "repository": self.repository,
            "pr_number": self.pr_number,
            "comment_id": self.comment_id,
            "sender_login": self.sender_login,
            "base_sha": self.base_sha,
            "head_sha": self.head_sha,
        }

        if self.purpose is ReviewPurpose.DOCUMENTATION:
            result.update(purpose=self.purpose.value, trigger=self.trigger, state=self.state, draft=self.draft, base_ref=self.base_ref)
        return result


@dataclass(frozen=True, slots=True)
class AuthorizedFeedback:
    """Current provider authorization facts for one normalized feedback command."""

    provider_installation_id: int
    provider_repository_id: int
    repository: str
    pr_number: int
    comment_id: int
    sender_id: int
    sender_login: str
    author_association: str
    authorization_version: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> "AuthorizedFeedback":
        expected = {
            "provider_installation_id",
            "provider_repository_id",
            "repository",
            "pr_number",
            "comment_id",
            "sender_id",
            "sender_login",
            "author_association",
            "authorization_version",
        }
        if set(value) != expected:
            raise GitHubGatewayProtocolError(
                "gateway response fields do not match the feedback contract"
            )
        authorization_version = _text(
            value.get("authorization_version"), "authorization_version", 80
        )
        if re.fullmatch(r"sha256:[0-9a-f]{64}", authorization_version) is None:
            raise GitHubGatewayProtocolError("authorization_version is invalid")
        return cls(
            provider_installation_id=_positive(
                value.get("provider_installation_id"), "provider_installation_id"
            ),
            provider_repository_id=_positive(
                value.get("provider_repository_id"), "provider_repository_id"
            ),
            repository=_text(value.get("repository"), "repository", 260),
            pr_number=_positive(value.get("pr_number"), "pr_number"),
            comment_id=_positive(value.get("comment_id"), "comment_id"),
            sender_id=_positive(value.get("sender_id"), "sender_id"),
            sender_login=_text(value.get("sender_login"), "sender_login", 120),
            author_association=_text(
                value.get("author_association"), "author_association", 80
            ),
            authorization_version=authorization_version,
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "provider_installation_id": self.provider_installation_id,
            "provider_repository_id": self.provider_repository_id,
            "repository": self.repository,
            "pr_number": self.pr_number,
            "comment_id": self.comment_id,
            "sender_id": self.sender_id,
            "sender_login": self.sender_login,
            "author_association": self.author_association,
            "authorization_version": self.authorization_version,
        }


@dataclass(frozen=True, slots=True)
class _IssueCommentCommand:
    provider_installation_id: int
    provider_repository_id: int
    repository: str
    pr_number: int
    comment_id: int | None
    sender_id: int
    sender_login: str
    author_association: str

    purpose: ReviewPurpose = ReviewPurpose.CODE
    trigger: Literal["manual", "automatic", "check_rerun"] = "manual"


@dataclass(frozen=True, slots=True)
class _ReviewAcknowledgementTarget:
    provider_repository_id: int
    repository: str
    comment_id: int


def _issue_comment_command(
    delivery: webhook_deliveries.WebhookDelivery,
    *,
    expected_category: webhook_deliveries.CommandCategory,
) -> _IssueCommentCommand:
    payload = delivery.normalized_payload
    if delivery.normalized_schema_version != 1:
        raise GitHubGatewayRejected("unsupported_normalized_schema")
    if (
        delivery.command_category is not expected_category
        or not isinstance(payload, Mapping)
        or payload.get("kind") != "issue_comment"
    ):
        raise GitHubGatewayRejected("invalid_normalized_payload")
    installation_id = delivery.provider_installation_id
    repository_id = delivery.provider_repository_id
    repository = delivery.repository_full_name
    if installation_id is None or repository_id is None or repository is None:
        raise GitHubGatewayRejected("invalid_normalized_payload")
    try:
        return _IssueCommentCommand(
            provider_installation_id=_positive(
                installation_id, "provider_installation_id"
            ),
            provider_repository_id=_positive(repository_id, "provider_repository_id"),
            repository=_text(repository, "repository", 260),
            pr_number=_positive(payload.get("pr_number"), "pr_number"),
            comment_id=_positive(payload.get("comment_id"), "comment_id"),
            sender_id=_positive(payload.get("sender_id"), "sender_id"),
            sender_login=_text(payload.get("sender_login"), "sender_login", 120),
            author_association=_text(
                payload.get("author_association"), "author_association", 80
            ),
            purpose=ReviewPurpose(str(payload.get("purpose", "code"))),
        )
    except GitHubGatewayProtocolError as exc:
        raise GitHubGatewayRejected("invalid_normalized_payload") from exc


class ReviewGitHubGateway:
    """Authorize and execute fixed GitHub operations without exposing credentials."""

    def __init__(
        self,
        *,
        postgres: PostgreSQLRuntime,
        tokens: GitHubAppTokenService,
        profile: str,
        github_factory: Callable[[str], GitHubReadClient] | None = None,
        feedback_factory: Callable[[str], GitHubIssueCommentGateway] | None = None,
        graph_policy: GraphPolicy = GraphPolicy(),
    ) -> None:
        self._postgres = postgres
        self._tokens = tokens
        self._profile = _text(profile, "profile", 80)
        self._github_factory = github_factory or _gateway_github_client
        self._feedback_factory = feedback_factory or _gateway_feedback_client
        self._file_cache = ReviewFileCache()
        self._comparisons = ReviewFileCache(max_bytes=2 * git_snapshot.MAX_COMPRESSED, max_entries=4)
        self._comparison_lock = Lock()
        self._graph_policy = graph_policy

    def expire_idle_sources(self) -> None:
        self._file_cache.expire_idle()
        self._comparisons.expire_idle()

    def authorize_review_delivery(
        self,
        *,
        delivery_id: int,
        lease_owner: str,
        lease_generation: int,
    ) -> AuthorizedReviewSnapshot:
        command = self._require_authority(
            delivery_id=delivery_id,
            lease_owner=lease_owner,
            lease_generation=lease_generation,
        )
        snapshot = self._provider_snapshot(command, webhook_deliveries.CommandCategory.REVIEW)
        self._validate_pull_snapshot(snapshot, provider_repository_id=command.provider_repository_id,
            repository=command.repository, pr_number=command.pr_number,
            allow_closed=command.trigger == "automatic")
        self._require_authority(
            delivery_id=delivery_id,
            lease_owner=lease_owner,
            lease_generation=lease_generation,
        )
        return AuthorizedReviewSnapshot(
            provider_installation_id=command.provider_installation_id,
            provider_repository_id=command.provider_repository_id,
            repository=snapshot.repository,
            pr_number=snapshot.number,
            comment_id=command.comment_id,
            sender_login=command.sender_login,
            base_sha=snapshot.base_sha,
            head_sha=snapshot.head_sha,
            purpose=command.purpose, trigger=command.trigger, state=snapshot.state,
            draft=snapshot.draft, base_ref=snapshot.base_ref,
        )

    def authorize_feedback_delivery(
        self,
        *,
        delivery_id: int,
        lease_owner: str,
        lease_generation: int,
    ) -> AuthorizedFeedback:
        command = self._require_authority(
            delivery_id=delivery_id,
            lease_owner=lease_owner,
            lease_generation=lease_generation,
            command_category=webhook_deliveries.CommandCategory.FEEDBACK,
        )
        snapshot = self._provider_snapshot(command, webhook_deliveries.CommandCategory.FEEDBACK)
        self._validate_snapshot(command, snapshot)
        self._require_authority(
            delivery_id=delivery_id,
            lease_owner=lease_owner,
            lease_generation=lease_generation,
            command_category=webhook_deliveries.CommandCategory.FEEDBACK,
        )
        assert command.comment_id is not None
        return AuthorizedFeedback(
            provider_installation_id=command.provider_installation_id,
            provider_repository_id=command.provider_repository_id,
            repository=snapshot.repository,
            pr_number=snapshot.number,
            comment_id=command.comment_id,
            sender_id=command.sender_id,
            sender_login=command.sender_login,
            author_association=command.author_association,
            authorization_version=_FEEDBACK_AUTHORIZATION_VERSION,
        )

    def acknowledge_review(
        self,
        *,
        run_id: int,
    ) -> bool:
        target = self._require_review_acknowledgement(run_id)

        def operation(token: str) -> bool:
            github = self._feedback_factory(token)
            current = self._require_review_acknowledgement(run_id)
            if current != target:
                raise GitHubGatewayRejected("review_acknowledgement_changed")
            github.create_issue_comment_reaction(
                target.repository, target.comment_id, "eyes"
            )
            return True

        return run_publication_operation(
            self._tokens,
            target.provider_repository_id,
            operation,
            purpose="publication",
            fallback="github_feedback_failed",
        )

    def acknowledge_feedback(
        self,
        *,
        delivery_id: int,
        lease_owner: str,
        lease_generation: int,
        status: FeedbackAcknowledgementStatus,
    ) -> bool:
        command = self._require_authority(
            delivery_id=delivery_id,
            lease_owner=lease_owner,
            lease_generation=lease_generation,
            command_category=webhook_deliveries.CommandCategory.FEEDBACK,
        )

        def operation(token: str) -> bool:
            github = self._feedback_factory(token)
            reaction = "+1" if status == "recorded" else "confused"
            assert command.comment_id is not None
            marker = _feedback_acknowledgement_marker(command.comment_id)
            comment_exists = False
            if status != "recorded":
                login = self._tokens.app_bot_login().casefold()
                comment_exists = any(
                    item.author_login.casefold() == login and marker in item.body
                    for item in github.list_issue_comments(
                        command.repository,
                        command.pr_number,
                        newest_first=True,
                    )
                )
            self._require_authority(
                delivery_id=delivery_id,
                lease_owner=lease_owner,
                lease_generation=lease_generation,
                command_category=webhook_deliveries.CommandCategory.FEEDBACK,
            )
            if status != "recorded" and not comment_exists:
                github.create_issue_comment(
                    command.repository,
                    command.pr_number,
                    f"{_feedback_status_message(status, purpose=command.purpose)}\n\n{marker}",
                )
            github.create_issue_comment_reaction(
                command.repository, command.comment_id, reaction
            )
            return True

        return run_publication_operation(
            self._tokens,
            command.provider_repository_id,
            operation,
            purpose="publication",
            fallback="github_feedback_failed",
        )

    @staticmethod
    def _current_pull(scope: review_runs.ReviewRunScope, pull: ReviewPullSource) -> bool:
        payload = pull.payload
        return (
            payload["state"] == "open" and payload["base"]["sha"] == scope.base_sha
            and payload["head"]["sha"] == scope.head_sha
        )

    def _large_diff(
        self, github: GitHubReadClient, scope: review_runs.ReviewRunScope, *, deadline: float,
    ) -> bytes:
        # Even a cache hit passes through installation, run and lease checks.
        key = ReviewComparisonKey.from_scope(scope)
        cached = self._comparisons.get(key)
        if cached is not None:
            return cached
        try:
            pull = read_review_pull(github, scope)
        except (GitHubReadError, OSError, IncompleteRead) as exc:
            # Only the initial listing may fall back to REST on its final attempt.
            if scope.registered_file_count is None and _comparison_interrupted(exc):
                raise GitHubGatewayRetryable("large_diff_interrupted") from exc
            raise
        if not self._current_pull(scope, pull):
            raise GitHubGatewayRejected("large_diff_unavailable")
        count = pull.payload.get("changed_files", 0)
        registered = scope.registered_file_count
        if (
            registered is not None and registered > changed_files.GITHUB_PR_FILES_LIMIT
            and count != registered
        ):
            raise GitHubGatewayRetryable("github_read_unavailable")
        if not changed_files.GITHUB_PR_FILES_LIMIT < count <= git_snapshot.MAX_FILES:
            if registered is None:
                # The worker just saw an eligible count on these same revisions.
                # Retry inconsistent metadata before freezing a REST prefix.
                raise GitHubGatewayRetryable("large_diff_interrupted")
            raise GitHubGatewayRejected("large_diff_unavailable")
        # No DB connection is held while downloading. Coalesce simultaneous
        # misses for the same run and keep scratch space bounded across teams.
        # Reserve one 10s comparison request. A waiter may get the finished
        # result even if there is no longer time for another cold download.
        wait = max(0.0, min(40.0, deadline - time.monotonic() - 10))
        if not self._comparison_lock.acquire(timeout=wait):
            raise GitHubGatewayRetryable("large_diff_busy")
        try:
            cached = self._comparisons.get(key)
            if cached is not None:
                return cached
            try:
                if time.monotonic() + 10 > deadline:
                    raise GitHubGatewayRetryable("large_diff_busy")
                comparison = read_review_comparison(github, scope)
                if time.monotonic() + git_snapshot.DOWNLOAD_SECONDS > deadline:
                    raise GitHubGatewayRetryable("large_diff_busy")
                data = github.request_large_diff(scope.repository, comparison.comparison_sha, scope.head_sha)
            except (GitHubReadError, OSError, IncompleteRead) as exc:
                if _comparison_interrupted(exc):
                    raise GitHubGatewayRetryable("large_diff_interrupted") from exc
                if isinstance(exc, GitHubReadError) and (
                    exc.kind in {"response_too_large", "diff_unavailable"} or exc.status == 422
                ):
                    raise GitHubGatewayRejected("large_diff_unavailable") from exc
                raise
            except (git_snapshot.SnapshotUnavailable, GitHubComparisonUnavailable) as exc:
                raise GitHubGatewayRejected("large_diff_unavailable") from exc
            self._comparisons.put(key, data)
            return data
        finally:
            self._comparison_lock.release()

    def read_review_source(self, request: ReviewSourceRequest) -> SourceResult:
        # Keep 10s of the client's 90s budget for final authorization and transfer.
        deadline = time.monotonic() + 80
        scope = self._require_source_authority(
            run_id=request.run_id,
            job_id=request.job_id,
            lease_generation=request.lease_generation,
        )
        if request.operation == "pull_identity":
            return ReviewPullIdentity(scope.repository, scope.pr_number)
        if request.operation in {"documentation_comparison", "documentation_file", "documentation_policy"}:
            if scope.run.purpose is not ReviewPurpose.DOCUMENTATION:
                raise GitHubGatewayRejected("documentation_review_required")
        comparison_sha = None
        if request.operation == "documentation_comparison":
            with self._postgres.transaction() as connection:
                stored = documentation_reviews.get_result(connection, run_id=scope.run.id)
            if stored is not None:
                if stored.comparison_sha is None:
                    raise GitHubGatewayRejected("documentation_comparison_unavailable")
                return ReviewComparison(stored.base_sha, stored.head_sha, stored.comparison_sha)
        elif request.operation in {"documentation_file", "documentation_policy"}:
            with self._postgres.transaction() as connection:
                stored = documentation_reviews.get_result(connection, run_id=scope.run.id)
            if stored is None or stored.frozen:
                raise GitHubGatewayRejected("documentation_evidence_not_writable")
            comparison_sha = stored.comparison_sha
            if request.side == "comparison" and comparison_sha is None:
                raise GitHubGatewayRejected("documentation_comparison_unavailable")
        if request.operation in {"graph_subject", "archive"}:
            subject = GraphSubject(
                scope.provider_repository_id, scope.repository, scope.head_sha,
                self._graph_policy.enabled,
                self._graph_policy.embeddings,
            )
            if request.operation == "graph_subject":
                return subject
            if not subject.enabled:
                raise GitHubGatewayRejected("code_graph_disabled")
            archive = self._provider_source(
                scope.provider_repository_id,
                lambda github: github.request_archive(
                    scope.repository, scope.head_sha, max_bytes=ARCHIVE_MAX_BYTES,
                ),
            )
            self._require_source_authority(
                run_id=request.run_id, job_id=request.job_id,
                lease_generation=request.lease_generation,
            )
            return archive
        if request.operation == "pull":
            def operation(github: GitHubReadClient) -> SourceResult:
                return read_review_pull(github, scope)
        elif request.operation == "documentation_comparison":
            def operation(github: GitHubReadClient) -> SourceResult:
                return read_review_comparison(github, scope)
        elif request.operation == "documentation_policy":
            assert request.side is not None
            policy_side = request.side
            def operation(github: GitHubReadClient) -> SourceResult:
                return read_documentation_policy(github, scope, side=policy_side)
        elif request.operation == "large_diff":
            if scope.run.purpose is not ReviewPurpose.CODE:
                raise GitHubGatewayRejected("code_review_required")

            def operation(github: GitHubReadClient) -> SourceResult:
                return self._large_diff(github, scope, deadline=deadline)
        elif request.operation == "changed_files":
            assert request.per_page is not None and request.page is not None
            per_page = request.per_page
            page = request.page

            def operation(github: GitHubReadClient) -> SourceResult:
                return read_changed_files_page(
                    github, scope, per_page=per_page, page=page
                )
        elif request.operation == "diff":
            def operation(github: GitHubReadClient) -> SourceResult:
                return read_review_diff(github, scope)
        elif request.operation == "added_file_patch":
            assert request.path is not None and request.blob_sha is not None
            patch_path = request.path
            patch_blob = request.blob_sha

            def operation(github: GitHubReadClient) -> SourceResult:
                return read_added_file_patch(
                    github, scope, path=patch_path, blob_sha=patch_blob,
                    cache=self._file_cache,
                )
        else:
            assert (
                request.path is not None
                and request.side is not None
                and request.start_line is not None
                and request.max_lines is not None
                and request.max_chars is not None
            )
            path = request.path
            side = request.side
            start_line = request.start_line
            max_lines = request.max_lines
            max_chars = request.max_chars

            def operation(github: GitHubReadClient) -> SourceResult:
                return read_review_file_page(
                    github,
                    scope,
                    path=path,
                    side=side,
                    start_line=start_line,
                    max_lines=max_lines,
                    max_chars=max_chars,
                    cache=self._file_cache,
                    comparison_sha=comparison_sha,
                    require_regular=request.operation == "documentation_file",
                )
        result = self._provider_source(scope.provider_repository_id, operation)
        self._require_source_authority(
            run_id=request.run_id,
            job_id=request.job_id,
            lease_generation=request.lease_generation,
        )
        if (
            isinstance(result, ReviewPullSource)
            and changed_files.GITHUB_PR_FILES_LIMIT < result.payload.get("changed_files", 0) <= git_snapshot.MAX_FILES
            and self._current_pull(scope, result)
        ):
            # Workers also check the live pull on local diff hits. Keep this
            # comparison warm for the next part without another provider call.
            self._comparisons.get(ReviewComparisonKey.from_scope(scope))
        if request.operation in {"documentation_comparison", "documentation_file"}:
            try:
                with self._postgres.transaction() as connection:
                    review_runs.lock_run(connection, scope.run.id)
                    jobs.require_live_lease(
                        connection, job_id=request.job_id, review_run_id=scope.run.id,
                        lease_generation=request.lease_generation,
                    )
                    if isinstance(result, ReviewComparison):
                        documentation_reviews.initialize(
                            connection, run_id=scope.run.id, comparison_sha=result.comparison_sha,
                        )
                    elif isinstance(result, ReviewFilePage):
                        assert request.path is not None and request.side is not None
                        role = EvidenceRole.POLICY if request.side == "base" else EvidenceRole(request.side)
                        has_lines = result.complete_lines > 0
                        reason = (
                            result.state if result.state != "ok" else
                            "partial_line" if result.partial_line else
                            "range_unavailable" if result.total_lines > 0 and not has_lines else None
                        )
                        documentation_reviews.record_evidence(
                            connection, run_id=scope.run.id, evidence=EvidenceRead(
                                path=request.path, role=role, revision=result.revision,
                                blob_sha=result.blob_sha,
                                start_line=result.start_line if has_lines else None,
                                end_line=result.start_line + result.complete_lines - 1 if has_lines else None,
                                content_sha256=hashlib.sha256(result.content.encode("utf-8")).hexdigest(),
                                total_lines=result.total_lines if result.state == "ok" else None,
                                unavailable_reason=reason,
                            ),
                        )
            except DocumentationReviewError as exc:
                raise GitHubGatewayRejected("documentation_evidence_rejected") from exc
        return result

    def embed_code_graph(
        self, identity: GraphIdentity, payload: Mapping[str, object]
    ) -> dict[str, object]:
        self._require_source_authority(
            run_id=identity.run_id, job_id=identity.job_id,
            lease_generation=identity.lease_generation,
        )
        policy = self._graph_policy
        if (not policy.enabled
                or policy.embeddings != "openai" or not policy.openai_api_key):
            raise GitHubGatewayRejected("code_graph_embeddings_disabled")
        texts = embedding_inputs(payload)
        try:
            result = openai_embeddings(texts, policy.openai_api_key)
        except GraphError as exc:
            raise GitHubGatewayRetryable("code_graph_embeddings_unavailable") from exc
        self._require_source_authority(
            run_id=identity.run_id, job_id=identity.job_id,
            lease_generation=identity.lease_generation,
        )
        return result

    def operator_smoke(
        self, *, repository: str, pr_number: int
    ) -> OperatorSmokeResult:
        """Prove one enabled same-repository PR is readable and publishable."""
        resolved_repository = _text(repository, "repository", 260)
        resolved_pr_number = _positive(pr_number, "pr_number")
        access = self._require_operator_repository(resolved_repository)

        def read(github: GitHubReadClient) -> PullSnapshot:
            return read_pull_snapshot(
                github, resolved_repository, resolved_pr_number
            )

        snapshot = self._provider_source(
            access.provider_repository_id, read
        )
        assert isinstance(snapshot, PullSnapshot)
        self._validate_pull_snapshot(
            snapshot,
            provider_repository_id=access.provider_repository_id,
            repository=access.full_name,
            pr_number=resolved_pr_number,
        )
        try:
            self._tokens.token_for(
                access.provider_repository_id, purpose="publication"
            )
        except GitHubAppTokenRetryable as exc:
            raise GitHubGatewayRetryable("token_exchange_unavailable", retry_at=exc.retry_at) from exc
        except GitHubAppTokenPermanent as exc:
            raise GitHubGatewayRejected("provider_authorization_denied") from exc
        except github_app.GitHubAppRepositoryUnauthorized as exc:
            raise GitHubGatewayRejected(exc.reason) from exc
        current = self._require_operator_repository(resolved_repository)
        if current.provider_repository_id != access.provider_repository_id:
            raise GitHubGatewayRejected("repository_not_authorized")
        return OperatorSmokeResult(
            repository_id=access.provider_repository_id,
            repository=snapshot.repository,
            pr_number=snapshot.number,
            base_sha=snapshot.base_sha,
            head_sha=snapshot.head_sha,
            publication_permission=True,
        )

    def operator_status(self) -> OperatorAppStatus:
        """Return secret-free GitHub App metadata proved with App authentication."""
        try:
            identity = self._tokens.app_identity()
        except GitHubAppTokenRetryable as exc:
            raise GitHubGatewayRetryable("github_app_status_unavailable", retry_at=exc.retry_at) from exc
        except GitHubAppTokenPermanent as exc:
            raise GitHubGatewayRejected("github_app_status_invalid") from exc
        return OperatorAppStatus(
            provider_app_id=identity.provider_app_id,
            slug=identity.slug,
            owner=identity.owner_login,
            permissions=identity.permissions,
            events=identity.events,
        )

    def _require_operator_repository(
        self, repository: str
    ) -> github_app.RepositoryAccessState:
        try:
            with self._postgres.transaction() as connection:
                access = github_app.get_repository_access_by_full_name(
                    connection, repository
                )
                github_app.authorize_review_read(
                    connection,
                    access.provider_repository_id,
                    profile_key=self._profile,
                )
                github_app.authorize_review_publication(
                    connection,
                    access.provider_repository_id,
                    profile_key=self._profile,
                )
                return access
        except github_app.GitHubAppRepositoryUnauthorized as exc:
            raise GitHubGatewayRejected(exc.reason) from exc
        except github_app.GitHubAppStateError as exc:
            raise GitHubGatewayRejected("repository_not_authorized") from exc

    def _require_source_authority(
        self,
        *,
        run_id: int,
        job_id: int,
        lease_generation: int,
    ) -> review_runs.ReviewRunScope:
        try:
            with self._postgres.transaction() as connection:
                resolved_run_id = ReviewRunId(_positive(run_id, "run_id"))
                jobs.require_live_lease(
                    connection,
                    job_id=_positive(job_id, "job_id"),
                    review_run_id=resolved_run_id,
                    lease_generation=_positive(
                        lease_generation, "lease_generation"
                    ),
                )
                scope = review_runs.get_run_scope(connection, resolved_run_id)
                github_app.authorize_review_read(
                    connection,
                    scope.provider_repository_id,
                    profile_key=self._profile,
                )
                if scope.run.purpose is ReviewPurpose.DOCUMENTATION:
                    github_app.authorize_documentation_review(
                        connection, scope.provider_repository_id, profile_key=self._profile,
                    )
                return scope
        except (
            jobs.ReviewJobError,
            review_runs.ReviewRunError,
        ) as exc:
            raise GitHubGatewayRejected("review_job_lease_lost") from exc
        except github_app.GitHubAppRepositoryUnauthorized as exc:
            raise GitHubGatewayRejected(exc.reason) from exc

    def _provider_source(
        self,
        provider_repository_id: int,
        operation: Callable[[GitHubReadClient], ProviderResult],
    ) -> ProviderResult:
        attempt = 0
        while True:
            try:
                token = self._tokens.token_for(provider_repository_id)
                return operation(self._github_factory(token.value))
            except GitHubAppTokenRetryable as exc:
                raise GitHubGatewayRetryable("token_exchange_unavailable", retry_at=exc.retry_at) from exc
            except GitHubAppTokenPermanent as exc:
                raise GitHubGatewayRejected("provider_authorization_denied") from exc
            except github_app.GitHubAppRepositoryUnauthorized as exc:
                raise GitHubGatewayRejected(exc.reason) from exc
            except GitHubReadError as exc:
                if exc.kind == "unauthorized" and attempt == 0:
                    self._tokens.invalidate(provider_repository_id)
                    attempt += 1
                    continue
                raise _github_read_failure(exc) from exc
            except (ConnectionError, IncompleteRead) as exc:
                raise GitHubGatewayRetryable("github_read_unavailable") from exc
            except GitHubComparisonUnavailable as exc:
                raise GitHubGatewayRejected("documentation_comparison_unavailable") from exc
            except GitHubSourceError as exc:
                raise GitHubGatewayRejected("github_read_invalid") from exc

    def _require_authority(
        self,
        *,
        delivery_id: int,
        lease_owner: str,
        lease_generation: int,
        command_category: webhook_deliveries.CommandCategory = (
            webhook_deliveries.CommandCategory.REVIEW
        ),
    ) -> _IssueCommentCommand:
        try:
            with self._postgres.transaction() as connection:
                delivery = webhook_deliveries.require_live_delivery(
                    connection,
                    delivery_id=delivery_id,
                    lease_owner=lease_owner,
                    lease_generation=lease_generation,
                )
                command = self._delivery_command(connection, delivery, command_category)
        except (
            webhook_deliveries.DeliveryLeaseLost,
            webhook_deliveries.DeliveryNotFound,
        ) as exc:
            raise GitHubGatewayRejected("delivery_lease_lost") from exc
        try:
            with self._postgres.transaction() as connection:
                github_app.authorize_review_admission(
                    connection,
                    provider_repository_id=command.provider_repository_id,
                    provider_installation_id=command.provider_installation_id,
                    profile_key=self._profile,
                )
                if command.purpose is ReviewPurpose.DOCUMENTATION:
                    github_app.authorize_documentation_review(connection, command.provider_repository_id,
                        profile_key=self._profile, automatic=command.trigger == "automatic")
            return command
        except github_app.GitHubAppDocumentationUnauthorized as exc:
            raise GitHubGatewayRejected(exc.reason) from exc
        except github_app.GitHubAppRepositoryUnauthorized:
            if command.trigger == "automatic":
                raise GitHubGatewayRejected("repository_not_authorized")

        # A change during the GitHub verification voids it. Admission still takes
        # a repository another command enabled; otherwise verify once more, and
        # defer the delivery after a second change in a row.
        for _ in range(2):
            activated = self._activate_automatic_repository(
                command, delivery_id=delivery_id, lease_owner=lease_owner,
                lease_generation=lease_generation, category=command_category,
            )
            try:
                with self._postgres.transaction() as connection:
                    current_delivery = webhook_deliveries.require_live_delivery(
                        connection,
                        delivery_id=delivery_id,
                        lease_owner=lease_owner,
                        lease_generation=lease_generation,
                    )
                    current = self._delivery_command(connection, current_delivery, command_category)
                    if current != command:
                        raise GitHubGatewayRejected("delivery_subject_changed")
                    github_app.authorize_review_admission(
                        connection,
                        provider_repository_id=current.provider_repository_id,
                        provider_installation_id=current.provider_installation_id,
                        profile_key=self._profile,
                    )
                    if current.purpose is ReviewPurpose.DOCUMENTATION:
                        github_app.authorize_documentation_review(connection, current.provider_repository_id,
                            profile_key=self._profile, automatic=current.trigger == "automatic")
                    return current
            except (
                webhook_deliveries.DeliveryLeaseLost,
                webhook_deliveries.DeliveryNotFound,
            ) as exc:
                raise GitHubGatewayRejected("delivery_lease_lost") from exc
            except github_app.GitHubAppRepositoryUnauthorized as exc:
                if activated or exc.reason != "repository_not_authorized":
                    raise GitHubGatewayRejected(exc.reason) from exc
        raise GitHubGatewayRetryable("repository_access_changed")

    def _delivery_command(self, connection: psycopg.Connection[TupleRow], delivery: webhook_deliveries.WebhookDelivery,
                          category: webhook_deliveries.CommandCategory) -> _IssueCommentCommand:
        if delivery.event == "issue_comment":
            return _issue_comment_command(delivery, expected_category=category)
        payload = delivery.normalized_payload
        if (category is not webhook_deliveries.CommandCategory.REVIEW
            or delivery.command_category is not category or delivery.normalized_schema_version != 1
            or not isinstance(payload, Mapping) or payload.get("purpose") != "documentation"
            or payload.get("kind") not in {"pull_request", "check_run"}):
            raise GitHubGatewayRejected("invalid_normalized_payload")
        repository_id = _positive(delivery.provider_repository_id, "provider_repository_id")
        repository = _text(delivery.repository_full_name, "repository", 260)
        trigger: Literal["automatic", "check_rerun"] = "automatic" if delivery.event == "pull_request" else "check_rerun"
        if trigger == "automatic":
            pr_number = _positive(payload.get("pr_number"), "pr_number")
        else:
            if _positive(payload.get("app_id"), "app_id") != self._tokens.app_identity().provider_app_id:
                raise GitHubGatewayRejected("check_run_not_owned")
            check_id = _positive(payload.get("check_run_id"), "check_run_id")
            owners = documentation_reviews.check_run_pull_requests(
                connection, check_run_id=check_id, provider_repository_id=repository_id
            )
            if len(owners) != 1 or delivery.pr_number not in (None, owners[0]):
                raise GitHubGatewayRejected("check_run_not_owned")
            pr_number = _positive(owners[0], "pr_number")
        return _IssueCommentCommand(
            provider_installation_id=_positive(delivery.provider_installation_id, "provider_installation_id"),
            provider_repository_id=repository_id, repository=repository, pr_number=pr_number, comment_id=None,
            sender_id=_positive(payload.get("sender_id"), "sender_id"),
            sender_login=_text(payload.get("sender_login"), "sender_login", 120), author_association="NONE",
            purpose=ReviewPurpose.DOCUMENTATION, trigger=trigger,
        )

    def _activate_automatic_repository(
        self,
        command: _IssueCommentCommand,
        *,
        delivery_id: int,
        lease_owner: str,
        lease_generation: int,
        category: webhook_deliveries.CommandCategory,
    ) -> bool:
        """Enable the repository, or write nothing and return False when its
        access or installation changed during the GitHub verification."""
        try:
            with self._postgres.transaction() as connection:
                installation = github_app.get_installation_by_provider_id(
                    connection,
                    command.provider_installation_id,
                )
                if (
                    installation.status is not github_app.InstallationStatus.ACTIVE
                    or installation.repository_activation_policy
                    is not github_app.RepositoryActivationPolicy.AUTOMATIC
                ):
                    raise github_app.GitHubAppRepositoryUnauthorized(
                        "installation requires explicit repository activation"
                    )
                observation = github_app.observe_automatic_activation(
                    connection,
                    provider_installation_id=command.provider_installation_id,
                    provider_repository_id=command.provider_repository_id,
                )
            verified = self._tokens.verify_installation_repository(
                command.provider_installation_id,
                command.provider_repository_id,
                command.repository,
            )
            # Only a sender who may run this command can enable its repository.
            github = self._github_factory(verified.token.value)
            granted = self._authorize_command_sender(github, command, category)
            if not self._enable_verified_repository(
                command, verified, observation, delivery_id=delivery_id, lease_owner=lease_owner,
                lease_generation=lease_generation, grant_required=granted,
            ):
                # The grant was revoked after admitting the sender; GitHub write
                # or admin can still admit them. The rolled-back attempt wrote
                # nothing, so the observation still holds.
                self._authorize_sender(github, command)
                self._enable_verified_repository(
                    command, verified, observation, delivery_id=delivery_id, lease_owner=lease_owner,
                    lease_generation=lease_generation, grant_required=False,
                )
            return True
        except (
            webhook_deliveries.DeliveryLeaseLost,
            webhook_deliveries.DeliveryNotFound,
        ) as exc:
            raise GitHubGatewayRejected("delivery_lease_lost") from exc
        except github_app.RepositoryAccessChanged:
            # A removal, a concurrent activation or another installation change
            # committed first.
            return False
        except GitHubAppTokenRetryable as exc:
            raise GitHubGatewayRetryable("token_exchange_unavailable", retry_at=exc.retry_at) from exc
        except GitHubAppTokenPermanent as exc:
            raise GitHubGatewayRejected("provider_authorization_denied") from exc
        except GitHubReadError as exc:
            raise _github_read_failure(exc) from exc
        except github_app.GitHubAppRepositoryUnauthorized as exc:
            raise GitHubGatewayRejected(exc.reason) from exc
        except github_app.GitHubAppStateError as exc:
            raise GitHubGatewayRejected("repository_not_authorized") from exc

    def _enable_verified_repository(
        self,
        command: _IssueCommentCommand,
        verified: VerifiedInstallationRepository,
        observation: github_app.RepositoryAccessObservation,
        *,
        delivery_id: int,
        lease_owner: str,
        lease_generation: int,
        grant_required: bool,
    ) -> bool:
        """Enable a verified repository, or write nothing if a required grant is gone."""
        try:
            with self._postgres.transaction() as connection:
                # The HTTP reads before this may outlast the lease. Lock the live
                # delivery first, as admission does, so recovery cannot move it.
                webhook_deliveries.require_live_delivery(
                    connection,
                    delivery_id=delivery_id,
                    lease_owner=lease_owner,
                    lease_generation=lease_generation,
                )
                github_app.enable_automatic_repository(
                    connection,
                    provider_installation_id=command.provider_installation_id,
                    provider_repository_id=verified.provider_repository_id,
                    full_name=verified.full_name,
                    profile_key=self._profile,
                    actor="github-app:review-delivery",
                    reason=f"verified repository for delivery {delivery_id}",
                    observation=observation,
                )
                # Grant and revoke lock this repository row too, so the read is current.
                if grant_required and not review_requesters.is_allowed(
                    connection,
                    provider_repository_id=command.provider_repository_id,
                    github_user_id=command.sender_id,
                    for_update=True,
                ):
                    raise _RequesterGrantRevoked
        except _RequesterGrantRevoked:
            return False
        return True

    def _require_review_acknowledgement(
        self, run_id: int
    ) -> _ReviewAcknowledgementTarget:
        try:
            with self._postgres.transaction() as connection:
                scope = review_runs.get_run_scope(
                    connection, ReviewRunId(_positive(run_id, "run_id"))
                )
                comment_id = scope.run.trigger_comment_id
                if scope.run.purpose is ReviewPurpose.DOCUMENTATION:
                    github_app.authorize_documentation_review(connection, scope.provider_repository_id, profile_key=self._profile)
                    if comment_id is None:
                        promoted = documentation_admissions.promoted_comment(
                            connection, scope.run.id
                        )
                        if promoted is not None:
                            comment_id = _positive(promoted, "comment_id")
                if comment_id is None:
                    raise GitHubGatewayRejected(
                        "review_acknowledgement_unavailable"
                    )
                github_app.authorize_review_publication(
                    connection,
                    scope.provider_repository_id,
                    profile_key=self._profile,
                )
                return _ReviewAcknowledgementTarget(
                    provider_repository_id=scope.provider_repository_id,
                    repository=scope.repository,
                    comment_id=comment_id,
                )
        except review_runs.ReviewRunError as exc:
            raise GitHubGatewayRejected(
                "review_acknowledgement_unavailable"
            ) from exc
        except github_app.GitHubAppRepositoryUnauthorized as exc:
            raise GitHubGatewayRejected(exc.reason) from exc

    def _requester_allowed(self, command: _IssueCommentCommand) -> bool:
        with self._postgres.transaction() as connection:
            return review_requesters.is_allowed(connection,
                provider_repository_id=command.provider_repository_id,
                github_user_id=command.sender_id)

    def _authorize_command_sender(
        self, github: GitHubReadClient, command: _IssueCommentCommand,
        category: webhook_deliveries.CommandCategory,
    ) -> bool:
        """Admit the sender of a command and return whether a requester grant did.

        A sender needs GitHub write or admin, or a requester grant for a review
        request. Automatic documentation reviews have no sender to check.
        """
        if command.trigger == "automatic":
            return False
        if (category is webhook_deliveries.CommandCategory.REVIEW
                and self._requester_allowed(command)):
            return True
        self._authorize_sender(github, command)
        return False

    def _provider_snapshot(
        self, command: _IssueCommentCommand, category: webhook_deliveries.CommandCategory,
    ) -> PullSnapshot:
        def operation(github: GitHubReadClient) -> PullSnapshot:
            granted = self._authorize_command_sender(github, command, category)
            snapshot = read_pull_snapshot(github, command.repository, command.pr_number)
            # A grant revoked while GitHub was being read cannot authorize this request.
            if granted and not self._requester_allowed(command):
                self._authorize_sender(github, command)
            return snapshot

        return self._provider_source(command.provider_repository_id, operation)

    @staticmethod
    def _authorize_sender(
        github: GitHubReadClient, command: _IssueCommentCommand
    ) -> None:
        repository = urllib.parse.quote(command.repository, safe="/")
        login = urllib.parse.quote(command.sender_login, safe="")
        try:
            raw_payload = github.request_json(
                f"/repos/{repository}/collaborators/{login}/permission",
                max_bytes=65_536,
            )
        except GitHubReadError as exc:
            if exc.kind == "not_found":
                raise GitHubGatewayRejected("sender_not_authorized") from exc
            raise
        if not isinstance(raw_payload, Mapping):
            raise GitHubReadError(
                "invalid_json", "GitHub returned invalid collaborator permission"
            )
        payload = cast(Mapping[str, object], raw_payload)
        raw_user = payload.get("user")
        if not isinstance(raw_user, Mapping):
            raise GitHubReadError("invalid_json", "GitHub returned invalid user")
        user = cast(Mapping[str, object], raw_user)
        permission = payload.get("permission")
        user_id = user.get("id")
        user_login = user.get("login")
        if (
            not isinstance(permission, str)
            or permission.lower() not in {"write", "admin"}
            or type(user_id) is not int
            or user_id != command.sender_id
            or not isinstance(user_login, str)
            or user_login.casefold() != command.sender_login.casefold()
        ):
            raise GitHubGatewayRejected("sender_not_authorized")

    @staticmethod
    def _validate_snapshot(
        command: _IssueCommentCommand, snapshot: PullSnapshot
    ) -> None:
        ReviewGitHubGateway._validate_pull_snapshot(
            snapshot,
            provider_repository_id=command.provider_repository_id,
            repository=command.repository,
            pr_number=command.pr_number,
        )

    @staticmethod
    def _validate_pull_snapshot(
        snapshot: PullSnapshot,
        *,
        provider_repository_id: int,
        repository: str,
        pr_number: int,
        allow_closed: bool = False,
    ) -> None:
        if (
            snapshot.repository_id != provider_repository_id
            or snapshot.repository.casefold() != repository.casefold()
            or snapshot.number != pr_number
        ):
            raise GitHubGatewayRejected("pull_request_identity_mismatch")
        if snapshot.state != "open" and not allow_closed:
            raise GitHubGatewayRejected("pull_request_not_open")
        if (
            snapshot.head_repository_id != snapshot.repository_id
            or snapshot.head_repository is None
            or snapshot.head_repository.casefold() != snapshot.repository.casefold()
        ):
            raise GitHubGatewayRejected("fork_source_not_supported")


def _comparison_interrupted(exc: GitHubReadError | OSError | IncompleteRead) -> bool:
    return not isinstance(exc, GitHubReadError) or (
        exc.retryable and exc.retry_at is None
        and exc.kind in {"invalid_json", "timeout", "unreachable", "http_error"}
    )


def run_publication_operation(
    tokens: GitHubAppTokenService,
    provider_repository_id: int,
    operation: Callable[[str], ProviderResult],
    *,
    purpose: Literal["publication", "documentation_publication"],
    fallback: str,
) -> ProviderResult:
    """Retry an authorized publication once after invalidating a rejected token."""
    retried = False
    while True:
        try:
            token = tokens.token_for(provider_repository_id, purpose=purpose)
            return operation(token.value)
        except GitHubAppTokenRetryable as exc:
            raise GitHubGatewayRetryable(
                "token_exchange_unavailable", retry_at=exc.retry_at
            ) from exc
        except GitHubAppTokenPermanent as exc:
            raise GitHubGatewayRejected("provider_authorization_denied") from exc
        except github_app.GitHubAppRepositoryUnauthorized as exc:
            raise GitHubGatewayRejected(exc.reason) from exc
        except GitHubPublicationError as exc:
            if exc.status == 401 and not retried:
                tokens.invalidate(provider_repository_id, purpose=purpose)
                retried = True
                continue
            reason = (
                exc.code
                if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", exc.code)
                else fallback
            )
            if exc.retryable:
                raise GitHubGatewayRetryable(reason, retry_at=exc.retry_at) from exc
            raise GitHubGatewayRejected(reason) from exc


def _github_read_failure(exc: GitHubReadError) -> GitHubGatewayError:
    if exc.retryable:
        return GitHubGatewayRetryable("github_read_unavailable", retry_at=exc.retry_at)
    if exc.kind in {"unauthorized", "forbidden"}:
        return GitHubGatewayRejected("provider_authorization_denied")
    return GitHubGatewayRejected("github_read_invalid")


def _gateway_github_client(token: str) -> GitHubReadClient:
    """Bound one gateway operation well inside its durable delivery lease.

    The gateway makes one client per operation. Retries fit within its first 33 s
    (three 10-second attempts with 1 s and 2 s waits), so a brief GitHub failure
    is retried here instead of ending a review turn, while an operation of many
    reads never retries past that window toward the plugin's 90 s deadline.
    """
    return GitHubReadClient(
        token,
        request_timeout_seconds=10.0,
        max_attempts=3,
        retry_window_seconds=33.0,
    )


def _gateway_feedback_client(token: str) -> GitHubIssueCommentGateway:
    """Bound one acknowledgement well inside its durable delivery lease."""
    return GitHubIssueCommentGateway(
        token,
        request_timeout_seconds=10.0,
        max_attempts=1,
    )
