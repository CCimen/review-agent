"""PostgreSQL ownership for GitHub App installation and repository access state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from collections.abc import Mapping, Sequence
from typing import NewType

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import TupleRow, class_row

from ..domain.review import RepositoryId
from . import registry


GitHubAppInstallationId = NewType("GitHubAppInstallationId", int)


class GitHubAppStateError(ValueError):
    """A GitHub App installation or repository transition is invalid."""


class GitHubAppInstallationNotFound(GitHubAppStateError):
    """The requested GitHub App installation does not exist."""


class GitHubAppRepositoryNotFound(GitHubAppStateError):
    """The requested GitHub App repository access record does not exist."""


class RepositoryAccessChanged(GitHubAppStateError):
    """Repository access changed after it was observed for a verification."""


class GitHubAppRepositoryUnauthorized(GitHubAppStateError):
    """The repository is not currently authorized for this App operation."""

    # The rejection code callers report; a subclass names a narrower cause.
    reason: str = "repository_not_authorized"


class GitHubAppDocumentationUnauthorized(GitHubAppRepositoryUnauthorized):
    """Repository access exists but the documentation capability is unavailable."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class AccountType(StrEnum):
    USER = "user"
    ORGANIZATION = "organization"


class RepositorySelection(StrEnum):
    SELECTED = "selected"
    ALL = "all"


class RepositoryActivationPolicy(StrEnum):
    EXPLICIT = "explicit"
    AUTOMATIC = "automatic"


class PermissionLevel(StrEnum):
    NONE = "none"
    READ = "read"
    WRITE = "write"


class InstallationStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    DELETED = "deleted"


class RepositoryAccess(StrEnum):
    AVAILABLE = "available"
    REMOVED = "removed"
    INSTALLATION_SUSPENDED = "installation_suspended"
    INSTALLATION_DELETED = "installation_deleted"


class TriggerMode(StrEnum):
    MANUAL = "manual"
    AUTOMATIC = "automatic"


class AccessEvent(StrEnum):
    GRANTED = "granted"
    ENABLED = "enabled"
    DISABLED = "disabled"
    REMOVED = "removed"
    INSTALLATION_SUSPENDED = "installation_suspended"
    INSTALLATION_RESTORED = "installation_restored"
    INSTALLATION_DELETED = "installation_deleted"


@dataclass(frozen=True, slots=True)
class InstallationDefinition:
    provider_installation_id: int
    account_id: int
    account_login: str
    account_type: AccountType
    repository_selection: RepositorySelection
    contents_permission: PermissionLevel
    issues_permission: PermissionLevel
    pull_requests_permission: PermissionLevel
    checks_permission: PermissionLevel = PermissionLevel.NONE


@dataclass(frozen=True, slots=True)
class InstallationRepositoryDefinition:
    provider_repository_id: int
    full_name: str


@dataclass(frozen=True, slots=True)
class InstallationReconciliationResult:
    installation: GitHubAppInstallation
    repositories_seen: int
    repositories_removed: int
    repositories_enabled: int


@dataclass(frozen=True, slots=True)
class GitHubAppInstallation:
    id: GitHubAppInstallationId
    provider_installation_id: int
    account_id: int
    account_login: str
    account_type: AccountType
    repository_selection: RepositorySelection
    repository_activation_policy: RepositoryActivationPolicy
    activation_policy_actor: str | None
    activation_policy_reason: str | None
    activation_policy_changed_at: datetime | None
    status: InstallationStatus
    contents_permission: PermissionLevel
    issues_permission: PermissionLevel
    pull_requests_permission: PermissionLevel
    created_at: datetime
    updated_at: datetime
    suspended_at: datetime | None
    deleted_at: datetime | None
    checks_permission: PermissionLevel = PermissionLevel.NONE


@dataclass(frozen=True, slots=True)
class RepositoryAccessState:
    repository_id: RepositoryId
    installation_id: GitHubAppInstallationId
    provider_repository_id: int
    full_name: str
    access_state: RepositoryAccess
    enabled: bool
    automatic_activation_blocked: bool
    trigger_mode: TriggerMode
    profile_key: str | None
    enabled_at: datetime | None
    disabled_at: datetime | None
    updated_by: str
    update_reason: str
    updated_at: datetime
    revision: str


@dataclass(frozen=True, slots=True)
class GitHubAppAuthorization:
    """Current provider IDs authorized for one repository-scoped App operation."""

    repository_id: RepositoryId
    provider_repository_id: int
    provider_installation_id: int


@dataclass(frozen=True, slots=True)
class GitHubAppAccessHealth:
    active_installations: int
    automatic_installations: int
    invalid_active_installations: int
    repositories: int
    enabled_repositories: int


@dataclass(frozen=True, slots=True)
class ReviewAdmissionAuthorization:
    """Locked repository state authorized for final review admission."""

    repository_id: RepositoryId
    provider_repository_id: int
    provider_installation_id: int
    full_name: str
    profile_key: str


@dataclass(frozen=True, slots=True)
class _InstallationRow:
    id: GitHubAppInstallationId
    provider_installation_id: int
    account_id: int
    account_login: str
    account_type: str
    repository_selection: str
    repository_activation_policy: str
    activation_policy_actor: str | None
    activation_policy_reason: str | None
    activation_policy_changed_at: datetime | None
    status: str
    contents_permission: str
    issues_permission: str
    pull_requests_permission: str
    created_at: datetime
    updated_at: datetime
    suspended_at: datetime | None
    deleted_at: datetime | None
    checks_permission: str


@dataclass(frozen=True, slots=True)
class _RepositoryAccessRow:
    repository_id: RepositoryId
    installation_id: GitHubAppInstallationId
    provider_repository_id: int
    full_name: str
    access_state: str
    enabled: bool
    automatic_activation_blocked: bool
    trigger_mode: str
    profile_key: str | None
    enabled_at: datetime | None
    disabled_at: datetime | None
    updated_by: str
    update_reason: str
    updated_at: datetime
    revision: str


_INSTALLATION_COLUMNS = """
    id, provider_installation_id, account_id, account_login, account_type,
    repository_selection, repository_activation_policy,
    activation_policy_actor, activation_policy_reason,
    activation_policy_changed_at, status, contents_permission,
    issues_permission, pull_requests_permission, created_at, updated_at,
    suspended_at, deleted_at, checks_permission
"""

# A confirmation belongs to one grant. Transaction timestamps can tie, while
# xmin alone can wrap. Read both from the same tuple as the displayed state.
_ACCESS_COLUMNS = """
    access.repository_id, access.installation_id,
    repository.provider_repository_id, repository.full_name,
    access.access_state, access.enabled, access.automatic_activation_blocked,
    access.trigger_mode, access.profile_key, access.enabled_at,
    access.disabled_at, access.updated_by, access.update_reason,
    access.updated_at,
    encode(sha256(convert_to(concat_ws(':', access.repository_id,
        repository.provider_repository_id, access.xmin,
        extract(epoch FROM access.updated_at)), 'UTF8')), 'hex') AS revision
"""


def _require_transaction(connection: psycopg.Connection[TupleRow]) -> None:
    if connection.info.transaction_status != TransactionStatus.INTRANS:
        raise GitHubAppStateError(
            "GitHub App state operations require an active transaction"
        )


def _positive(value: int, field: str) -> int:
    if isinstance(value, bool) or value < 1:
        raise GitHubAppStateError(f"{field} must be positive")
    return value


