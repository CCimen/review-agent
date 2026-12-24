"""Team repository requests and administrator ownership decisions."""

import os
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import application as console_application
from ...operations import readiness
from ..auth import ConsoleAuth
from .teams import ChangeReason, TeamId
from ...domain.feedback import resolve_github_repository
from ...domain.documentation_operating_policy import DocumentationMode
from ...postgres import documentation_operating_policy as docs_policy
from ...github import app_auth, app_inventory
from ...postgres import github_app, repository_requests, review_requesters
from ...postgres.runtime import PostgreSQLRuntime
from ...postgres.team_access import AccessRequest
from ...settings import ReviewAgentSettings


ObjectId = Annotated[int, Path(ge=1, le=9223372036854775807)]
Limit = Annotated[int, Query(ge=1, le=100)]


class RepositorySubmission(ChangeReason):
    repository: str = Field(min_length=3, max_length=260)

    @field_validator("repository")
    @classmethod
    def repository_name(cls, value: str) -> str:
        return resolve_github_repository(value)


class RepositoryApproval(ChangeReason):
    profile: str | None = Field(
        default=None, max_length=80, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
    )


class RepositoryAssignment(ChangeReason):
    team_id: int = Field(ge=1, le=9223372036854775807)
    expected_team_id: int | None = Field(ge=1, le=9223372036854775807)
    expected_documentation_revision: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )


class RepositoryDocumentationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: DocumentationMode | None
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReviewRequesterGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login: str = Field(min_length=1, max_length=39, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")


def create_router(runtime: PostgreSQLRuntime, auth: ConsoleAuth) -> APIRouter:
    router = APIRouter(tags=["repository requests"])

    def requesters(
        repository_id: ObjectId,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        limit: Limit = 50,
        after_user_id: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
    ) -> review_requesters.RepositoryReviewRequesters:
        return console_application.repository_review_requesters(runtime, access=access,
            repository_id=repository_id, limit=limit, after_user_id=after_user_id)

    def grant_requester(
        repository_id: ObjectId, body: ReviewRequesterGrant,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> review_requesters.ReviewRequester:
        try:
            authenticator = readiness.github_app_authenticator(os.environ)
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(503, "GitHub App credentials are not configured") from exc
        try:
            return console_application.grant_review_requester(runtime, authenticator,
                access=access, repository_id=repository_id, login=body.login)
        except app_auth.GitHubAppTokenRetryable as exc:
            raise HTTPException(503, "GitHub is temporarily unavailable. Try again shortly") from exc
        except (app_auth.GitHubAppTokenPermanent, app_inventory.GitHubAppInventoryPermanent) as exc:
            raise HTTPException(502, "GitHub could not verify this personal account. Check the username and App access") from exc
        except github_app.GitHubAppStateError as exc:
            raise HTTPException(409, "Enable this repository and verify its GitHub App access first") from exc

    def revoke_requester(
        repository_id: ObjectId, github_user_id: ObjectId,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> None:
        console_application.revoke_review_requester(runtime, access=access,
            repository_id=repository_id, github_user_id=github_user_id)

    router.add_api_route("/api/repositories/{repository_id}/review-requesters",
        requesters, methods=["GET"])
    router.add_api_route("/api/repositories/{repository_id}/review-requesters",
        grant_requester, methods=["POST"], status_code=201)
    router.add_api_route("/api/repositories/{repository_id}/review-requesters/{github_user_id}/revoke",
        revoke_requester, methods=["POST"], status_code=204)

    def requests(
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        status: repository_requests.RequestStatus | None = None,
        limit: Limit = 50,
        before_id: Annotated[int | None, Query(ge=1, le=9223372036854775807)] = None,
    ) -> repository_requests.RepositoryRequestPage:
        return console_application.repository_request_list(
            runtime, access=access, status=status, limit=limit, before_id=before_id
        )

    def submit(
        team_id: TeamId,
        body: RepositorySubmission,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> repository_requests.RepositoryRequest:
        return console_application.submit_repository_request(
            runtime,
            access=access,
            team_id=team_id,
            repository=body.repository,
            reason=body.reason,
        )

    def approve(
        request_id: ObjectId,
        body: RepositoryApproval,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> repository_requests.RepositoryRequest:
        # Both credential and inventory checks precede the approval write.
        not_started = {"Review-Agent-Write-Status": "not-started"}
        try:
            authenticator = readiness.github_app_authenticator(os.environ)
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(
                503,
                "GitHub App credentials are not configured for approval",
                headers=not_started,
            ) from exc
        try:
            return console_application.approve_repository_request(
                runtime,
                authenticator,
                access=access,
                request_id=request_id,
                profile=body.profile or ReviewAgentSettings.from_environment().profile,
                reason=body.reason,
            )
        except (
            app_auth.GitHubAppTokenRetryable,
            app_inventory.GitHubAppInventoryRetryable,
        ) as exc:
            raise HTTPException(
                503, "GitHub verification is temporarily unavailable. Retry shortly",
                headers=not_started,
            ) from exc
        except (
            app_auth.GitHubAppTokenPermanent,
            app_inventory.GitHubAppInventoryPermanent,
        ) as exc:
            raise HTTPException(
                502,
                "GitHub could not verify this repository. Check its current name and App grant",
                headers=not_started,
            ) from exc
        except github_app.GitHubAppStateError as exc:
            raise HTTPException(409, str(exc)) from exc

    def reject(
        request_id: ObjectId,
        body: ChangeReason,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> repository_requests.RepositoryRequest:
        return console_application.finish_repository_request(
            runtime,
            access=access,
            request_id=request_id,
            status=repository_requests.RequestStatus.REJECTED,
            reason=body.reason,
        )

    def withdraw(
        request_id: ObjectId,
        body: ChangeReason,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> repository_requests.RepositoryRequest:
        return console_application.finish_repository_request(
            runtime,
            access=access,
            request_id=request_id,
            status=repository_requests.RequestStatus.WITHDRAWN,
            reason=body.reason,
        )

    def repositories(
        team_id: TeamId,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        limit: Limit = 50,
        after_id: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0,
    ) -> repository_requests.TeamRepositoryPage:
        return console_application.team_repositories(
            runtime, access=access, team_id=team_id, limit=limit, after_id=after_id
        )

    def assign(
        repository_id: ObjectId,
        body: RepositoryAssignment,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> None:
        console_application.assign_team_repository(
            runtime,
            access=access,
            repository_id=repository_id,
            team_id=body.team_id,
            expected_team_id=body.expected_team_id,
            expected_documentation_revision=body.expected_documentation_revision,
            reason=body.reason,
        )

    def remove(
        team_id: TeamId,
        repository_id: ObjectId,
        body: ChangeReason,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> None:
        console_application.remove_team_repository(
            runtime,
            access=access,
            repository_id=repository_id,
            team_id=team_id,
            reason=body.reason,
        )

    def documentation(
        repository_id: ObjectId,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> docs_policy.RepositoryDocumentationPolicy:
        return console_application.repository_documentation_policy(
            runtime, access=access, repository_id=repository_id
        )

    def save_documentation(
        repository_id: ObjectId,
        body: RepositoryDocumentationUpdate,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> docs_policy.RepositoryDocumentationPolicy:
        return console_application.save_repository_documentation_policy(
            runtime,
            access=access,
            repository_id=repository_id,
            mode=body.mode,
            expected_revision=body.expected_revision,
        )

    def refresh_documentation(
        repository_id: ObjectId,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
    ) -> docs_policy.RepositoryDocumentationPolicy:
        try:
            authenticator = readiness.github_app_authenticator(os.environ)
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(503, "GitHub App credentials are not configured for refresh") from exc
        try:
            return console_application.refresh_repository_documentation_configuration(
                runtime, authenticator, access=access, repository_id=repository_id,
            )
        except app_auth.GitHubAppTokenRetryable as exc:
            raise HTTPException(503, "GitHub is temporarily unavailable. Retry shortly") from exc
        except (app_auth.GitHubAppTokenPermanent, github_app.GitHubAppStateError) as exc:
            raise HTTPException(409, "Repository GitHub App access is unavailable. Check its grant and activation") from exc

    def ownership_documentation_preview(
        repository_id: ObjectId,
        access: Annotated[AccessRequest, Depends(auth.current_scope)],
        destination_team_id: Annotated[
            int | None, Query(ge=1, le=9223372036854775807)
        ] = None,
    ) -> docs_policy.OwnershipDocumentationPreview:
        return console_application.repository_ownership_documentation_preview(
            runtime,
            access=access,
            repository_id=repository_id,
            destination_team_id=destination_team_id,
        )

    router.add_api_route(
        "/api/repositories/{repository_id}/documentation",
        documentation,
        methods=["GET"],
    )
    router.add_api_route(
        "/api/repositories/{repository_id}/documentation",
        save_documentation,
        methods=["PUT"],
    )
    router.add_api_route(
        "/api/repositories/{repository_id}/documentation/refresh",
        refresh_documentation,
        methods=["POST"],
    )
    router.add_api_route(
        "/api/repository-ownership/{repository_id}/preview",
        ownership_documentation_preview,
        methods=["GET"],
    )

    router.add_api_route("/api/repository-requests", requests, methods=["GET"])
    router.add_api_route(
        "/api/teams/{team_id}/repository-requests",
        submit,
        methods=["POST"],
        status_code=201,
    )
    router.add_api_route(
        "/api/repository-requests/{request_id}/approve",
        approve,
        methods=["POST"],
        dependencies=[Depends(auth.current_admin)],
    )
    router.add_api_route(
        "/api/repository-requests/{request_id}/reject", reject, methods=["POST"]
    )
    router.add_api_route(
        "/api/repository-requests/{request_id}/withdraw", withdraw, methods=["POST"]
    )
    router.add_api_route(
        "/api/teams/{team_id}/repositories", repositories, methods=["GET"]
    )
    router.add_api_route(
        "/api/repository-ownership/{repository_id}",
        assign,
        methods=["PUT"],
        status_code=204,
    )
    router.add_api_route(
        "/api/teams/{team_id}/repositories/{repository_id}/remove",
        remove,
        methods=["POST"],
        status_code=204,
    )
    return router
