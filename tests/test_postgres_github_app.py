from __future__ import annotations

import os
import sys
import time
import unittest
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import psycopg


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = ROOT / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.postgres import github_app  # noqa: E402
from review_agent.postgres.migrations import runner  # noqa: E402


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")


def access_events(
    connection: psycopg.Connection, installation_id: int
) -> list[tuple[int, str, bool]]:
    return connection.execute(
        """SELECT repository_id, event_kind, enabled
           FROM review_agent.github_app_repository_access_events
           WHERE installation_id = %s ORDER BY recorded_at, id""",
        (installation_id,),
    ).fetchall()


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class PostgreSQLGitHubAppTests(unittest.TestCase):
    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)

    def definition(self) -> github_app.InstallationDefinition:
        return github_app.InstallationDefinition(
            provider_installation_id=7001,
            account_id=8001,
            account_login="CCimen",
            account_type=github_app.AccountType.USER,
            repository_selection=github_app.RepositorySelection.SELECTED,
            contents_permission=github_app.PermissionLevel.READ,
            issues_permission=github_app.PermissionLevel.WRITE,
            pull_requests_permission=github_app.PermissionLevel.WRITE,
        )

    def installation(self) -> github_app.GitHubAppInstallation:
        with psycopg.connect(DSN) as connection, connection.transaction():
            return github_app.sync_installation(connection, self.definition())

    def test_first_onboarding_cannot_reverse_a_removal_during_verification(self) -> None:
        self.installation()
        name = "ccimen/new"
        with psycopg.connect(DSN) as db, db.transaction():
            before = github_app.observe_repository_access(db, repository=name)
        with psycopg.connect(DSN) as db, db.transaction():
            github_app.remove_repository_access_for_installation(
                db, provider_repository_id=9002, expected_provider_installation_id=7001,
                actor="github-app", reason="removed",
            )
        with psycopg.connect(DSN) as db:
            with self.assertRaises(github_app.RepositoryAccessChanged), db.transaction():
                github_app.accept_verified_repository(
                    db, definition=self.definition(), observation=before,
                    status=github_app.InstallationStatus.ACTIVE,
                    repository=github_app.InstallationRepositoryDefinition(9002, name),
                    profile="standard", actor="admin", reason="onboard",
                )
            with db.transaction():
                self.assertEqual(github_app.list_repository_access(db, limit=1), ())

    def test_old_inventory_cannot_undo_a_new_grant_or_suspension(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as db:
            for change in ("grant", "suspend"):
                with db.transaction():
                    before = github_app.observe_installation(db, 7001, inventory=True)
                with db.transaction():
                    if change == "grant":
                        github_app.grant_repository_access(
                            db, installation_id=installation.id, provider_repository_id=9002,
                            full_name="CCimen/new", actor="admin", reason="add",
                        )
                    else:
                        github_app.set_installation_status(
                            db, installation_id=installation.id, actor="github-app",
                            status=github_app.InstallationStatus.SUSPENDED, reason="suspend",
                        )
                with self.assertRaises(github_app.RepositoryAccessChanged), db.transaction():
                    github_app.reconcile_selected_installation(
                        db, definition=self.definition(), observation=before, repositories=(),
                        status=github_app.InstallationStatus.ACTIVE, actor="admin", reason="sync",
                    )
            with db.transaction():
                access = github_app.get_repository_access_by_provider_id(db, 9002)
            self.assertEqual(access.access_state, github_app.RepositoryAccess.INSTALLATION_SUSPENDED)

    def test_explicit_onboarding_after_reinstall_with_all_repositories(self) -> None:
        old = self.installation()
        name = "CCimen/new"
        replacement = replace(
            self.definition(), provider_installation_id=7002, repository_selection=github_app.RepositorySelection.ALL
        )
        with psycopg.connect(DSN) as db, db.transaction():
            github_app.grant_repository_access(
                db, installation_id=old.id, provider_repository_id=9002,
                full_name=name, actor="github-app", reason="grant",
            )
            github_app.set_installation_status(
                db, installation_id=old.id, status=github_app.InstallationStatus.DELETED,
                actor="github-app", reason="uninstall",
            )
            current = github_app.sync_installation(db, replacement)
        with psycopg.connect(DSN) as db, db.transaction():
            _, access = github_app.accept_verified_repository(
                db, definition=replacement, status=github_app.InstallationStatus.ACTIVE,
                observation=github_app.observe_repository_access(db, repository=name),
                repository=github_app.InstallationRepositoryDefinition(9002, name),
                profile="standard", actor="admin", reason="onboard",
            )
        self.assertTrue(access.enabled)
        self.assertEqual(access.installation_id, current.id)

    def test_selected_repository_starts_available_and_disabled(self) -> None:
        installation = self.installation()

        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected during pilot installation",
                )
                repeated = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="redelivered repository selection",
                )
                events = access_events(connection, installation.id)

        self.assertEqual(access.access_state, github_app.RepositoryAccess.AVAILABLE)
        self.assertFalse(access.enabled)
        self.assertEqual(repeated, access)
        self.assertEqual(access.trigger_mode, github_app.TriggerMode.MANUAL)
        self.assertIsNone(access.profile_key)
        self.assertEqual(events, [(access.repository_id, "granted", False)])

    def test_approved_automatic_installation_enables_only_the_verified_repository(
        self,
    ) -> None:
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                installation = github_app.sync_installation(
                    connection,
                    github_app.InstallationDefinition(
                        provider_installation_id=7001,
                        account_id=8001,
                        account_login="Example-Org",
                        account_type=github_app.AccountType.ORGANIZATION,
                        repository_selection=github_app.RepositorySelection.ALL,
                        contents_permission=github_app.PermissionLevel.READ,
                        issues_permission=github_app.PermissionLevel.WRITE,
                        pull_requests_permission=github_app.PermissionLevel.WRITE,
                    ),
                )
                self.assertEqual(
                    installation.repository_activation_policy,
                    github_app.RepositoryActivationPolicy.EXPLICIT,
                )
                approved = github_app.set_repository_activation_policy(
                    connection,
                    installation_id=installation.id,
                    policy=github_app.RepositoryActivationPolicy.AUTOMATIC,
                    actor="operator:owner",
                    reason="approved organization-managed reviews",
                )
                access = github_app.enable_automatic_repository(
                    connection,
                    provider_installation_id=7001,
                    provider_repository_id=9001,
                    full_name="Example-Org/service",
                    profile_key="default-standard",
                    actor="github-app:review-delivery",
                    reason="verified exact repository access",
                    observation=github_app.observe_automatic_activation(
                        connection, provider_installation_id=7001, provider_repository_id=9001
                    ),
                )
                authorization = github_app.authorize_review_admission(
                    connection,
                    provider_repository_id=9001,
                    provider_installation_id=7001,
                    profile_key="default-standard",
                )
                with self.assertRaises(
                    github_app.GitHubAppRepositoryUnauthorized
                ):
                    github_app.authorize_review_admission(
                        connection,
                        provider_repository_id=9002,
                        provider_installation_id=7001,
                        profile_key="default-standard",
                    )
                health = github_app.access_health(
                    connection, profile_key="default-standard"
                )

        self.assertEqual(
            approved.repository_activation_policy,
            github_app.RepositoryActivationPolicy.AUTOMATIC,
        )
        self.assertTrue(access.enabled)
        self.assertEqual(access.trigger_mode, github_app.TriggerMode.AUTOMATIC)
        self.assertEqual(authorization.repository_id, access.repository_id)
        self.assertEqual(health.automatic_installations, 1)

    def test_activation_policy_audit_is_all_or_nothing(self) -> None:
        installation = self.installation()

        with psycopg.connect(DSN) as connection:
            with self.assertRaises(psycopg.errors.CheckViolation):
                with connection.transaction():
                    connection.execute(
                        """
                        UPDATE review_agent.github_app_installations
                        SET activation_policy_reason = 'partial audit',
                            activation_policy_changed_at = CURRENT_TIMESTAMP
                        WHERE id = %s
                        """,
                        (installation.id,),
                    )

    def test_requiring_explicit_activation_fences_automatic_repositories(self) -> None:
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                installation = github_app.sync_installation(
                    connection,
                    github_app.InstallationDefinition(
                        provider_installation_id=7001,
                        account_id=8001,
                        account_login="Example-Org",
                        account_type=github_app.AccountType.ORGANIZATION,
                        repository_selection=github_app.RepositorySelection.ALL,
                        contents_permission=github_app.PermissionLevel.READ,
                        issues_permission=github_app.PermissionLevel.WRITE,
                        pull_requests_permission=github_app.PermissionLevel.WRITE,
                    ),
                )
                github_app.set_repository_activation_policy(
                    connection,
                    installation_id=installation.id,
                    policy=github_app.RepositoryActivationPolicy.AUTOMATIC,
                    actor="operator:owner",
                    reason="approved organization-managed reviews",
                )
                access = github_app.enable_automatic_repository(
                    connection,
                    provider_installation_id=7001,
                    provider_repository_id=9001,
                    full_name="Example-Org/service",
                    profile_key="default-standard",
                    actor="github-app:review-delivery",
                    reason="verified exact repository access",
                    observation=github_app.observe_automatic_activation(
                        connection, provider_installation_id=7001, provider_repository_id=9001
                    ),
                )
                restricted = github_app.set_repository_activation_policy(
                    connection,
                    installation_id=installation.id,
                    policy=github_app.RepositoryActivationPolicy.EXPLICIT,
                    actor="operator:owner",
                    reason="returned to explicit repository approval",
                )
                current = github_app.get_repository_access(
                    connection, access.repository_id
                )

        self.assertEqual(
            restricted.repository_activation_policy,
            github_app.RepositoryActivationPolicy.EXPLICIT,
        )
        self.assertFalse(current.enabled)
        self.assertEqual(current.trigger_mode, github_app.TriggerMode.AUTOMATIC)

    def test_manual_disable_pins_a_repository_while_policy_is_explicit(self) -> None:
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                installation = github_app.sync_installation(
                    connection,
                    github_app.InstallationDefinition(
                        provider_installation_id=7001,
                        account_id=8001,
                        account_login="Example-Org",
                        account_type=github_app.AccountType.ORGANIZATION,
                        repository_selection=github_app.RepositorySelection.ALL,
                        contents_permission=github_app.PermissionLevel.READ,
                        issues_permission=github_app.PermissionLevel.WRITE,
                        pull_requests_permission=github_app.PermissionLevel.WRITE,
                    ),
                )
                github_app.set_repository_activation_policy(
                    connection,
                    installation_id=installation.id,
                    policy=github_app.RepositoryActivationPolicy.AUTOMATIC,
                    actor="operator:owner",
                    reason="approved organization-managed reviews",
                )
                access = github_app.enable_automatic_repository(
                    connection,
                    provider_installation_id=7001,
                    provider_repository_id=9001,
                    full_name="Example-Org/service",
                    profile_key="default-standard",
                    actor="github-app:review-delivery",
                    reason="verified exact repository access",
                    observation=github_app.observe_automatic_activation(
                        connection, provider_installation_id=7001, provider_repository_id=9001
                    ),
                )
                github_app.set_repository_activation_policy(
                    connection,
                    installation_id=installation.id,
                    policy=github_app.RepositoryActivationPolicy.EXPLICIT,
                    actor="operator:owner",
                    reason="returned to explicit repository approval",
                )
                disabled = github_app.disable_repository(
                    connection,
                    repository_id=access.repository_id,
                    actor="operator:owner",
                    reason="repository explicitly paused",
                )
                github_app.set_repository_activation_policy(
                    connection,
                    installation_id=installation.id,
                    policy=github_app.RepositoryActivationPolicy.AUTOMATIC,
                    actor="operator:owner",
                    reason="restored organization-managed reviews",
                )
                with self.assertRaises(
                    github_app.GitHubAppRepositoryUnauthorized
                ):
                    github_app.enable_automatic_repository(
                        connection,
                        provider_installation_id=7001,
                        provider_repository_id=9001,
                        full_name="Example-Org/service",
                        profile_key="default-standard",
                        actor="github-app:review-delivery",
                        reason="must not override an operator pause",
                        observation=github_app.observe_automatic_activation(
                            connection, provider_installation_id=7001, provider_repository_id=9001
                        ),
                    )

        self.assertFalse(disabled.enabled)
        self.assertEqual(disabled.trigger_mode, github_app.TriggerMode.MANUAL)

    def test_manual_disable_survives_provider_access_churn(self) -> None:
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                installation = github_app.sync_installation(
                    connection,
                    github_app.InstallationDefinition(
                        provider_installation_id=7001,
                        account_id=8001,
                        account_login="Example-Org",
                        account_type=github_app.AccountType.ORGANIZATION,
                        repository_selection=github_app.RepositorySelection.ALL,
                        contents_permission=github_app.PermissionLevel.READ,
                        issues_permission=github_app.PermissionLevel.WRITE,
                        pull_requests_permission=github_app.PermissionLevel.WRITE,
                    ),
                )
                github_app.set_repository_activation_policy(
                    connection,
                    installation_id=installation.id,
                    policy=github_app.RepositoryActivationPolicy.AUTOMATIC,
                    actor="operator:owner",
                    reason="approved organization-managed reviews",
                )
                access = github_app.enable_automatic_repository(
                    connection,
                    provider_installation_id=7001,
                    provider_repository_id=9001,
                    full_name="Example-Org/service",
                    profile_key="default-standard",
                    actor="github-app:review-delivery",
                    reason="verified exact repository access",
                    observation=github_app.observe_automatic_activation(
                        connection, provider_installation_id=7001, provider_repository_id=9001
                    ),
                )
                github_app.disable_repository(
                    connection,
                    repository_id=access.repository_id,
                    actor="operator:owner",
                    reason="repository explicitly paused",
                )
                github_app.set_installation_status(
                    connection,
                    installation_id=installation.id,
                    status=github_app.InstallationStatus.SUSPENDED,
                    actor="github-app:installation",
                    reason="installation suspended",
                )
                github_app.set_installation_status(
                    connection,
                    installation_id=installation.id,
                    status=github_app.InstallationStatus.ACTIVE,
                    actor="github-app:installation",
                    reason="installation restored",
                )
                with self.assertRaises(
                    github_app.GitHubAppRepositoryUnauthorized
                ):
                    github_app.enable_automatic_repository(
                        connection,
                        provider_installation_id=7001,
                        provider_repository_id=9001,
                        full_name="Example-Org/service",
                        profile_key="default-standard",
                        actor="github-app:review-delivery",
                        reason="must preserve the operator pause",
                        observation=github_app.observe_automatic_activation(
                            connection, provider_installation_id=7001, provider_repository_id=9001
                        ),
                    )
                github_app.remove_repository_access(
                    connection,
                    repository_id=access.repository_id,
                    actor="github-app:installation_repositories",
                    reason="repository removed from installation",
                )
                github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="Example-Org/service",
                    actor="github-app:installation_repositories",
                    reason="repository restored to installation",
                    trigger_mode=github_app.TriggerMode.AUTOMATIC,
                )
                with self.assertRaises(
                    github_app.GitHubAppRepositoryUnauthorized
                ):
                    github_app.enable_automatic_repository(
                        connection,
                        provider_installation_id=7001,
                        provider_repository_id=9001,
                        full_name="Example-Org/service",
                        profile_key="default-standard",
                        actor="github-app:review-delivery",
                        reason="must preserve the operator pause",
                        observation=github_app.observe_automatic_activation(
                            connection, provider_installation_id=7001, provider_repository_id=9001
                        ),
                    )

    def test_complete_inventory_reconciliation_is_atomic_safe_and_idempotent(
        self,
    ) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                retained = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                github_app.enable_repository(
                    connection,
                    repository_id=retained.repository_id,
                    profile_key="default-standard",
                    trigger_mode=github_app.TriggerMode.MANUAL,
                    actor="operator:ccimen",
                    reason="approve pilot",
                )
                missing = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9002,
                    full_name="CCimen/removed-repository",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )

        definition = self.definition()
        repositories = (
            github_app.InstallationRepositoryDefinition(
                provider_repository_id=9001,
                full_name="CCimen/review-agent-renamed",
            ),
            github_app.InstallationRepositoryDefinition(
                provider_repository_id=9003,
                full_name="CCimen/new-repository",
            ),
        )
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                result = github_app.reconcile_selected_installation(
                    connection,
                    observation=github_app.observe_installation(connection, 7001, inventory=True),
                    definition=definition,
                    status=github_app.InstallationStatus.ACTIVE,
                    repositories=repositories,
                    actor="operator:ccimen",
                    reason="repair selected installation inventory",
                )
                retained_after = github_app.get_repository_access_by_provider_id(
                    connection, 9001
                )
                removed_after = github_app.get_repository_access(
                    connection, missing.repository_id
                )
                new_after = github_app.get_repository_access_by_provider_id(
                    connection, 9003
                )
                first_events = access_events(connection, installation.id)
                repeated = github_app.reconcile_selected_installation(
                    connection,
                    observation=github_app.observe_installation(connection, 7001, inventory=True),
                    definition=definition,
                    status=github_app.InstallationStatus.ACTIVE,
                    repositories=repositories,
                    actor="operator:ccimen",
                    reason="repair selected installation inventory",
                )
                repeated_events = access_events(connection, installation.id)

        self.assertEqual(result.repositories_seen, 2)
        self.assertEqual(result.repositories_removed, 1)
        self.assertEqual(result.repositories_enabled, 1)
        self.assertEqual(repeated.repositories_removed, 0)
        self.assertEqual(retained_after.full_name, "CCimen/review-agent-renamed")
        self.assertTrue(retained_after.enabled)
        self.assertEqual(
            removed_after.access_state, github_app.RepositoryAccess.REMOVED
        )
        self.assertFalse(new_after.enabled)
        self.assertEqual(new_after.trigger_mode, github_app.TriggerMode.AUTOMATIC)
        self.assertIn((removed_after.repository_id, "removed", False), first_events)
        self.assertIn((new_after.repository_id, "granted", False), first_events)
        self.assertEqual(first_events, repeated_events)

    def test_inventory_reconciliation_rejects_another_installation_owner(
        self,
    ) -> None:
        original = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                replacement = github_app.sync_installation(
                    connection,
                    github_app.InstallationDefinition(
                        provider_installation_id=7002,
                        account_id=8001,
                        account_login="CCimen",
                        account_type=github_app.AccountType.USER,
                        repository_selection=github_app.RepositorySelection.SELECTED,
                        contents_permission=github_app.PermissionLevel.READ,
                        issues_permission=github_app.PermissionLevel.WRITE,
                        pull_requests_permission=github_app.PermissionLevel.WRITE,
                    ),
                )
                replacement_access = github_app.grant_repository_access(
                    connection,
                    installation_id=replacement.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="replacement installation",
                )

        with psycopg.connect(DSN) as connection:
            with self.assertRaisesRegex(
                github_app.GitHubAppStateError, "another installation"
            ):
                with connection.transaction():
                    github_app.reconcile_selected_installation(
                        connection,
                        observation=github_app.observe_installation(connection, 7001, inventory=True),
                        definition=github_app.InstallationDefinition(
                            provider_installation_id=7001,
                            account_id=8001,
                            account_login="CCimen",
                            account_type=github_app.AccountType.USER,
                            repository_selection=(
                                github_app.RepositorySelection.SELECTED
                            ),
                            contents_permission=github_app.PermissionLevel.READ,
                            issues_permission=github_app.PermissionLevel.WRITE,
                            pull_requests_permission=github_app.PermissionLevel.WRITE,
                        ),
                        status=github_app.InstallationStatus.ACTIVE,
                        repositories=(
                            github_app.InstallationRepositoryDefinition(
                                provider_repository_id=9001,
                                full_name="CCimen/review-agent",
                            ),
                        ),
                        actor="operator:ccimen",
                        reason="repair inventory",
                    )

        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                stored = github_app.get_repository_access(
                    connection, replacement_access.repository_id
                )

        self.assertNotEqual(original.id, replacement.id)
        self.assertEqual(stored.installation_id, replacement.id)

    def test_review_read_authorization_requires_current_enabled_access(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                with self.assertRaises(github_app.GitHubAppRepositoryUnauthorized):
                    github_app.authorize_review_read(connection, 9001)
                github_app.enable_repository(
                    connection,
                    repository_id=access.repository_id,
                    profile_key="default-standard",
                    trigger_mode=github_app.TriggerMode.MANUAL,
                    actor="operator:ccimen",
                    reason="approve pilot",
                )
                with self.assertRaises(github_app.GitHubAppRepositoryUnauthorized):
                    github_app.authorize_review_read(
                        connection,
                        9001,
                        profile_key="other-profile",
                    )
                authorization = github_app.authorize_review_read(
                    connection,
                    9001,
                    profile_key="default-standard",
                )
                github_app.disable_repository(
                    connection,
                    repository_id=access.repository_id,
                    actor="operator:ccimen",
                    reason="pause reviews",
                )
                with self.assertRaises(github_app.GitHubAppRepositoryUnauthorized):
                    github_app.authorize_review_read(connection, 9001)

        self.assertEqual(authorization.repository_id, access.repository_id)
        self.assertEqual(authorization.provider_repository_id, 9001)
        self.assertEqual(authorization.provider_installation_id, 7001)

    def test_review_publication_requires_current_write_permissions(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                github_app.enable_repository(
                    connection,
                    repository_id=access.repository_id,
                    profile_key="default-standard",
                    trigger_mode=github_app.TriggerMode.MANUAL,
                    actor="operator:ccimen",
                    reason="approve pilot",
                )
                authorization = github_app.authorize_review_publication(
                    connection, 9001, profile_key="default-standard"
                )
                github_app.sync_installation(
                    connection,
                    github_app.InstallationDefinition(
                        provider_installation_id=7001,
                        account_id=8001,
                        account_login="CCimen",
                        account_type=github_app.AccountType.USER,
                        repository_selection=github_app.RepositorySelection.SELECTED,
                        contents_permission=github_app.PermissionLevel.READ,
                        issues_permission=github_app.PermissionLevel.READ,
                        pull_requests_permission=github_app.PermissionLevel.READ,
                    ),
                )
                with self.assertRaisesRegex(github_app.GitHubAppStateError, "permissions"):
                    github_app.enable_repository(
                        connection, repository_id=access.repository_id, profile_key="new",
                        trigger_mode=github_app.TriggerMode.MANUAL, actor="admin", reason="enable",
                    )
                with self.assertRaises(
                    github_app.GitHubAppRepositoryUnauthorized
                ):
                    github_app.authorize_review_publication(connection, 9001)

        self.assertEqual(authorization.repository_id, access.repository_id)
        self.assertEqual(authorization.provider_installation_id, 7001)

    def test_final_review_authorization_locks_exact_installation_and_profile(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                github_app.enable_repository(
                    connection,
                    repository_id=access.repository_id,
                    profile_key="default-standard",
                    trigger_mode=github_app.TriggerMode.MANUAL,
                    actor="operator:ccimen",
                    reason="approve pilot",
                )
                authorized = github_app.authorize_review_admission(
                    connection,
                    provider_repository_id=9001,
                    provider_installation_id=7001,
                    profile_key="default-standard",
                )
                with self.assertRaises(
                    github_app.GitHubAppRepositoryUnauthorized
                ):
                    github_app.authorize_review_admission(
                        connection,
                        provider_repository_id=9001,
                        provider_installation_id=7001,
                        profile_key="other-profile",
                    )

        self.assertEqual(authorized.repository_id, access.repository_id)
        self.assertEqual(authorized.full_name, "CCimen/review-agent")

    def test_stale_repository_removal_cannot_fence_new_installation(self) -> None:
        original = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                first = github_app.grant_repository_access(
                    connection,
                    installation_id=original.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="first installation",
                )
                replacement = github_app.sync_installation(
                    connection,
                    github_app.InstallationDefinition(
                        provider_installation_id=7002,
                        account_id=8001,
                        account_login="CCimen",
                        account_type=github_app.AccountType.USER,
                        repository_selection=github_app.RepositorySelection.SELECTED,
                        contents_permission=github_app.PermissionLevel.READ,
                        issues_permission=github_app.PermissionLevel.WRITE,
                        pull_requests_permission=github_app.PermissionLevel.WRITE,
                    ),
                )
                current = github_app.grant_repository_access(
                    connection,
                    installation_id=replacement.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="replacement installation",
                )
                stale = github_app.remove_repository_access_for_installation(
                    connection,
                    provider_repository_id=9001,
                    expected_provider_installation_id=7001,
                    actor="github-app:installation_repositories",
                    reason="late removal",
                )
                stored = github_app.get_repository_access(
                    connection, current.repository_id
                )
                stale_add = github_app.grant_repository_access(
                    connection,
                    installation_id=original.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="late addition",
                )

        self.assertEqual(first.repository_id, current.repository_id)
        self.assertIsNone(stale)
        self.assertEqual(stored.installation_id, replacement.id)
        self.assertEqual(stored.access_state, github_app.RepositoryAccess.AVAILABLE)
        self.assertEqual(stale_add.installation_id, replacement.id)

    def test_suspension_fences_an_enabled_repository_until_reenabled(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                enabled = github_app.enable_repository(
                    connection,
                    repository_id=access.repository_id,
                    profile_key="default-standard",
                    trigger_mode=github_app.TriggerMode.MANUAL,
                    actor="operator:ccimen",
                    reason="approve personal-account pilot",
                )
                suspended = github_app.set_installation_status(
                    connection,
                    installation_id=installation.id,
                    status=github_app.InstallationStatus.SUSPENDED,
                    actor="github-app:installation",
                    reason="installation suspended by GitHub",
                )
                fenced = github_app.get_repository_access(
                    connection, enabled.repository_id
                )
                with self.assertRaisesRegex(
                    github_app.GitHubAppStateError,
                    "repository access is not available",
                ):
                    github_app.enable_repository(
                        connection,
                        repository_id=enabled.repository_id,
                        profile_key="default-standard",
                        trigger_mode=github_app.TriggerMode.MANUAL,
                        actor="operator:ccimen",
                        reason="must remain fenced",
                    )

        self.assertEqual(suspended.status, github_app.InstallationStatus.SUSPENDED)
        self.assertEqual(
            fenced.access_state, github_app.RepositoryAccess.INSTALLATION_SUSPENDED
        )
        self.assertFalse(fenced.enabled)
        self.assertIsNotNone(fenced.disabled_at)

        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                github_app.set_installation_status(
                    connection,
                    installation_id=installation.id,
                    status=github_app.InstallationStatus.ACTIVE,
                    actor="github-app:installation",
                    reason="installation unsuspended by GitHub",
                )
                restored = github_app.get_repository_access(
                    connection, enabled.repository_id
                )
                transitions = connection.execute(
                    """SELECT previous_status, status
                       FROM review_agent.github_app_installation_events
                       WHERE installation_id = %s ORDER BY recorded_at, id""",
                    (installation.id,),
                ).fetchall()

        self.assertEqual(restored.access_state, github_app.RepositoryAccess.AVAILABLE)
        self.assertFalse(restored.enabled)
        self.assertEqual(
            transitions, [("active", "suspended"), ("suspended", "active")]
        )

    def test_enabled_repository_can_be_disabled_and_reenabled(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                github_app.enable_repository(
                    connection,
                    repository_id=access.repository_id,
                    profile_key="default-standard",
                    trigger_mode=github_app.TriggerMode.MANUAL,
                    actor="operator:ccimen",
                    reason="approve pilot",
                )
                disabled = github_app.disable_repository(
                    connection,
                    repository_id=access.repository_id,
                    actor="operator:ccimen",
                    reason="pause reviews",
                )
                repeated = github_app.disable_repository(
                    connection,
                    repository_id=access.repository_id,
                    actor="operator:ccimen",
                    reason="redelivered operator request",
                )
                reenabled = github_app.enable_repository(
                    connection,
                    repository_id=access.repository_id,
                    profile_key="default-standard",
                    trigger_mode=github_app.TriggerMode.MANUAL,
                    actor="operator:ccimen",
                    reason="resume reviews",
                )
                events = access_events(connection, installation.id)

        self.assertFalse(disabled.enabled)
        self.assertIsNotNone(disabled.disabled_at)
        self.assertEqual(repeated, disabled)
        self.assertTrue(reenabled.enabled)
        self.assertIsNone(reenabled.disabled_at)
        self.assertEqual(
            events,
            [
                (access.repository_id, "granted", False),
                (access.repository_id, "enabled", True),
                (access.repository_id, "disabled", False),
                (access.repository_id, "enabled", True),
            ],
        )

    def test_unavailable_repository_cannot_be_enabled(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                github_app.remove_repository_access(
                    connection,
                    repository_id=access.repository_id,
                    actor="github-app:installation_repositories",
                    reason="repository removed from App installation",
                )
                github_app.remove_repository_access(
                    connection,
                    repository_id=access.repository_id,
                    actor="github-app:installation_repositories",
                    reason="redelivered repository removal",
                )
                github_app.set_installation_status(
                    connection,
                    installation_id=installation.id,
                    status=github_app.InstallationStatus.SUSPENDED,
                    actor="github-app:installation",
                    reason="installation suspended",
                )
                github_app.set_installation_status(
                    connection,
                    installation_id=installation.id,
                    status=github_app.InstallationStatus.ACTIVE,
                    actor="github-app:installation",
                    reason="installation restored",
                )
                still_removed = github_app.get_repository_access(
                    connection, access.repository_id
                )
                events = access_events(connection, installation.id)
                with self.assertRaisesRegex(
                    github_app.GitHubAppStateError,
                    "repository access is not available",
                ):
                    github_app.enable_repository(
                        connection,
                        repository_id=access.repository_id,
                        profile_key="default-standard",
                        trigger_mode=github_app.TriggerMode.MANUAL,
                        actor="operator:ccimen",
                        reason="must fail closed",
                    )

        self.assertEqual(
            still_removed.access_state, github_app.RepositoryAccess.REMOVED
        )
        self.assertEqual(
            events,
            [
                (access.repository_id, "granted", False),
                (access.repository_id, "removed", False),
            ],
        )

    def test_deletion_preserves_when_installation_was_suspended(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                suspended = github_app.set_installation_status(
                    connection,
                    installation_id=installation.id,
                    status=github_app.InstallationStatus.SUSPENDED,
                    actor="github-app:installation",
                    reason="installation suspended",
                )
                deleted = github_app.set_installation_status(
                    connection,
                    installation_id=installation.id,
                    status=github_app.InstallationStatus.DELETED,
                    actor="github-app:installation",
                    reason="installation deleted",
                )

        self.assertIsNotNone(suspended.suspended_at)
        self.assertEqual(deleted.suspended_at, suspended.suspended_at)
        self.assertIsNotNone(deleted.deleted_at)

    def test_repository_rename_retains_access_by_provider_id(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                original = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                enabled = github_app.enable_repository(
                    connection,
                    repository_id=original.repository_id,
                    profile_key="default-standard",
                    trigger_mode=github_app.TriggerMode.MANUAL,
                    actor="operator:ccimen",
                    reason="approve pilot",
                )
                renamed = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent-renamed",
                    actor="github-app:repository",
                    reason="repository renamed",
                )

        self.assertEqual(renamed.repository_id, original.repository_id)
        self.assertEqual(renamed.full_name, "CCimen/review-agent-renamed")
        self.assertEqual(renamed.access_state, github_app.RepositoryAccess.AVAILABLE)
        self.assertTrue(renamed.enabled)
        self.assertEqual(renamed.enabled_at, enabled.enabled_at)

    def test_operator_inventory_lists_stable_installations_and_repositories(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                second = github_app.sync_installation(
                    connection,
                    github_app.InstallationDefinition(
                        provider_installation_id=7002,
                        account_id=8002,
                        account_login="Example-Org",
                        account_type=github_app.AccountType.ORGANIZATION,
                        repository_selection=github_app.RepositorySelection.SELECTED,
                        contents_permission=github_app.PermissionLevel.READ,
                        issues_permission=github_app.PermissionLevel.WRITE,
                        pull_requests_permission=github_app.PermissionLevel.WRITE,
                    ),
                )
                first_repository = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9002,
                    full_name="CCimen/zeta",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                second_repository = github_app.grant_repository_access(
                    connection,
                    installation_id=second.id,
                    provider_repository_id=9001,
                    full_name="Example-Org/alpha",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )
                installations = github_app.list_installations(
                    connection,
                    limit=100,
                )
                repositories = github_app.list_repository_access(
                    connection,
                    limit=100,
                )
                first_page = github_app.list_repository_access(
                    connection,
                    limit=1,
                )
                second_page = github_app.list_repository_access(
                    connection,
                    limit=1,
                    after_provider_repository_id=9001,
                )
                health = github_app.access_health(
                    connection,
                    profile_key="default-standard",
                )
                by_name = github_app.get_repository_access_by_full_name(
                    connection, "example-org/ALPHA"
                )

        self.assertEqual(
            tuple(item.provider_installation_id for item in installations),
            (7001, 7002),
        )
        self.assertEqual(
            tuple(item.provider_repository_id for item in repositories),
            (9001, 9002),
        )
        self.assertEqual(repositories, (second_repository, first_repository))
        self.assertEqual(first_page, (second_repository,))
        self.assertEqual(second_page, (first_repository,))
        self.assertEqual(
            health,
            github_app.GitHubAppAccessHealth(
                active_installations=2,
                automatic_installations=0,
                invalid_active_installations=0,
                repositories=2,
                enabled_repositories=0,
            ),
        )
        self.assertEqual(by_name, second_repository)

    def test_concurrent_suspend_cannot_overwrite_terminal_deletion(self) -> None:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )

        def suspend() -> github_app.GitHubAppInstallation:
            with psycopg.connect(
                DSN, application_name="github-app-transition-race"
            ) as connection:
                with connection.transaction():
                    return github_app.set_installation_status(
                        connection,
                        installation_id=installation.id,
                        status=github_app.InstallationStatus.SUSPENDED,
                        actor="github-app:installation",
                        reason="concurrent stale suspension",
                    )

        with ThreadPoolExecutor(max_workers=1) as executor:
            with psycopg.connect(DSN) as delete_connection:
                with delete_connection.transaction():
                    delete_connection.execute(
                        """
                        SELECT id
                        FROM review_agent.github_app_installations
                        WHERE id = %s
                        FOR UPDATE
                        """,
                        (installation.id,),
                    )
                    future = executor.submit(suspend)
                    deadline = time.monotonic() + 5
                    with psycopg.connect(DSN, autocommit=True) as observer:
                        while time.monotonic() < deadline:
                            waiting = observer.execute(
                                """
                                SELECT wait_event_type = 'Lock'
                                FROM pg_stat_activity
                                WHERE application_name = 'github-app-transition-race'
                                """
                            ).fetchone()
                            if waiting == (True,):
                                break
                            time.sleep(0.02)
                        else:
                            self.fail("concurrent transition did not wait on the lock")
                    deleted = github_app.set_installation_status(
                        delete_connection,
                        installation_id=installation.id,
                        status=github_app.InstallationStatus.DELETED,
                        actor="github-app:installation",
                        reason="installation deleted",
                    )

            self.assertEqual(deleted.status, github_app.InstallationStatus.DELETED)
            with self.assertRaisesRegex(
                github_app.GitHubAppStateError,
                "deleted installation cannot transition",
            ):
                future.result(timeout=5)

        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                stored = github_app.get_installation(connection, installation.id)
                fenced = github_app.get_repository_access(
                    connection, access.repository_id
                )
        self.assertEqual(stored.status, github_app.InstallationStatus.DELETED)
        self.assertEqual(
            fenced.access_state, github_app.RepositoryAccess.INSTALLATION_DELETED
        )

    @contextmanager
    def _waiting_enable(
        self, *, check_revision: bool
    ) -> Iterator[
        tuple[psycopg.Connection, github_app.RepositoryAccessState, Future[github_app.RepositoryAccessState]]
    ]:
        installation = self.installation()
        with psycopg.connect(DSN) as connection:
            with connection.transaction():
                access = github_app.grant_repository_access(
                    connection,
                    installation_id=installation.id,
                    provider_repository_id=9001,
                    full_name="CCimen/review-agent",
                    actor="github-app:installation_repositories",
                    reason="repository selected",
                )

        with psycopg.connect(DSN) as holder, holder.transaction():
            holder.execute(
                """SELECT repository_id FROM review_agent.github_app_repository_access
                   WHERE repository_id = %s FOR UPDATE""",
                (access.repository_id,),
            )
            waiter = self.enterContext(psycopg.connect(DSN))
            waiter_pid = waiter.info.backend_pid

            def enable() -> github_app.RepositoryAccessState:
                with waiter.transaction():
                    return github_app.enable_repository(
                        waiter,
                        repository_id=access.repository_id,
                        expected_revision=access.revision if check_revision else None,
                        profile_key="default-standard",
                        trigger_mode=github_app.TriggerMode.MANUAL,
                        actor="operator:ccimen",
                        reason="concurrent enable",
                    )

            executor = self.enterContext(ThreadPoolExecutor(max_workers=1))
            future = executor.submit(enable)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if holder.execute(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                    (waiter_pid,),
                ).fetchone() == (True,):
                    break
                time.sleep(0.02)
            else:
                self.fail("concurrent enable did not wait on the lock")
            yield holder, access, future

    def test_concurrent_enable_fails_cleanly_after_repository_removal(self) -> None:
        with self._waiting_enable(check_revision=False) as (holder, access, future):
            github_app.remove_repository_access(
                holder,
                repository_id=access.repository_id,
                actor="github-app:installation_repositories",
                reason="repository removed",
            )

        with self.assertRaisesRegex(
            github_app.GitHubAppStateError,
            "repository access is not available",
        ):
            future.result(timeout=5)

    def test_waiting_enable_rejects_revision_after_profile_change(self) -> None:
        with self._waiting_enable(check_revision=True) as (holder, access, future):
            github_app.enable_repository(
                holder,
                repository_id=access.repository_id,
                expected_revision=access.revision,
                profile_key="other-profile",
                trigger_mode=github_app.TriggerMode.MANUAL,
                actor="operator:other",
                reason="enable a different profile",
            )

        with self.assertRaises(github_app.RepositoryAccessChanged):
            future.result(timeout=5)
        with psycopg.connect(DSN) as connection, connection.transaction():
            stored = github_app.get_repository_access(connection, access.repository_id)
        self.assertEqual(stored.profile_key, "other-profile")


if __name__ == "__main__":
    unittest.main()