def _text(value: str, field: str, maximum: int) -> str:
    normalized = " ".join(value.strip().split())
    if not normalized:
        raise GitHubAppStateError(f"{field} is required")
    if len(normalized) > maximum:
        raise GitHubAppStateError(f"{field} exceeds {maximum} characters")
    return normalized


def _profile(value: str) -> str:
    normalized = _text(value, "profile_key", 80)
    if not all(
        part and part.isascii() and part.isalnum() and part == part.lower()
        for part in normalized.split("-")
    ):
        raise GitHubAppStateError(
            "profile_key must use lower-case ASCII words and hyphens"
        )
    return normalized


def _installation(row: _InstallationRow) -> GitHubAppInstallation:
    return GitHubAppInstallation(
        id=row.id,
        provider_installation_id=row.provider_installation_id,
        account_id=row.account_id,
        account_login=row.account_login,
        account_type=AccountType(row.account_type),
        repository_selection=RepositorySelection(row.repository_selection),
        repository_activation_policy=RepositoryActivationPolicy(
            row.repository_activation_policy
        ),
        activation_policy_actor=row.activation_policy_actor,
        activation_policy_reason=row.activation_policy_reason,
        activation_policy_changed_at=row.activation_policy_changed_at,
        status=InstallationStatus(row.status),
        contents_permission=PermissionLevel(row.contents_permission),
        issues_permission=PermissionLevel(row.issues_permission),
        pull_requests_permission=PermissionLevel(row.pull_requests_permission),
        created_at=row.created_at,
        updated_at=row.updated_at,
        suspended_at=row.suspended_at,
        deleted_at=row.deleted_at,
        checks_permission=PermissionLevel(row.checks_permission),
    )


def _access(row: _RepositoryAccessRow) -> RepositoryAccessState:
    return RepositoryAccessState(
        repository_id=row.repository_id,
        installation_id=row.installation_id,
        provider_repository_id=row.provider_repository_id,
        full_name=row.full_name,
        access_state=RepositoryAccess(row.access_state),
        enabled=row.enabled,
        automatic_activation_blocked=row.automatic_activation_blocked,
        trigger_mode=TriggerMode(row.trigger_mode),
        profile_key=row.profile_key,
        enabled_at=row.enabled_at,
        disabled_at=row.disabled_at,
        updated_by=row.updated_by,
        update_reason=row.update_reason,
        updated_at=row.updated_at,
        revision=row.revision,
    )


@dataclass(frozen=True, slots=True)
class InstallationObservation:
    version: str | None
    grants: tuple[tuple[int, str], ...] = ()
    delivery_cursor: int = 0


def _delivery_cursor(connection: psycopg.Connection[TupleRow]) -> int:
    row = connection.execute(
        "SELECT coalesce(max(id), 0) FROM review_agent.github_webhook_deliveries"
    ).fetchone()
    assert row is not None
    return int(row[0])


def _grant_versions(
    connection: psycopg.Connection[TupleRow], installation_id: GitHubAppInstallationId
) -> tuple[tuple[int, str], ...]:
    # Only a full inventory can retire other grants. Keep single-repo reads local.
    rows = connection.execute(
        """SELECT repository_id, xmin::text
        FROM review_agent.github_app_repository_access
        WHERE installation_id = %s AND access_state IN ('available', 'installation_suspended')
        ORDER BY repository_id""",
        (installation_id,),
    ).fetchall()
    return tuple(rows)


def observe_installation(
    connection: psycopg.Connection[TupleRow],
    provider_installation_id: int,
    *,
    inventory: bool = False,
) -> InstallationObservation:
    """Observe the installation before a bounded GitHub read, including absence."""
    row = connection.execute(
        """SELECT id, xmin::text FROM review_agent.github_app_installations
        WHERE provider_installation_id = %s""",
        (provider_installation_id,),
    ).fetchone()
    if row is None:
        return InstallationObservation(None, delivery_cursor=_delivery_cursor(connection))
    return InstallationObservation(
        row[1], _grant_versions(connection, row[0]) if inventory else ()
    )


def sync_installation(
    connection: psycopg.Connection[TupleRow],
    definition: InstallationDefinition,
    *,
    observation: InstallationObservation | None = None,
) -> GitHubAppInstallation:
    """Create or refresh one active installation by GitHub installation ID."""
    _require_transaction(connection)
    provider_installation_id = _positive(
        definition.provider_installation_id, "provider_installation_id"
    )
    account_id = _positive(definition.account_id, "account_id")
    account_login = _text(definition.account_login, "account_login", 100)
    with connection.cursor(row_factory=class_row(_InstallationRow)) as cursor:
        row = cursor.execute(
            f"""
            INSERT INTO review_agent.github_app_installations (
                provider_installation_id, account_id, account_login, account_type,
                repository_selection, status, contents_permission,
                issues_permission, pull_requests_permission, checks_permission, created_at, updated_at
            ) VALUES (
                %s, %s, %s, %s, %s, 'active', %s, %s, %s, %s,
                CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
            )
            ON CONFLICT ON CONSTRAINT github_app_installations_provider_id_uk
            DO UPDATE SET
                account_id = EXCLUDED.account_id,
                account_login = EXCLUDED.account_login,
                account_type = EXCLUDED.account_type,
                repository_selection = EXCLUDED.repository_selection,
                contents_permission = EXCLUDED.contents_permission,
                issues_permission = EXCLUDED.issues_permission,
                pull_requests_permission = EXCLUDED.pull_requests_permission,
                checks_permission = EXCLUDED.checks_permission,
                updated_at = CURRENT_TIMESTAMP
            WHERE review_agent.github_app_installations.status <> 'deleted'
              AND (%s OR review_agent.github_app_installations.xmin::text = %s)
            RETURNING {_INSTALLATION_COLUMNS}
            """,
            (
                provider_installation_id,
                account_id,
                account_login,
                definition.account_type.value,
                definition.repository_selection.value,
                definition.contents_permission.value,
                definition.issues_permission.value,
                definition.pull_requests_permission.value,
                definition.checks_permission.value,
                observation is None,
                observation.version if observation else None,
            ),
        ).fetchone()
    if row is None:
        if observation is not None:
            raise RepositoryAccessChanged(
                "Installation changed during verification. Check GitHub access and try again"
            )
        raise GitHubAppStateError("a deleted installation cannot be synchronized")
    if observation is not None and observation.version is None:
        # Before installation.created there was no row to version. Check
        # pending changes and newer deliveries even if their retries ran out.
        pending = connection.execute(
            """SELECT 1 FROM review_agent.github_webhook_deliveries
            WHERE provider_installation_id = %s
              AND command_category IN ('installation', 'repository_access')
              AND (status = 'received' OR status = 'processing' OR id > %s)
            LIMIT 1""",
            (provider_installation_id, observation.delivery_cursor),
        ).fetchone()
        if pending is not None:
            raise RepositoryAccessChanged("GitHub installation updates are pending")
    return _installation(row)


