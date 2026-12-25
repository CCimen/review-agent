"""Admin-only HTTP transport for GitHub App access management."""

import os
from datetime import datetime, timezone
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field, field_validator
from pydantic.json_schema import SkipJsonSchema

from ...operations import inspection, readiness
from ...domain import input_checks
from ..auth import ConsoleAuth
from ...github import app_auth, app_inventory
from ...postgres import github_app, registry
from ...postgres.team_access import AccessRequest
from ...postgres.runtime import PostgreSQLRuntime, PostgreSQLRuntimeError
from ...settings import ReviewAgentSettings
from ..accounts import User


class AccessCapability(BaseModel):
    configured: bool
    detail: str
    default_profile: str


class Installation(BaseModel):
    installation_id: int
    account: str
    account_type: github_app.AccountType
    repository_selection: github_app.RepositorySelection
    repository_activation: github_app.RepositoryActivationPolicy
    activation_policy_actor: str | None
    activation_policy_reason: str | None
    activation_policy_changed_at: datetime | None
    status: github_app.InstallationStatus
    contents_permission: github_app.PermissionLevel
    issues_permission: github_app.PermissionLevel
    pull_requests_permission: github_app.PermissionLevel
    checks_permission: github_app.PermissionLevel
    updated_at: datetime


AccessRevision = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Profile = Annotated[str, Field(min_length=1, max_length=100)]


class RepositoryAccessItem(BaseModel):
    repository_id: int
    repository: str
    access: github_app.RepositoryAccess
    enabled: bool
    automatic_activation_blocked: bool
    trigger_mode: github_app.TriggerMode
    profile: str | None
    updated_by: str
    update_reason: str
    updated_at: datetime
    revision: AccessRevision


class InstallationPage(BaseModel):
    capability: AccessCapability
    items: list[Installation]
    next_after_id: int | None


class RepositoryAccessPage(BaseModel):
    capability: AccessCapability
    items: list[RepositoryAccessItem]
    next_after_id: int | None