def get_installation(
    connection: psycopg.Connection[TupleRow], installation_id: GitHubAppInstallationId
) -> GitHubAppInstallation:
    _require_transaction(connection)
    with connection.cursor(row_factory=class_row(_InstallationRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_INSTALLATION_COLUMNS}
            FROM review_agent.github_app_installations
            WHERE id = %s
            """,
            (_positive(installation_id, "installation_id"),),
        ).fetchone()
    if row is None:
        raise GitHubAppInstallationNotFound("GitHub App installation was not found")
    return _installation(row)


def get_installation_by_provider_id(
    connection: psycopg.Connection[TupleRow],
    provider_installation_id: int,
    *,
    for_update: bool = False,
) -> GitHubAppInstallation:
    """Resolve one installation by its stable GitHub identity."""
    _require_transaction(connection)
    lock = "FOR UPDATE" if for_update else ""
    with connection.cursor(row_factory=class_row(_InstallationRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_INSTALLATION_COLUMNS}
            FROM review_agent.github_app_installations
            WHERE provider_installation_id = %s
            {lock}
            """,
            (_positive(provider_installation_id, "provider_installation_id"),),
        ).fetchone()
    if row is None:
        raise GitHubAppInstallationNotFound("GitHub App installation was not found")
    return _installation(row)


def list_installations(
    connection: psycopg.Connection[TupleRow],
    *,
    limit: int,
    after_provider_installation_id: int = 0,
) -> tuple[GitHubAppInstallation, ...]:
    """Return one keyset-paginated installation inventory page."""
    _require_transaction(connection)
    if type(limit) is not int or limit < 1:
        raise GitHubAppStateError("limit must be positive")
    if (
        type(after_provider_installation_id) is not int
        or after_provider_installation_id < 0
    ):
        raise GitHubAppStateError("after_provider_installation_id must be nonnegative")
    with connection.cursor(row_factory=class_row(_InstallationRow)) as cursor:
        rows = cursor.execute(
            f"""
            SELECT {_INSTALLATION_COLUMNS}
            FROM review_agent.github_app_installations
            WHERE provider_installation_id > %s
            ORDER BY provider_installation_id
            LIMIT %s
            """,
            (after_provider_installation_id, limit),
        ).fetchall()
    return tuple(_installation(row) for row in rows)


def _lock_installation(
    connection: psycopg.Connection[TupleRow],
    installation_id: GitHubAppInstallationId,
    *,
    exclusive: bool,
) -> GitHubAppInstallation:
    _require_transaction(connection)
    lock = "UPDATE" if exclusive else "SHARE"
    with connection.cursor(row_factory=class_row(_InstallationRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_INSTALLATION_COLUMNS}
            FROM review_agent.github_app_installations
            WHERE id = %s
            FOR {lock}
            """,
            (_positive(installation_id, "installation_id"),),
        ).fetchone()
    if row is None:
        raise GitHubAppInstallationNotFound("GitHub App installation was not found")
    return _installation(row)


def get_repository_access(
    connection: psycopg.Connection[TupleRow], repository_id: RepositoryId
) -> RepositoryAccessState:
    _require_transaction(connection)
    with connection.cursor(row_factory=class_row(_RepositoryAccessRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_ACCESS_COLUMNS}
            FROM review_agent.github_app_repository_access AS access
            JOIN review_agent.repositories AS repository
              ON repository.id = access.repository_id
            WHERE access.repository_id = %s
            """,
            (_positive(repository_id, "repository_id"),),
        ).fetchone()
    if row is None:
        raise GitHubAppRepositoryNotFound("GitHub App repository access was not found")
    return _access(row)


def get_repository_access_by_provider_id(
    connection: psycopg.Connection[TupleRow], provider_repository_id: int
) -> RepositoryAccessState:
    """Resolve App access by GitHub's stable repository identity."""
    _require_transaction(connection)
    with connection.cursor(row_factory=class_row(_RepositoryAccessRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_ACCESS_COLUMNS}
            FROM review_agent.github_app_repository_access AS access
            JOIN review_agent.repositories AS repository
              ON repository.id = access.repository_id
            WHERE repository.provider = 'github'
              AND repository.provider_repository_id = %s
            """,
            (_positive(provider_repository_id, "provider_repository_id"),),
        ).fetchone()
    if row is None:
        raise GitHubAppRepositoryNotFound("GitHub App repository access was not found")
    return _access(row)


def get_repository_access_by_full_name(
    connection: psycopg.Connection[TupleRow], full_name: str
) -> RepositoryAccessState:
    """Resolve App access by the repository's current case-insensitive label."""
    _require_transaction(connection)
    resolved_name = _text(full_name, "full_name", 260)
    with connection.cursor(row_factory=class_row(_RepositoryAccessRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_ACCESS_COLUMNS}
            FROM review_agent.github_app_repository_access AS access
            JOIN review_agent.repositories AS repository
              ON repository.id = access.repository_id
            WHERE repository.provider = 'github'
              AND lower(repository.full_name) = lower(%s)
            """,
            (resolved_name,),
        ).fetchone()
    if row is None:
        raise GitHubAppRepositoryNotFound("GitHub App repository access was not found")
    return _access(row)


def list_repository_access(
    connection: psycopg.Connection[TupleRow],
    *,
    limit: int,
    after_provider_repository_id: int = 0,
) -> tuple[RepositoryAccessState, ...]:
    """Return one keyset-paginated repository access inventory page."""
    _require_transaction(connection)
    if type(limit) is not int or limit < 1:
        raise GitHubAppStateError("limit must be positive")
    if (
        type(after_provider_repository_id) is not int
        or after_provider_repository_id < 0
    ):
        raise GitHubAppStateError("after_provider_repository_id must be nonnegative")
    with connection.cursor(row_factory=class_row(_RepositoryAccessRow)) as cursor:
        rows = cursor.execute(
            f"""
            SELECT {_ACCESS_COLUMNS}
            FROM review_agent.github_app_repository_access AS access
            JOIN review_agent.repositories AS repository
              ON repository.id = access.repository_id
            WHERE repository.provider = 'github'
              AND repository.provider_repository_id > %s
            ORDER BY repository.provider_repository_id
            LIMIT %s
            """,
            (after_provider_repository_id, limit),
        ).fetchall()
    return tuple(_access(row) for row in rows)


def access_health(
    connection: psycopg.Connection[TupleRow],
    *,
    profile_key: str,
) -> GitHubAppAccessHealth:
    """Return set-oriented installation and enabled-repository health counts."""
    _require_transaction(connection)
    profile = _text(profile_key, "profile_key", 80)
    installation_row = connection.execute(
        """
        SELECT
            count(*) FILTER (WHERE status = 'active'),
            count(*) FILTER (
                WHERE status = 'active'
                  AND repository_activation_policy = 'automatic'
            ),
            count(*) FILTER (
                WHERE status = 'active'
                  AND (
                    contents_permission <> 'read'
                    OR issues_permission <> 'write'
                    OR pull_requests_permission <> 'write'
                  )
            )
        FROM review_agent.github_app_installations
        """
    ).fetchone()
    repository_row = connection.execute(
        """
        SELECT
            count(*),
            count(*) FILTER (
                WHERE access.enabled
                  AND access.access_state = 'available'
                  AND access.profile_key = %s
            )
        FROM review_agent.github_app_repository_access AS access
        """,
        (profile,),
    ).fetchone()
    if installation_row is None or repository_row is None:
        raise GitHubAppStateError("GitHub App access health could not be read")
    values = (*installation_row, *repository_row)
    if len(values) != 5 or any(type(value) is not int for value in values):
        raise GitHubAppStateError("GitHub App access health could not be read")
    return GitHubAppAccessHealth(
        active_installations=int(values[0]),
        automatic_installations=int(values[1]),
        invalid_active_installations=int(values[2]),
        repositories=int(values[3]),
        enabled_repositories=int(values[4]),
    )


def authorize_review_read(
    connection: psycopg.Connection[TupleRow],
    provider_repository_id: int,
    *,
    profile_key: str | None = None,
) -> GitHubAppAuthorization:
    """Authorize one stable GitHub repository ID against current installation state."""
    _require_transaction(connection)
    required_profile = _profile(profile_key) if profile_key is not None else None
    row = connection.execute(
        """
        SELECT access.repository_id, repository.provider_repository_id,
               installation.provider_installation_id
        FROM review_agent.github_app_repository_access AS access
        JOIN review_agent.repositories AS repository
          ON repository.id = access.repository_id
        JOIN review_agent.github_app_installations AS installation
          ON installation.id = access.installation_id
        WHERE repository.provider = 'github'
          AND repository.provider_repository_id = %s
          AND access.access_state = 'available'
          AND access.enabled
          AND (%s::text IS NULL OR access.profile_key = %s)
          AND installation.status = 'active'
          AND installation.contents_permission IN ('read', 'write')
          AND installation.issues_permission IN ('read', 'write')
          AND installation.pull_requests_permission IN ('read', 'write')
        """,
        (
            _positive(provider_repository_id, "provider_repository_id"),
            required_profile,
            required_profile,
        ),
    ).fetchone()
    if row is None:
        raise GitHubAppRepositoryUnauthorized(
            "repository is not authorized for GitHub App review reads"
        )
    authorized_repository_id, authorized_provider_id, provider_installation_id = row
    return GitHubAppAuthorization(
        repository_id=RepositoryId(authorized_repository_id),
        provider_repository_id=authorized_provider_id,
        provider_installation_id=provider_installation_id,
    )


def authorize_review_publication(
    connection: psycopg.Connection[TupleRow],
    provider_repository_id: int,
    *,
    profile_key: str | None = None,
) -> GitHubAppAuthorization:
    """Authorize deterministic review writes for one currently enabled repository."""
    _require_transaction(connection)
    required_profile = _profile(profile_key) if profile_key is not None else None
    row = connection.execute(
        """
        SELECT access.repository_id, repository.provider_repository_id,
               installation.provider_installation_id
        FROM review_agent.github_app_repository_access AS access
        JOIN review_agent.repositories AS repository
          ON repository.id = access.repository_id
        JOIN review_agent.github_app_installations AS installation
          ON installation.id = access.installation_id
        WHERE repository.provider = 'github'
          AND repository.provider_repository_id = %s
          AND access.access_state = 'available'
          AND access.enabled
          AND (%s::text IS NULL OR access.profile_key = %s)
          AND installation.status = 'active'
          AND installation.issues_permission = 'write'
          AND installation.pull_requests_permission = 'write'
        """,
        (
            _positive(provider_repository_id, "provider_repository_id"),
            required_profile,
            required_profile,
        ),
    ).fetchone()
    if row is None:
        raise GitHubAppRepositoryUnauthorized(
            "repository is not authorized for GitHub App review publication"
        )
    repository_id, provider_id, installation_id = row
    return GitHubAppAuthorization(
        repository_id=RepositoryId(repository_id),
        provider_repository_id=provider_id,
        provider_installation_id=installation_id,
    )


def authorize_documentation_review(
    connection: psycopg.Connection[TupleRow],
    provider_repository_id: int,
    *,
    profile_key: str | None = None,
    automatic: bool = False,
) -> GitHubAppAuthorization:
    """Apply current docs operating policy and approved Checks access to real work."""
    from . import documentation_operating_policy
    from ..domain.documentation_operating_policy import DocumentationMode

    authority = authorize_review_publication(
        connection, provider_repository_id, profile_key=profile_key,
    )
    installation = get_installation_by_provider_id(connection, authority.provider_installation_id)
    if installation.checks_permission is not PermissionLevel.WRITE:
        raise GitHubAppDocumentationUnauthorized("documentation_checks_missing")
    policy = documentation_operating_policy.resolve(connection, repository_id=int(authority.repository_id))
    if policy.resolved.effective_mode is DocumentationMode.OFF:
        raise GitHubAppDocumentationUnauthorized("documentation_disabled")
    if automatic and policy.resolved.effective_mode is not DocumentationMode.AUTOMATIC:
        raise GitHubAppDocumentationUnauthorized("documentation_automatic_disabled")
    return authority


def authorize_review_admission(
    connection: psycopg.Connection[TupleRow],
    *,
    provider_repository_id: int,
    provider_installation_id: int,
    profile_key: str,
) -> ReviewAdmissionAuthorization:
    """Lock and reauthorize one exact App review immediately before admission."""
    _require_transaction(connection)
    row = connection.execute(
        """
        SELECT access.repository_id, repository.provider_repository_id,
               installation.provider_installation_id, repository.full_name,
               access.profile_key
        FROM review_agent.github_app_repository_access AS access
        JOIN review_agent.repositories AS repository
          ON repository.id = access.repository_id
        JOIN review_agent.github_app_installations AS installation
          ON installation.id = access.installation_id
        WHERE repository.provider = 'github'
          AND repository.provider_repository_id = %s
          AND installation.provider_installation_id = %s
          AND access.access_state = 'available'
          AND access.enabled
          AND access.profile_key = %s
          AND installation.status = 'active'
          AND installation.contents_permission IN ('read', 'write')
          AND installation.issues_permission IN ('read', 'write')
          AND installation.pull_requests_permission IN ('read', 'write')
        FOR UPDATE OF access, installation, repository
        """,
        (
            _positive(provider_repository_id, "provider_repository_id"),
            _positive(provider_installation_id, "provider_installation_id"),
            _profile(profile_key),
        ),
    ).fetchone()
    if row is None:
        raise GitHubAppRepositoryUnauthorized(
            "repository is not authorized for GitHub App review admission"
        )
    repository_id, repository_provider_id, installation_provider_id, name, profile = row
    return ReviewAdmissionAuthorization(
        repository_id=RepositoryId(repository_id),
        provider_repository_id=repository_provider_id,
        provider_installation_id=installation_provider_id,
        full_name=name,
        profile_key=profile,
    )


def _lock_repository_access(
    connection: psycopg.Connection[TupleRow],
    repository_id: RepositoryId,
    *,
    expected_revision: str | None = None,
) -> RepositoryAccessState:
    _require_transaction(connection)
    with connection.cursor(row_factory=class_row(_RepositoryAccessRow)) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_ACCESS_COLUMNS}
            FROM review_agent.github_app_repository_access AS access
            JOIN review_agent.repositories AS repository
              ON repository.id = access.repository_id
            WHERE access.repository_id = %s
            FOR UPDATE OF access
            """,
            (_positive(repository_id, "repository_id"),),
        ).fetchone()
    if row is None:
        raise GitHubAppRepositoryNotFound("GitHub App repository access was not found")
    if expected_revision is not None and row.revision != expected_revision:
        raise RepositoryAccessChanged("repository access changed before confirmation")
    return _access(row)


def _record_event(
    connection: psycopg.Connection[TupleRow],
    state: RepositoryAccessState,
    event_kind: AccessEvent,
) -> None:
    connection.execute(
        """
        INSERT INTO review_agent.github_app_repository_access_events (
            repository_id, installation_id, event_kind, access_state, enabled,
            trigger_mode, profile_key, actor, reason, recorded_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        """,
        (
            state.repository_id,
            state.installation_id,
            event_kind.value,
            state.access_state.value,
            state.enabled,
            state.trigger_mode.value,
            state.profile_key,
            state.updated_by,
            state.update_reason,
        ),
    )


def grant_repository_access(
    connection: psycopg.Connection[TupleRow],
    *,
    installation_id: GitHubAppInstallationId,
    provider_repository_id: int,
    full_name: str,
    actor: str,
    reason: str,
    trigger_mode: TriggerMode = TriggerMode.MANUAL,
) -> RepositoryAccessState:
    """Make one installation repository available without enabling reviews."""
    _require_transaction(connection)
    installation = _lock_installation(connection, installation_id, exclusive=False)
    if installation.status is InstallationStatus.DELETED:
        raise GitHubAppStateError("installation is deleted")
    access_state = (
        RepositoryAccess.INSTALLATION_SUSPENDED
        if installation.status is InstallationStatus.SUSPENDED
        else RepositoryAccess.AVAILABLE
    )
    updated_by = _text(actor, "actor", 120)
    update_reason = _text(reason, "reason", 500)
    repository = registry.ensure_repository(
        connection,
        registry.RepositoryDefinition(
            provider="github",
            provider_repository_id=_positive(
                provider_repository_id, "provider_repository_id"
            ),
            full_name=full_name,
        ),
    )
    changed = connection.execute(
        """
        INSERT INTO review_agent.github_app_repository_access (
            repository_id, installation_id, access_state, enabled, trigger_mode,
            profile_key, enabled_at, disabled_at, updated_by, update_reason,
            updated_at
        ) VALUES (
            %s, %s, %s, false, %s, NULL, NULL,
            CASE WHEN %s = 'available' THEN NULL ELSE CURRENT_TIMESTAMP END,
            %s, %s, CURRENT_TIMESTAMP
        )
        ON CONFLICT (repository_id) DO UPDATE SET
            installation_id = EXCLUDED.installation_id,
            access_state = EXCLUDED.access_state,
            trigger_mode = CASE
                WHEN review_agent.github_app_repository_access.automatic_activation_blocked
                THEN review_agent.github_app_repository_access.trigger_mode
                ELSE EXCLUDED.trigger_mode
            END,
            enabled = CASE
                WHEN review_agent.github_app_repository_access.installation_id
                     = EXCLUDED.installation_id
                 AND review_agent.github_app_repository_access.access_state
                     = EXCLUDED.access_state
                 AND EXCLUDED.access_state = 'available'
                THEN review_agent.github_app_repository_access.enabled
                ELSE false
            END,
            enabled_at = CASE
                 WHEN review_agent.github_app_repository_access.installation_id
                     = EXCLUDED.installation_id
                 AND review_agent.github_app_repository_access.access_state
                     = EXCLUDED.access_state
                 AND EXCLUDED.access_state = 'available'
                THEN review_agent.github_app_repository_access.enabled_at
                ELSE NULL
            END,
            disabled_at = CASE
                 WHEN review_agent.github_app_repository_access.installation_id
                     = EXCLUDED.installation_id
                 AND review_agent.github_app_repository_access.access_state
                     = EXCLUDED.access_state
                 AND EXCLUDED.access_state = 'available'
                THEN review_agent.github_app_repository_access.disabled_at
                ELSE CURRENT_TIMESTAMP
            END,
            updated_by = EXCLUDED.updated_by,
            update_reason = EXCLUDED.update_reason,
            updated_at = CURRENT_TIMESTAMP
        WHERE (
            review_agent.github_app_repository_access.installation_id,
            review_agent.github_app_repository_access.access_state
        ) IS DISTINCT FROM (
            EXCLUDED.installation_id,
            EXCLUDED.access_state
        )
          AND review_agent.github_app_repository_access.installation_id
              <= EXCLUDED.installation_id
        RETURNING repository_id
        """,
        (
            repository.id,
            installation.id,
            access_state.value,
            trigger_mode.value,
            access_state.value,
            updated_by,
            update_reason,
        ),
    ).fetchone()
    state = get_repository_access(connection, repository.id)
    if changed is not None:
        _record_event(connection, state, AccessEvent.GRANTED)
    return state


def _has_review_permissions(installation: InstallationDefinition | GitHubAppInstallation) -> bool:
    return (
        installation.contents_permission is PermissionLevel.READ
        and installation.issues_permission is PermissionLevel.WRITE
        and installation.pull_requests_permission is PermissionLevel.WRITE
    )


def enable_repository(
    connection: psycopg.Connection[TupleRow],
    *,
    repository_id: RepositoryId,
    profile_key: str,
    trigger_mode: TriggerMode,
    actor: str,
    reason: str,
    expected_revision: str | None = None,
) -> RepositoryAccessState:
    """Enable reviews only while the App has active access to the repository."""
    _require_transaction(connection)
    current = get_repository_access(connection, repository_id)
    installation = _lock_installation(
        connection, current.installation_id, exclusive=False
    )
    current = _lock_repository_access(
        connection, repository_id, expected_revision=expected_revision
    )
    if (
        current.installation_id != installation.id
        or current.access_state is not RepositoryAccess.AVAILABLE
        or installation.status is not InstallationStatus.ACTIVE
    ):
        raise GitHubAppStateError("repository access is not available")
    if not _has_review_permissions(installation):
        raise GitHubAppStateError("GitHub App installation is missing required permissions")
    updated_by = _text(actor, "actor", 120)
    update_reason = _text(reason, "reason", 500)
    normalized_profile = _profile(profile_key)
    if (
        current.enabled
        and not current.automatic_activation_blocked
        and current.profile_key == normalized_profile
        and current.trigger_mode is trigger_mode
    ):
        return current
    connection.execute(
        """
        UPDATE review_agent.github_app_repository_access
        SET enabled = true,
            automatic_activation_blocked = false,
            trigger_mode = %s,
            profile_key = %s,
            enabled_at = CURRENT_TIMESTAMP,
            disabled_at = NULL,
            updated_by = %s,
            update_reason = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE repository_id = %s
        """,
        (
            trigger_mode.value,
            normalized_profile,
            updated_by,
            update_reason,
            repository_id,
        ),
    )
    state = get_repository_access(connection, repository_id)
    _record_event(connection, state, AccessEvent.ENABLED)
    return state


def disable_repository(
    connection: psycopg.Connection[TupleRow],
    *,
    repository_id: RepositoryId,
    actor: str,
    reason: str,
    expected_revision: str | None = None,
) -> RepositoryAccessState:
    """Disable review admission while retaining the installation grant."""
    _require_transaction(connection)
    current = _lock_repository_access(
        connection, repository_id, expected_revision=expected_revision
    )
    if current.access_state is not RepositoryAccess.AVAILABLE:
        raise GitHubAppStateError("repository access is not available")
    changed = connection.execute(
        """
        UPDATE review_agent.github_app_repository_access
        SET enabled = false,
            automatic_activation_blocked = true,
            trigger_mode = 'manual',
            disabled_at = CURRENT_TIMESTAMP,
            updated_by = %s,
            update_reason = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE repository_id = %s
          AND (
              enabled
              OR NOT automatic_activation_blocked
              OR trigger_mode <> 'manual'
          )
        RETURNING repository_id
        """,
        (
            _text(actor, "actor", 120),
            _text(reason, "reason", 500),
            repository_id,
        ),
    ).fetchone()
    state = get_repository_access(connection, repository_id)
    if changed is not None and current.enabled:
        _record_event(connection, state, AccessEvent.DISABLED)
    return state


def set_repository_activation_policy(
    connection: psycopg.Connection[TupleRow],
    *,
    installation_id: GitHubAppInstallationId,
    policy: RepositoryActivationPolicy,
    actor: str,
    reason: str,
) -> GitHubAppInstallation:
    """Set whether one installation requires explicit or lazy repository approval."""
    _require_transaction(connection)
    installation = _lock_installation(connection, installation_id, exclusive=True)
    if installation.status is InstallationStatus.DELETED:
        raise GitHubAppStateError("a deleted installation cannot be approved")
    if policy is RepositoryActivationPolicy.AUTOMATIC and (
        installation.status is not InstallationStatus.ACTIVE
        or not _has_review_permissions(installation)
    ):
        raise GitHubAppStateError(
            "automatic repository activation requires an active review-capable installation"
        )
    if installation.repository_activation_policy is policy:
        return installation

    updated_by = _text(actor, "actor", 120)
    update_reason = _text(reason, "reason", 500)
    connection.execute(
        """
        UPDATE review_agent.github_app_installations
        SET repository_activation_policy = %s,
            activation_policy_actor = %s,
            activation_policy_reason = %s,
            activation_policy_changed_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s
        """,
        (policy.value, updated_by, update_reason, installation.id),
    )
    if policy is RepositoryActivationPolicy.EXPLICIT:
        connection.execute(
            """
            WITH updated AS (
                UPDATE review_agent.github_app_repository_access
                SET enabled = false,
                    disabled_at = CURRENT_TIMESTAMP,
                    updated_by = %s,
                    update_reason = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE installation_id = %s
                  AND trigger_mode = 'automatic'
                  AND enabled
                RETURNING repository_id, installation_id, access_state, enabled,
                          trigger_mode, profile_key, updated_by, update_reason
            )
            INSERT INTO review_agent.github_app_repository_access_events (
                repository_id, installation_id, event_kind, access_state,
                enabled, trigger_mode, profile_key, actor, reason, recorded_at
            )
            SELECT repository_id, installation_id, 'disabled', access_state,
                   enabled, trigger_mode, profile_key, updated_by,
                   update_reason, CURRENT_TIMESTAMP
            FROM updated
            """,
            (updated_by, update_reason, installation.id),
        )
    return get_installation(connection, installation.id)


def enable_automatic_repository(
    connection: psycopg.Connection[TupleRow],
    *,
    provider_installation_id: int,
    provider_repository_id: int,
    full_name: str,
    profile_key: str,
    actor: str,
    reason: str,
    observation: RepositoryAccessObservation,
) -> RepositoryAccessState:
    """Enable one provider-verified repository under an approved installation."""
    _require_transaction(connection)
    installation = get_installation_by_provider_id(
        connection,
        provider_installation_id,
        for_update=True,
    )
    if (
        installation.status is not InstallationStatus.ACTIVE
        or installation.repository_activation_policy
        is not RepositoryActivationPolicy.AUTOMATIC
    ):
        raise GitHubAppRepositoryUnauthorized(
            "installation does not allow automatic repository activation"
        )
    # Lock catalog then access, as onboarding does; NO KEY UPDATE still lets a
    # removal's audit event reference the catalog row. A removal committed during
    # the GitHub verification changes the access row or, before any grant, the
    # installation row, and must not be overwritten.
    connection.execute(
        "SELECT id FROM review_agent.repositories WHERE provider = 'github' AND provider_repository_id = %s FOR NO KEY UPDATE",
        (provider_repository_id,),
    )
    access_version = connection.execute(
        """SELECT access.xmin::text
        FROM review_agent.github_app_repository_access access
        JOIN review_agent.repositories repository ON repository.id = access.repository_id
        WHERE repository.provider = 'github' AND repository.provider_repository_id = %s
        FOR UPDATE OF access""",
        (provider_repository_id,),
    ).fetchone()
    if (
        observe_installation(connection, provider_installation_id).version,
        access_version[0] if access_version else None,
    ) != (
        observation.installation_versions.get(provider_installation_id),
        observation.version,
    ):
        raise RepositoryAccessChanged("repository access changed during verification")
    access = grant_repository_access(
        connection,
        installation_id=installation.id,
        provider_repository_id=provider_repository_id,
        full_name=full_name,
        actor=actor,
        reason=reason,
        trigger_mode=TriggerMode.AUTOMATIC,
    )
    if access.installation_id != installation.id:
        raise GitHubAppRepositoryUnauthorized(
            "repository belongs to another GitHub App installation"
        )
    if access.automatic_activation_blocked:
        raise GitHubAppRepositoryUnauthorized(
            "repository has an explicit automatic-activation block"
        )
    profile = _profile(profile_key)
    if access.enabled and access.profile_key == profile:
        return access
    return enable_repository(
        connection,
        repository_id=access.repository_id,
        profile_key=profile,
        trigger_mode=TriggerMode.AUTOMATIC,
        actor=actor,
        reason=reason,
    )


def remove_repository_access(
    connection: psycopg.Connection[TupleRow],
    *,
    repository_id: RepositoryId,
    actor: str,
    reason: str,
) -> RepositoryAccessState:
    """Fence a repository removed from the App installation."""
    _require_transaction(connection)
    _lock_repository_access(connection, repository_id)
    changed = connection.execute(
        """
        UPDATE review_agent.github_app_repository_access
        SET access_state = 'removed',
            enabled = false,
            disabled_at = CURRENT_TIMESTAMP,
            updated_by = %s,
            update_reason = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE repository_id = %s
          AND access_state IN ('available', 'installation_suspended')
        RETURNING repository_id
        """,
        (
            _text(actor, "actor", 120),
            _text(reason, "reason", 500),
            repository_id,
        ),
    ).fetchone()
    state = get_repository_access(connection, repository_id)
    if changed is not None:
        _record_event(connection, state, AccessEvent.REMOVED)
    return state


def record_repository_selection(
    connection: psycopg.Connection[TupleRow],
    installation_id: GitHubAppInstallationId,
    selection: RepositorySelection,
) -> None:
    """Record the reported scope only. Sync still requires a live selected grant."""
    _require_transaction(connection)
    connection.execute(
        """UPDATE review_agent.github_app_installations
        SET repository_selection = %s, updated_at = GREATEST(updated_at, statement_timestamp())
        WHERE id = %s AND status <> 'deleted'""",
        (selection.value, installation_id),
    )


def remove_repository_access_for_installation(
    connection: psycopg.Connection[TupleRow],
    *,
    provider_repository_id: int,
    expected_provider_installation_id: int,
    actor: str,
    reason: str,
) -> RepositoryAccessState | None:
    """Remove access only if the named installation still owns the repository."""
    _require_transaction(connection)
    # Automatic activation compares this version, so the removal is seen even
    # for a repository that has no local grant yet.
    connection.execute(
        """UPDATE review_agent.github_app_installations
        SET updated_at = GREATEST(updated_at, statement_timestamp())
        WHERE provider_installation_id = %s""",
        (_positive(expected_provider_installation_id, "expected_provider_installation_id"),),
    )
    row = connection.execute(
        """
        SELECT access.repository_id
        FROM review_agent.github_app_repository_access AS access
        JOIN review_agent.repositories AS repository
          ON repository.id = access.repository_id
        JOIN review_agent.github_app_installations AS installation
          ON installation.id = access.installation_id
        WHERE repository.provider = 'github'
          AND repository.provider_repository_id = %s
          AND installation.provider_installation_id = %s
        FOR UPDATE OF access
        """,
        (
            _positive(provider_repository_id, "provider_repository_id"),
            _positive(
                expected_provider_installation_id,
                "expected_provider_installation_id",
            ),
        ),
    ).fetchone()
    if row is None:
        return None
    return remove_repository_access(
        connection,
        repository_id=RepositoryId(row[0]),
        actor=actor,
        reason=reason,
    )


def _remove_missing_repository_access(
    connection: psycopg.Connection[TupleRow],
    *,
    installation_id: GitHubAppInstallationId,
    current_provider_repository_ids: Sequence[int],
    actor: str,
    reason: str,
) -> int:
    """Fence absent access in one set operation owned by this installation."""
    updated_by = _text(actor, "actor", 120)
    update_reason = _text(reason, "reason", 500)
    current_ids = [
        _positive(value, "provider_repository_id")
        for value in current_provider_repository_ids
    ]
    result = connection.execute(
        """
        WITH updated AS (
            UPDATE review_agent.github_app_repository_access AS access
            SET access_state = 'removed',
                enabled = false,
                disabled_at = CURRENT_TIMESTAMP,
                updated_by = %s,
                update_reason = %s,
                updated_at = CURRENT_TIMESTAMP
            FROM review_agent.repositories AS repository
            WHERE access.repository_id = repository.id
              AND access.installation_id = %s
              AND access.access_state IN ('available', 'installation_suspended')
              AND NOT (repository.provider_repository_id = ANY(%s))
            RETURNING access.repository_id, access.installation_id,
                      access.access_state, access.enabled, access.trigger_mode,
                      access.profile_key, access.updated_by, access.update_reason
        )
        INSERT INTO review_agent.github_app_repository_access_events (
            repository_id, installation_id, event_kind, access_state, enabled,
            trigger_mode, profile_key, actor, reason, recorded_at
        )
        SELECT repository_id, installation_id, 'removed', access_state, enabled,
               trigger_mode, profile_key, updated_by, update_reason,
               CURRENT_TIMESTAMP
        FROM updated
        """,
        (updated_by, update_reason, installation_id, current_ids),
    )
    return result.rowcount


def reconcile_selected_installation(
    connection: psycopg.Connection[TupleRow],
    *,
    definition: InstallationDefinition,
    status: InstallationStatus,
    repositories: Sequence[InstallationRepositoryDefinition],
    observation: InstallationObservation,
    actor: str,
    reason: str,
) -> InstallationReconciliationResult:
    """Atomically reconcile one complete selected-installation inventory."""
    _require_transaction(connection)
    if definition.repository_selection is not RepositorySelection.SELECTED:
        raise GitHubAppStateError(
            "only selected-repository installations can be reconciled"
        )
    if status is InstallationStatus.DELETED:
        raise GitHubAppStateError("a deleted provider installation cannot be synced")
    updated_by = _text(actor, "actor", 120)
    update_reason = _text(reason, "reason", 500)
    normalized_repositories: list[InstallationRepositoryDefinition] = []
    provider_ids: set[int] = set()
    for repository in repositories:
        normalized = registry.resolve_repository(
            registry.RepositoryDefinition(
                provider="github",
                provider_repository_id=repository.provider_repository_id,
                full_name=repository.full_name,
            )
        )
        if normalized.provider_repository_id in provider_ids:
            raise GitHubAppStateError(
                "installation inventory contains a duplicate repository"
            )
        provider_ids.add(normalized.provider_repository_id)
        normalized_repositories.append(
            InstallationRepositoryDefinition(
                provider_repository_id=normalized.provider_repository_id,
                full_name=normalized.full_name,
            )
        )

    installation = sync_installation(connection, definition, observation=observation)
    # The upsert now owns the installation lock. A new manual or automatic grant
    # does not change its version and must not be retired by an older inventory.
    if _grant_versions(connection, installation.id) != observation.grants:
        raise RepositoryAccessChanged("Repository inventory changed during sync")
    if installation.status is not status:
        installation = set_installation_status(
            connection,
            installation_id=installation.id,
            status=status,
            actor=updated_by,
            reason=update_reason,
        )

    enabled_count = 0
    for repository in normalized_repositories:
        access = grant_repository_access(
            connection,
            installation_id=installation.id,
            provider_repository_id=repository.provider_repository_id,
            full_name=repository.full_name,
            actor=updated_by,
            reason=update_reason,
            trigger_mode=TriggerMode.AUTOMATIC,
        )
        if access.installation_id != installation.id:
            raise GitHubAppStateError(
                "repository inventory conflicts with another installation: "
                f"{repository.provider_repository_id}"
            )
        if access.enabled:
            enabled_count += 1

    removed_count = _remove_missing_repository_access(
        connection,
        installation_id=installation.id,
        current_provider_repository_ids=tuple(provider_ids),
        actor=updated_by,
        reason=update_reason,
    )
    return InstallationReconciliationResult(
        installation=installation,
        repositories_seen=len(normalized_repositories),
        repositories_removed=removed_count,
        repositories_enabled=enabled_count,
    )


def set_installation_status(
    connection: psycopg.Connection[TupleRow],
    *,
    installation_id: GitHubAppInstallationId,
    status: InstallationStatus,
    actor: str,
    reason: str,
) -> GitHubAppInstallation:
    """Transition an installation and fence or restore its repositories atomically."""
    _require_transaction(connection)
    current = _lock_installation(connection, installation_id, exclusive=True)
    if current.status is InstallationStatus.DELETED:
        raise GitHubAppStateError("a deleted installation cannot transition")
    if current.status is status:
        return current
    if (
        status is InstallationStatus.ACTIVE
        and current.status is not InstallationStatus.SUSPENDED
    ):
        raise GitHubAppStateError("only a suspended installation can become active")

    updated_by = _text(actor, "actor", 120)
    update_reason = _text(reason, "reason", 500)
    connection.execute(
        """
        UPDATE review_agent.github_app_installations
        SET status = %s,
            suspended_at = CASE
                WHEN %s = 'suspended' THEN CURRENT_TIMESTAMP
                WHEN %s = 'active' THEN NULL
                ELSE suspended_at
            END,
            deleted_at = CASE
                WHEN %s = 'deleted' THEN CURRENT_TIMESTAMP
                ELSE NULL
            END,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s
        """,
        (
            status.value,
            status.value,
            status.value,
            status.value,
            installation_id,
        ),
    )
    connection.execute(
        """
        INSERT INTO review_agent.github_app_installation_events (
            installation_id, previous_status, status, actor, reason, recorded_at
        ) VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        """,
        (
            installation_id,
            current.status.value,
            status.value,
            updated_by,
            update_reason,
        ),
    )

    if status is InstallationStatus.ACTIVE:
        access_state = RepositoryAccess.AVAILABLE
        event_kind = AccessEvent.INSTALLATION_RESTORED
        allowed_previous = [RepositoryAccess.INSTALLATION_SUSPENDED.value]
    elif status is InstallationStatus.SUSPENDED:
        access_state = RepositoryAccess.INSTALLATION_SUSPENDED
        event_kind = AccessEvent.INSTALLATION_SUSPENDED
        allowed_previous = [RepositoryAccess.AVAILABLE.value]
    else:
        access_state = RepositoryAccess.INSTALLATION_DELETED
        event_kind = AccessEvent.INSTALLATION_DELETED
        allowed_previous = [
            RepositoryAccess.AVAILABLE.value,
            RepositoryAccess.INSTALLATION_SUSPENDED.value,
        ]

    connection.execute(
        """
        WITH updated AS (
            UPDATE review_agent.github_app_repository_access
            SET access_state = %s,
                enabled = false,
                disabled_at = CURRENT_TIMESTAMP,
                updated_by = %s,
                update_reason = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE installation_id = %s
              AND access_state = ANY(%s)
            RETURNING repository_id, installation_id, access_state, enabled,
                      trigger_mode, profile_key, updated_by, update_reason
        )
        INSERT INTO review_agent.github_app_repository_access_events (
            repository_id, installation_id, event_kind, access_state, enabled,
            trigger_mode, profile_key, actor, reason, recorded_at
        )
        SELECT repository_id, installation_id, %s, access_state, enabled,
               trigger_mode, profile_key, updated_by, update_reason,
               CURRENT_TIMESTAMP
        FROM updated
        """,
        (
            access_state.value,
            updated_by,
            update_reason,
            installation_id,
            allowed_previous,
            event_kind.value,
        ),
    )
    return get_installation(connection, installation_id)


@dataclass(frozen=True, slots=True)
class RepositoryAccessObservation:
    provider_repository_id: int | None
    version: str | None
    repository_version: str | None
    installation_versions: Mapping[int, str]
    delivery_cursor: int = 0


def observe_repository_access(
    connection: psycopg.Connection[TupleRow], *, repository: str
) -> RepositoryAccessObservation:
    """Capture the committed local grant before a network verification starts."""
    # GitHub identifies the installation only after this read. Owner names
    # can change, so keep just IDs and versions for this manual operation.
    cursor = _delivery_cursor(connection)
    versions = dict(connection.execute(
        """SELECT provider_installation_id, xmin::text
        FROM review_agent.github_app_installations WHERE status <> 'deleted'"""
    ))
    row = connection.execute(
        """SELECT repository.provider_repository_id, access.xmin::text, repository.xmin::text
        FROM review_agent.repositories repository
        LEFT JOIN review_agent.github_app_repository_access access ON access.repository_id = repository.id
        WHERE repository.provider = 'github' AND lower(repository.full_name) = lower(%s)""",
        (repository,),
    ).fetchone()
    return (
        RepositoryAccessObservation(row[0], row[1], row[2], versions, cursor)
        if row
        else RepositoryAccessObservation(None, None, None, versions, cursor)
    )


def observe_automatic_activation(
    connection: psycopg.Connection[TupleRow],
    *,
    provider_installation_id: int,
    provider_repository_id: int,
) -> RepositoryAccessObservation:
    """Capture installation and grant versions, by provider ID, before automatic activation verifies a repository."""
    row = connection.execute(
        """SELECT installation.xmin::text, (
            SELECT access.xmin::text
            FROM review_agent.github_app_repository_access access
            JOIN review_agent.repositories repository ON repository.id = access.repository_id
            WHERE repository.provider = 'github' AND repository.provider_repository_id = %s)
        FROM review_agent.github_app_installations installation
        WHERE installation.provider_installation_id = %s""",
        (provider_repository_id, provider_installation_id),
    ).fetchone()
    return RepositoryAccessObservation(
        provider_repository_id,
        row[1] if row else None,
        None,
        installation_versions={provider_installation_id: row[0]} if row else {},
    )


def accept_verified_repository(
    connection: psycopg.Connection[TupleRow],
    *,
    definition: InstallationDefinition,
    status: InstallationStatus,
    repository: InstallationRepositoryDefinition,
    observation: RepositoryAccessObservation,
    profile: str,
    actor: str,
    reason: str,
) -> tuple[GitHubAppInstallation, RepositoryAccessState]:
    """Apply a verified grant without overwriting concurrent local revocation."""
    if status is not InstallationStatus.ACTIVE:
        raise GitHubAppStateError("GitHub App installation is not active")
    if not _has_review_permissions(definition):
        raise GitHubAppStateError(
            "GitHub App installation is missing required permissions"
        )
    installation_id = definition.provider_installation_id
    expected = observation.installation_versions.get(installation_id)
    if expected is None:
        # Only a genuinely new installation may be inserted.
        installation = sync_installation(
            connection, definition,
            observation=InstallationObservation(None, delivery_cursor=observation.delivery_cursor),
        )
    else:
        installation = get_installation_by_provider_id(
            connection, installation_id, for_update=True
        )
        if observe_installation(connection, installation_id).version != expected:
            raise RepositoryAccessChanged("Installation changed during verification")
    if installation.status is not InstallationStatus.ACTIVE:
        raise GitHubAppStateError(
            "Synchronize the unavailable GitHub App installation before approving"
        )
    if not _has_review_permissions(installation):
        raise GitHubAppStateError("Synchronize GitHub App permissions before approving")
    catalog = connection.execute(
        "SELECT id, xmin::text FROM review_agent.repositories WHERE provider = 'github' AND provider_repository_id = %s FOR UPDATE",
        (repository.provider_repository_id,),
    ).fetchone()
    if (catalog[1] if catalog else None) != observation.repository_version:
        raise GitHubAppStateError(
            "Repository identity changed during verification. Refresh and try again"
        )
    if catalog is None:
        registry.ensure_repository(
            connection,
            registry.RepositoryDefinition(
                provider="github",
                provider_repository_id=repository.provider_repository_id,
                full_name=repository.full_name,
            ),
        )
    row = connection.execute(
        """SELECT access.xmin::text, access.access_state, access.installation_id
        FROM review_agent.github_app_repository_access access
        JOIN review_agent.repositories repository ON repository.id = access.repository_id
        WHERE repository.provider = 'github' AND repository.provider_repository_id = %s
        FOR UPDATE OF access""",
        (repository.provider_repository_id,),
    ).fetchone()
    if (row[0] if row else None) != observation.version or (
        observation.provider_repository_id is not None
        and observation.provider_repository_id != repository.provider_repository_id
    ):
        raise GitHubAppStateError(
            "Repository access changed during verification. Refresh and try again"
        )
    # A deleted installation cannot return. Its replacement may use "all",
    # which has no selected-inventory sync to reassign this exact grant.
    if row is not None and not (
        (row[1] == RepositoryAccess.AVAILABLE.value and row[2] == installation.id)
        or (row[1] == RepositoryAccess.INSTALLATION_DELETED.value and row[2] < installation.id)
    ):
        raise GitHubAppStateError(
            "Synchronize the unavailable repository grant before approving"
        )
    current = grant_repository_access(
        connection,
        installation_id=installation.id,
        provider_repository_id=repository.provider_repository_id,
        full_name=repository.full_name,
        actor=actor,
        reason=reason,
        trigger_mode=TriggerMode.MANUAL,
    )
    if current.installation_id != installation.id:
        raise GitHubAppStateError(
            "Repository belongs to another GitHub App installation"
        )
    state = enable_repository(
        connection,
        repository_id=current.repository_id,
        profile_key=profile,
        trigger_mode=TriggerMode.MANUAL,
        actor=actor,
        reason=reason,
    )
    return installation, state