class AuditReason(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class InstallationApproval(AuditReason):
    policy: github_app.RepositoryActivationPolicy


class RepositoryChange(AuditReason):
    expected_revision: AccessRevision | SkipJsonSchema[None] = Field(
        default_factory=lambda: None,
        description=(
            "Use this repository's revision from GET /api/access/repositories. "
            "A mismatch returns 409 without applying the change. "
            "Omitting the field skips the revision check. Null or malformed values return 422."
        ),
    )

    @field_validator("expected_revision")
    @classmethod
    def revision_if_supplied(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("expected_revision cannot be null")
        return value


class RepositoryEnablement(RepositoryChange):
    profile: Profile


class RepositoryChangeConflict(BaseModel):
    detail: str


class RepositoryOnboarding(AuditReason):
    profile: Profile
    repository: str = Field(min_length=3, max_length=260)


class AppConnection(BaseModel):
    capability: AccessCapability
    status: Literal["not_configured", "connected", "needs_update", "unavailable"]
    checked_at: datetime
    app: str | None = None
    owner: str | None = None
    app_url: str | None = None
    edit_url: str | None = None
    install_url: str | None = None
    issues: list[str] = Field(default_factory=list)


class LiveInstallationStatus(BaseModel):
    installation_id: int
    status: github_app.InstallationStatus
    repository_selection: github_app.RepositorySelection
    settings_url: str | None
    issues: list[str]
    checked_at: datetime


class Reconciliation(BaseModel):
    installation: Installation
    repositories_seen: int
    repositories_removed: int
    repositories_enabled: int


Limit = Annotated[int, Query(ge=1, le=100)]
AfterId = Annotated[int, Query(ge=0, le=9223372036854775807)]
InstallationId = Annotated[int, Path(ge=1, le=9223372036854775807)]
RepositoryId = Annotated[int, Path(ge=1, le=9223372036854775807)]


def _installation(value: github_app.GitHubAppInstallation) -> Installation:
    return Installation(
        installation_id=value.provider_installation_id,
        account=value.account_login,
        account_type=value.account_type,
        repository_selection=value.repository_selection,
        repository_activation=value.repository_activation_policy,
        activation_policy_actor=value.activation_policy_actor,
        activation_policy_reason=value.activation_policy_reason,
        activation_policy_changed_at=value.activation_policy_changed_at,
        status=value.status,
        contents_permission=value.contents_permission,
        issues_permission=value.issues_permission,
        pull_requests_permission=value.pull_requests_permission,
        checks_permission=value.checks_permission,
        updated_at=value.updated_at,
    )


def _repository(value: github_app.RepositoryAccessState) -> RepositoryAccessItem:
    return RepositoryAccessItem(
        repository_id=value.provider_repository_id,
        repository=value.full_name,
        access=value.access_state,
        enabled=value.enabled,
        automatic_activation_blocked=value.automatic_activation_blocked,
        trigger_mode=value.trigger_mode,
        profile=value.profile_key,
        updated_by=value.updated_by,
        update_reason=value.update_reason,
        updated_at=value.updated_at,
        revision=value.revision,
    )


def _normalized_reason(value: str) -> str:
    normalized = " ".join(value.strip().split())
    if not normalized:
        raise HTTPException(422, "reason is required")
    return normalized


def _normalized_profile(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise HTTPException(422, "profile is required")
    return normalized


def _permission_issues(permissions: dict[str, str]) -> list[str]:
    issues: list[str] = []
    for name, label, accepted in (
        ("contents", "Repository contents: read", {"read"}),
        ("issues", "Issues: write", {"write"}),
        ("pull_requests", "Pull requests: write", {"write"}),
    ):
        if permissions.get(name) not in accepted:
            issues.append(f"Requires {label} permission.")
    return issues


def create_router(runtime: PostgreSQLRuntime, auth: ConsoleAuth) -> APIRouter:
    """Create the access router using the deployment's configured App identity."""
    try:
        readiness.github_app_authenticator(os.environ)
        credentials_configured = True
    except (OSError, TypeError, ValueError):
        credentials_configured = False
    capability = AccessCapability(
        configured=credentials_configured,
        default_profile=ReviewAgentSettings.from_environment().profile,
        detail=(
            "GitHub App access operations are configured."
            if credentials_configured
            else "GitHub App credentials are not configured for access operations."
        ),
    )
    router = APIRouter(
        prefix="/api/access",
        dependencies=[Depends(auth.current_admin)],
        tags=["access"],
    )

    def require_authenticator() -> app_auth.GitHubAppAuthenticator:
        if not credentials_configured:
            raise HTTPException(503, capability.detail)
        try:
            return readiness.github_app_authenticator(os.environ)
        except (OSError, TypeError, ValueError) as exc:
            raise HTTPException(
                503, "GitHub App credentials are invalid for access operations."
            ) from exc

    def actor_identity(actor: User) -> str:
        return f"admin:{actor.id}"

    def operation_failed(
        error: Exception,
        *,
        action: Literal["sync", "approve", "enable", "disable", "onboard", "status"],
    ) -> HTTPException:
        if isinstance(error, github_app.RepositoryAccessChanged):
            if action in ("sync", "approve", "onboard"):
                return HTTPException(
                    409, "GitHub access changed. Refresh access and check the installation before trying again."
                )
            return HTTPException(
                409, "Repository access changed. Cancel and reopen the action to review the latest settings."
            )
        if isinstance(
            error,
            (
                app_auth.GitHubAppTokenRetryable,
                app_inventory.GitHubAppInventoryRetryable,
                PostgreSQLRuntimeError,
            ),
        ):
            return HTTPException(
                503, f"GitHub App {action} is temporarily unavailable."
            )
        if isinstance(
            error,
            (
                app_auth.GitHubAppConfigurationError,
                app_auth.GitHubAppTokenPermanent,
                app_inventory.GitHubAppInventoryPermanent,
            ),
        ):
            return HTTPException(
                502, f"GitHub App {action} failed provider validation."
            )
        return HTTPException(409, f"GitHub App {action} could not be completed.")

    def connection() -> AppConnection:
        checked_at = datetime.now(timezone.utc)
        if not credentials_configured:
            return AppConnection(
                capability=capability, status="not_configured", checked_at=checked_at
            )
        try:
            identity = require_authenticator().app_identity()
        except (
            app_auth.GitHubAppTokenRetryable,
            app_auth.GitHubAppTokenPermanent,
            HTTPException,
        ):
            return AppConnection(
                capability=capability,
                status="unavailable",
                checked_at=checked_at,
                issues=[
                    "Could not verify GitHub App authentication. Check the App ID, private key, and GitHub availability."
                ],
            )
        issues = _permission_issues(dict(identity.permissions))
        if "issue_comment" not in identity.events:
            issues.append(
                "Subscribe the App to issue comment events to receive review commands."
            )
        slug = quote(identity.slug, safe="")
        app_url = f"https://github.com/apps/{slug}"
        edit_url = (
            f"https://github.com/organizations/{quote(identity.owner_login, safe='')}/settings/apps/{slug}"
            if identity.owner_type == "Organization"
            else f"https://github.com/settings/apps/{slug}"
            if identity.owner_type == "User"
            else None
        )
        return AppConnection(
            capability=capability,
            status="needs_update" if issues else "connected",
            checked_at=checked_at,
            app=identity.slug,
            owner=identity.owner_login,
            app_url=app_url,
            edit_url=edit_url,
            install_url=f"{app_url}/installations/new",
            issues=issues,
        )

    def installation_status(installation_id: InstallationId) -> LiveInstallationStatus:
        try:
            metadata = app_inventory.read_installation_metadata(
                require_authenticator(),
                provider_installation_id=installation_id,
            )
        except (
            app_auth.GitHubAppTokenRetryable,
            app_auth.GitHubAppTokenPermanent,
            app_inventory.GitHubAppInventoryRetryable,
            app_inventory.GitHubAppInventoryPermanent,
        ) as exc:
            raise operation_failed(exc, action="status") from exc
        definition = metadata.definition
        return LiveInstallationStatus(
            installation_id=installation_id,
            status=metadata.status,
            repository_selection=definition.repository_selection,
            settings_url=metadata.settings_url,
            issues=_permission_issues(
                {
                    "contents": definition.contents_permission.value,
                    "issues": definition.issues_permission.value,
                    "pull_requests": definition.pull_requests_permission.value,
                }
            ),
            checked_at=datetime.now(timezone.utc),
        )

    def installations(
        actor: Annotated[User, Depends(auth.current_admin)],
        limit: Limit = 50,
        after_id: AfterId = 0,
    ) -> InstallationPage:
        items = inspection.list_github_app_installations(
            runtime,
            limit=limit + 1,
            after_provider_installation_id=after_id,
            access_request=AccessRequest(actor.id),
        )
        return InstallationPage(
            capability=capability,
            items=[_installation(item) for item in items[:limit]],
            next_after_id=(
                items[limit - 1].provider_installation_id if len(items) > limit else None
            ),
        )

    def repositories(
        actor: Annotated[User, Depends(auth.current_admin)],
        limit: Limit = 50,
        after_id: AfterId = 0,
    ) -> RepositoryAccessPage:
        items = inspection.list_github_app_repositories(
            runtime,
            limit=limit + 1,
            after_provider_repository_id=after_id,
            access_request=AccessRequest(actor.id),
        )
        return RepositoryAccessPage(
            capability=capability,
            items=[_repository(item) for item in items[:limit]],
            next_after_id=(
                items[limit - 1].provider_repository_id if len(items) > limit else None
            ),
        )

    def sync_installation(
        installation_id: InstallationId,
        request: AuditReason,
        actor: Annotated[User, Depends(auth.current_admin)],
    ) -> Reconciliation:
        try:
            result = inspection.sync_github_app_installation(
                runtime,
                require_authenticator(),
                provider_installation_id=installation_id,
                actor=actor_identity(actor),
                access_request=AccessRequest(actor.id),
                reason=_normalized_reason(request.reason),
            )
        except HTTPException:
            raise
        except Exception as exc:
            if not isinstance(
                exc,
                (
                    app_auth.GitHubAppTokenRetryable,
                    app_auth.GitHubAppTokenPermanent,
                    app_inventory.GitHubAppInventoryRetryable,
                    app_inventory.GitHubAppInventoryPermanent,
                    github_app.GitHubAppStateError,
                    input_checks.InputError,
                    registry.RegistryError,
                    PostgreSQLRuntimeError,
                ),
            ):
                raise
            raise operation_failed(exc, action="sync") from exc
        return Reconciliation(
            installation=_installation(result.installation),
            repositories_seen=result.repositories_seen,
            repositories_removed=result.repositories_removed,
            repositories_enabled=result.repositories_enabled,
        )

    def approve_installation(
        installation_id: InstallationId,
        request: InstallationApproval,
        actor: Annotated[User, Depends(auth.current_admin)],
    ) -> Installation:
        try:
            result = inspection.approve_github_app_installation(
                runtime,
                require_authenticator(),
                provider_installation_id=installation_id,
                policy=request.policy,
                actor=actor_identity(actor),
                access_request=AccessRequest(actor.id),
                reason=_normalized_reason(request.reason),
            )
        except HTTPException:
            raise
        except Exception as exc:
            if not isinstance(
                exc,
                (
                    app_auth.GitHubAppTokenRetryable,
                    app_auth.GitHubAppTokenPermanent,
                    app_inventory.GitHubAppInventoryRetryable,
                    app_inventory.GitHubAppInventoryPermanent,
                    github_app.GitHubAppStateError,
                    input_checks.InputError,
                    PostgreSQLRuntimeError,
                ),
            ):
                raise
            raise operation_failed(exc, action="approve") from exc
        return _installation(result)

    def enable_repository(
        repository_id: RepositoryId,
        request: RepositoryEnablement,
        actor: Annotated[User, Depends(auth.current_admin)],
    ) -> RepositoryAccessItem:
        try:
            result = inspection.enable_github_app_repository(
                runtime,
                provider_repository_id=repository_id,
                expected_revision=request.expected_revision,
                profile=_normalized_profile(request.profile),
                actor=actor_identity(actor),
                access_request=AccessRequest(actor.id),
                reason=_normalized_reason(request.reason),
            )
        except HTTPException:
            raise
        except Exception as exc:
            if not isinstance(
                exc,
                (
                    github_app.GitHubAppStateError,
                    input_checks.InputError,
                    registry.RegistryError,
                    PostgreSQLRuntimeError,
                ),
            ):
                raise
            raise operation_failed(exc, action="enable") from exc
        return _repository(result)

    def disable_repository(
        repository_id: RepositoryId,
        request: RepositoryChange,
        actor: Annotated[User, Depends(auth.current_admin)],
    ) -> RepositoryAccessItem:
        try:
            result = inspection.disable_github_app_repository(
                runtime,
                provider_repository_id=repository_id,
                expected_revision=request.expected_revision,
                actor=actor_identity(actor),
                access_request=AccessRequest(actor.id),
                reason=_normalized_reason(request.reason),
            )
        except HTTPException:
            raise
        except Exception as exc:
            if not isinstance(
                exc,
                (
                    github_app.GitHubAppStateError,
                    input_checks.InputError,
                    registry.RegistryError,
                    PostgreSQLRuntimeError,
                ),
            ):
                raise
            raise operation_failed(exc, action="disable") from exc
        return _repository(result)

    def onboard_repository(
        request: RepositoryOnboarding,
        actor: Annotated[User, Depends(auth.current_admin)],
    ) -> RepositoryAccessItem:
        try:
            result = inspection.onboard_github_app_repository(
                runtime,
                require_authenticator(),
                repository=request.repository,
                profile=_normalized_profile(request.profile),
                actor=actor_identity(actor),
                access_request=AccessRequest(actor.id),
                reason=_normalized_reason(request.reason),
            )
        except HTTPException:
            raise
        except (
            app_auth.GitHubAppTokenRetryable,
            app_auth.GitHubAppTokenPermanent,
            app_inventory.GitHubAppInventoryRetryable,
            app_inventory.GitHubAppInventoryPermanent,
            github_app.GitHubAppStateError,
            input_checks.InputError,
            registry.RegistryError,
            PostgreSQLRuntimeError,
        ) as exc:
            raise operation_failed(exc, action="onboard") from exc
        except ValueError as exc:
            raise HTTPException(
                422, "Use an accessible owner/repository and a valid profile."
            ) from exc
        return _repository(result.access)

    router.add_api_route("/connection", connection, methods=["GET"])
    router.add_api_route(
        "/installations/{installation_id}/status", installation_status, methods=["GET"]
    )
    router.add_api_route("/repositories/onboard", onboard_repository, methods=["POST"])
    router.add_api_route("/installations", installations, methods=["GET"])
    router.add_api_route("/repositories", repositories, methods=["GET"])
    router.add_api_route(
        "/installations/{installation_id}/sync",
        sync_installation,
        methods=["POST"],
    )
    router.add_api_route(
        "/installations/{installation_id}/approve",
        approve_installation,
        methods=["POST"],
    )
    repository_conflict = {
        "model": RepositoryChangeConflict,
        "description": (
            "The expected revision no longer matches or the repository change cannot be applied. "
            "Refresh the repository list and review the current settings before retrying."
        ),
    }
    router.add_api_route(
        "/repositories/{repository_id}/enable",
        enable_repository,
        methods=["POST"],
        responses={409: repository_conflict},
    )
    router.add_api_route(
        "/repositories/{repository_id}/disable",
        disable_repository,
        methods=["POST"],
        responses={409: repository_conflict},
    )
    return router
