from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import psycopg


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = ROOT / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.domain.review import ReviewPurpose, ReviewStatus  # noqa: E402
from review_agent.postgres import github_app, review_runs  # noqa: E402
from review_agent.postgres.migrations import runner  # noqa: E402
from review_agent.review import runs  # noqa: E402


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")
MIGRATIONS = (
    ROOT / "src" / "review_agent" / "postgres" / "migrations"
)
SHIPPED = runner.discover_migrations()
LATEST = SHIPPED[-1].version


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class PostgreSQLMigrationRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")

    def test_applies_once_and_records_the_exact_source_checksum(self) -> None:
        with psycopg.connect(DSN) as connection:
            self.assertEqual(
                runner.apply_migrations(connection),
                tuple(migration.version for migration in SHIPPED),
            )
            self.assertEqual(runner.apply_migrations(connection), ())
            rows = connection.execute(
                """
                SELECT version, name, checksum, applied_at IS NOT NULL
                FROM review_agent.schema_migrations
                ORDER BY version
                """
            ).fetchall()
            tables = connection.execute(
                "SELECT to_regclass('review_agent.repositories')::text, "
                "to_regclass('review_agent.review_jobs')::text, "
                "to_regclass('review_agent.github_app_installations')::text, "
                "to_regclass('review_agent.github_app_installation_events')::text, "
                "to_regclass('review_agent.github_app_repository_access')::text, "
                "to_regclass('review_agent.github_app_repository_access_events')::text, "
                "to_regclass('review_agent.github_webhook_deliveries')::text, "
                "to_regclass('review_agent.review_decision_snapshots')::text, "
                "to_regclass('review_agent.intentional_design_evidence')::text, "
                "to_regclass('review_agent.review_quality_feedback_triage')::text, "
                "to_regclass('review_agent.coach_intervention_outcomes')::text, "
                "to_regclass('review_agent.review_guidance_snapshots')::text"
            ).fetchone()

        self.assertEqual(
            rows,
            [
                (
                    migration.version,
                    migration.name,
                    hashlib.sha256(migration.sql).hexdigest(),
                    True,
                )
                for migration in SHIPPED
            ],
        )
        self.assertEqual(
            tables,
            (
                "review_agent.repositories",
                "review_agent.review_jobs",
                "review_agent.github_app_installations",
                "review_agent.github_app_installation_events",
                "review_agent.github_app_repository_access",
                "review_agent.github_app_repository_access_events",
                "review_agent.github_webhook_deliveries",
                "review_agent.review_decision_snapshots",
                "review_agent.intentional_design_evidence",
                "review_agent.review_quality_feedback_triage",
                "review_agent.coach_intervention_outcomes",
                "review_agent.review_guidance_snapshots",
            ),
        )

    def test_activation_migration_preserves_only_explicit_repository_denials(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp:
            previous = Path(temp)
            for source in sorted(MIGRATIONS.glob("*.sql")):
                if int(source.name[:3]) < 14:
                    shutil.copy2(source, previous / source.name)

            with psycopg.connect(DSN) as connection:
                self.assertEqual(
                    runner.apply_migrations(connection, directory=previous),
                    tuple(range(1, 14)),
                )
                installation_id = connection.execute(
                    """
                    INSERT INTO review_agent.github_app_installations (
                        provider_installation_id, account_id, account_login,
                        account_type, repository_selection, status,
                        contents_permission, issues_permission,
                        pull_requests_permission, created_at, updated_at
                    ) VALUES (
                        7001, 8001, 'Example-Org', 'organization', 'selected',
                        'active', 'read', 'write', 'write',
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    RETURNING id
                    """
                ).fetchone()[0]
                repository_rows = connection.execute(
                    """
                    INSERT INTO review_agent.repositories (
                        provider, provider_repository_id, owner, name, full_name,
                        created_at, updated_at
                    ) VALUES
                        ('github', 9001, 'Example-Org', 'untouched',
                         'Example-Org/untouched', CURRENT_TIMESTAMP,
                         CURRENT_TIMESTAMP),
                        ('github', 9002, 'Example-Org', 'paused',
                         'Example-Org/paused', CURRENT_TIMESTAMP,
                         CURRENT_TIMESTAMP)
                    RETURNING id, provider_repository_id
                    """
                ).fetchall()
                repository_ids = {
                    provider_id: repository_id
                    for repository_id, provider_id in repository_rows
                }
                for provider_id, repository_id in repository_ids.items():
                    connection.execute(
                        """
                        INSERT INTO review_agent.github_app_repository_access (
                            repository_id, installation_id, access_state, enabled,
                            trigger_mode, profile_key, enabled_at, disabled_at,
                            updated_by, update_reason, updated_at
                        ) VALUES (
                            %s, %s, 'available', false, 'manual', NULL, NULL,
                            %s, 'github-app:installation_repositories',
                            'repository selected', CURRENT_TIMESTAMP
                        )
                        """,
                        (
                            repository_id,
                            installation_id,
                            (
                                None
                                if provider_id == 9001
                                else connection.execute(
                                    "SELECT CURRENT_TIMESTAMP"
                                ).fetchone()[0]
                            ),
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO review_agent.github_app_repository_access_events (
                            repository_id, installation_id, event_kind,
                            access_state, enabled, trigger_mode, profile_key,
                            actor, reason, recorded_at
                        ) VALUES (
                            %s, %s, 'granted', 'available', false, 'manual',
                            NULL, 'github-app:installation_repositories',
                            'repository selected', CURRENT_TIMESTAMP
                        )
                        """,
                        (repository_id, installation_id),
                    )
                paused_id = repository_ids[9002]
                connection.execute(
                    """
                    INSERT INTO review_agent.github_app_repository_access_events (
                        repository_id, installation_id, event_kind, access_state,
                        enabled, trigger_mode, profile_key, actor, reason,
                        recorded_at
                    ) VALUES
                        (%s, %s, 'enabled', 'available', true, 'manual',
                         'default-standard', 'operator:owner',
                         'repository approved', CURRENT_TIMESTAMP),
                        (%s, %s, 'disabled', 'available', false, 'manual',
                         'default-standard', 'operator:owner',
                         'repository paused', CURRENT_TIMESTAMP)
                    """,
                    (paused_id, installation_id, paused_id, installation_id),
                )

            with psycopg.connect(DSN) as connection:
                self.assertEqual(
                    runner.apply_migrations(connection),
                    tuple(range(14, LATEST + 1)),
                )
                classified = connection.execute(
                    """
                    SELECT repository.provider_repository_id,
                           access.automatic_activation_blocked
                    FROM review_agent.github_app_repository_access AS access
                    JOIN review_agent.repositories AS repository
                      ON repository.id = access.repository_id
                    ORDER BY repository.provider_repository_id
                    """
                ).fetchall()
                installation = github_app.get_installation_by_provider_id(
                    connection, 7001
                )
                github_app.set_repository_activation_policy(
                    connection,
                    installation_id=installation.id,
                    policy=github_app.RepositoryActivationPolicy.AUTOMATIC,
                    actor="operator:owner",
                    reason="approved organization-managed reviews",
                )
                activated = github_app.enable_automatic_repository(
                    connection,
                    provider_installation_id=7001,
                    provider_repository_id=9001,
                    full_name="Example-Org/untouched",
                    profile_key="default-standard",
                    actor="github-app:review-delivery",
                    reason="verified exact repository access",
                    observation=github_app.observe_automatic_activation(
                        connection, provider_installation_id=7001, provider_repository_id=9001
                    ),
                )
                with self.assertRaises(github_app.GitHubAppRepositoryUnauthorized):
                    github_app.enable_automatic_repository(
                        connection,
                        provider_installation_id=7001,
                        provider_repository_id=9002,
                        full_name="Example-Org/paused",
                        profile_key="default-standard",
                        actor="github-app:review-delivery",
                        reason="must preserve the operator pause",
                        observation=github_app.observe_automatic_activation(
                            connection, provider_installation_id=7001, provider_repository_id=9002
                        ),
                    )

        self.assertEqual(classified, [(9001, False), (9002, True)])
        self.assertTrue(activated.enabled)
        self.assertEqual(activated.trigger_mode, github_app.TriggerMode.AUTOMATIC)

    def test_purpose_migration_preserves_existing_code_records(self) -> None:
        purpose_tables = ("review_subjects", "review_runs", "finding_identities", "finding_occurrences", "publications")
        tables = (*purpose_tables, "finding_decisions", "pull_request_finding_references")
        with tempfile.TemporaryDirectory() as temp:
            previous = Path(temp)
            for source in MIGRATIONS.glob("*.sql"):
                if int(source.name[:3]) < 29:
                    shutil.copy2(source, previous / source.name)
            with psycopg.connect(DSN) as connection:
                runner.apply_migrations(connection, directory=previous)
                connection.execute("""
                    INSERT INTO review_agent.repositories (
                        provider, provider_repository_id, owner, name, full_name,
                        created_at, updated_at
                    ) VALUES ('github', 912, 'team', 'service', 'team/service', now(), now());
                    INSERT INTO review_agent.pull_requests (repository_id, number, created_at)
                    VALUES (1, 41, now());
                    INSERT INTO review_agent.review_subjects (
                        pull_request_id, base_sha, head_sha, policy_revision,
                        resolved_config_schema_version, resolved_config, resolved_config_hash, created_at
                    ) VALUES (1, repeat('b',40), repeat('a',40), 'profile@1', 1,
                              '{"profile":"default-standard"}', repeat('c',64), now());
                    INSERT INTO review_agent.review_runs (
                        pull_request_id, review_subject_id, request_key, status, phase,
                        started_at, last_heartbeat_at, completed_at, findings_count
                    ) VALUES (1, 1, 'existing:review', 'completed', 'posted', now(), now(), now(), 1);
                    INSERT INTO review_agent.review_runs (
                        pull_request_id, review_subject_id, request_key, status, phase,
                        started_at, last_heartbeat_at, completed_at, failure_code,
                        failure_status_comment_id, failure_status_posted_at,
                        failure_status_delivery_status, failure_status_delivery_completed_at
                    ) VALUES (1, 1, 'existing:failure', 'failed', 'failed', now(), now(), now(),
                              'review_failed', 8801, now(), 'posted', now());
                    INSERT INTO review_agent.finding_identities (
                        repository_id, fingerprint, rule_id, path, anchor, first_seen_at, last_seen_at
                    ) VALUES (1, repeat('f',64), 'correctness.rule', 'src/app.py', 'stable', now(), now());
                    INSERT INTO review_agent.finding_occurrences (
                        review_run_id, pull_request_id, repository_id, finding_id, line,
                        title, severity, category, publication_score, confidence, context_hash,
                        evidence, disproof_checks, impact, smallest_fix, observed_at
                    ) VALUES (1, 1, 1, 1, 12, 'State can be lost', 'High', 'correctness', 8, 0.95,
                              repeat('b',64), 'Lost update', 'Checked callers', 'Incomplete state',
                              'Persist atomically', now());
                    INSERT INTO review_agent.finding_decisions (
                        finding_id, finding_occurrence_id, decision, reason, actor,
                        context_hash, created_at, expires_at
                    ) VALUES (1, 1, 'accepted_risk', 'Reviewed tradeoff', 'maintainer',
                              repeat('b',64), now(), now() + interval '30 days');
                    INSERT INTO review_agent.pull_request_finding_references (
                        pull_request_id, repository_id, finding_id, local_reference, first_assigned_at
                    ) VALUES (1, 1, 1, 'F1', now());
                    INSERT INTO review_agent.publications (
                        pull_request_id, review_run_id, review_number, publication_key,
                        rendered_markdown, rendered_blocks_schema_version, rendered_blocks,
                        rendered_hash, status, generated_at, posting_started_at, posted_at,
                        delivery_completed_at
                    ) VALUES (1, 1, 1, 'sha256:' || repeat('d',64), 'Existing review', 1,
                              '[]', repeat('e',64), 'posted', now(), now(), now(), now());
                """)
                before = {
                    table: connection.execute(
                        psycopg.sql.SQL("SELECT to_jsonb(record) FROM review_agent.{} record ORDER BY id").format(
                            psycopg.sql.Identifier(table)
                        )
                    ).fetchall() for table in tables
                }
            with psycopg.connect(DSN) as connection:
                self.assertEqual(runner.apply_migrations(connection), tuple(range(29, LATEST + 1)))
                # Legacy publications start without a pending rewrite grant.
                for (publication,) in before["publications"]:
                    publication["supersession_token"] = None
                    publication["supersession_max_comment_bytes"] = None
                for table in tables:
                    rows = connection.execute(
                        psycopg.sql.SQL("SELECT to_jsonb(record) - 'purpose' - 'failure_detail', to_jsonb(record)->>'purpose' FROM review_agent.{} record ORDER BY id").format(
                            psycopg.sql.Identifier(table)
                        )
                    ).fetchall()
                    self.assertEqual([(row[0],) for row in rows], before[table])
                    if table in purpose_tables:
                        self.assertTrue(all(row[1] == "code" for row in rows))
                self.assertEqual(connection.execute(
                    "SELECT finding_id, local_reference FROM review_agent.pull_request_finding_references"
                ).fetchall(), [(1, "F1")])
                with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                    with connection.transaction():
                        connection.execute("UPDATE review_agent.review_runs SET purpose = 'documentation' WHERE id = 1")
                with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                    with connection.transaction():
                        connection.execute("UPDATE review_agent.publications SET purpose = 'documentation' WHERE id = 1")

    def test_review_request_upgrade_preserves_promotions_after_receipt_pruning(self) -> None:
        request = runs.RunRequest(
            provider="github", provider_repository_id=912, repository="team/service",
            pr_number=41, base_sha="b" * 40, head_sha="a" * 40, policy_revision="profile@1",
            resolved_config_schema_version=1, resolved_config={"profile": "default-standard"},
            request_key="github:automatic:original", purpose=ReviewPurpose.DOCUMENTATION,
        )
        with tempfile.TemporaryDirectory() as temp, psycopg.connect(DSN) as connection:
            for migration in SHIPPED:
                if migration.name.endswith("_review_requests.sql"):
                    break
                shutil.copy2(MIGRATIONS / migration.name, temp)
            runner.apply_migrations(connection, directory=Path(temp))
            with connection.transaction():
                pull, subject = runs.ensure_review_scope(connection, request)
                run_id = connection.execute(
                    """INSERT INTO review_agent.review_runs (
                        pull_request_id, review_subject_id, request_key, purpose,
                        status, phase, started_at, last_heartbeat_at
                    ) VALUES (%s, %s, %s, 'documentation', 'running', 'accepted', now(), now())
                    RETURNING id""",
                    (pull, subject, request.request_key),
                ).fetchone()[0]
                connection.execute(
                    """INSERT INTO review_agent.documentation_admissions (
                        review_run_id, delivery_id, trigger_kind, trigger_json, policy_json,
                        promoted_delivery_id, promotion_json, promoted_at
                    ) VALUES (%s, 1, 'automatic', '{}', '{}', 2,
                              '{"event":"issue_comment","comment_id":6002}', now())""",
                    (run_id,),
                )
            runner.apply_migrations(connection)
            key = "github:issue-comment:6002"
            with connection.transaction():
                self.assertEqual(
                    review_runs.find_request_config(connection, key), request.resolved_config
                )
                _, changed = runs.ensure_review_scope(connection, replace(request, head_sha="c" * 40))
                with self.assertRaises(review_runs.DuplicateReviewRequest):
                    review_runs.start_run(
                        connection, pull_request_id=pull, review_subject_id=changed, request_key=key
                    )
                self.assertEqual(review_runs.get_run(connection, run_id).status, ReviewStatus.RUNNING)

    def test_rejects_an_applied_migration_whose_source_changed(self) -> None:
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            target = directory / "001_initial.sql"
            shutil.copy2(MIGRATIONS / "001_initial.sql", target)
            target.write_text(
                target.read_text(encoding="utf-8") + "\n-- drift\n",
                encoding="utf-8",
            )
            with psycopg.connect(DSN) as connection:
                with self.assertRaisesRegex(
                    runner.MigrationError, "checksum mismatch for 001_initial.sql"
                ):
                    runner.apply_migrations(connection, directory=directory)

        with psycopg.connect(DSN) as connection:
            count = connection.execute(
                "SELECT count(*) FROM review_agent.schema_migrations"
            ).fetchone()
        self.assertEqual(count, (LATEST,))

    def test_previous_image_accepts_a_database_with_newer_migrations(self) -> None:
        with (
            tempfile.TemporaryDirectory() as current_temp,
            tempfile.TemporaryDirectory() as previous_temp,
        ):
            current = Path(current_temp)
            previous = Path(previous_temp)
            shutil.copy2(MIGRATIONS / "001_initial.sql", current / "001_initial.sql")
            shutil.copy2(MIGRATIONS / "001_initial.sql", previous / "001_initial.sql")
            (current / "002_newer.sql").write_text(
                "CREATE TABLE review_agent.newer_probe (id integer PRIMARY KEY);\n",
                encoding="utf-8",
            )

            with psycopg.connect(DSN) as connection:
                self.assertEqual(
                    runner.apply_migrations(connection, directory=current), (1, 2)
                )
            with psycopg.connect(DSN) as connection:
                self.assertEqual(
                    runner.apply_migrations(connection, directory=previous), ()
                )

    def test_rejects_a_connection_with_an_existing_transaction(self) -> None:
        with psycopg.connect(DSN) as connection:
            connection.execute("SELECT 1")
            with self.assertRaisesRegex(
                runner.MigrationError, "requires an idle PostgreSQL connection"
            ):
                runner.apply_migrations(connection)
            connection.rollback()

    def test_inspection_reports_a_concurrent_migration_holder(self) -> None:
        with psycopg.connect(DSN) as lock_holder:
            with lock_holder.transaction():
                lock_holder.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (runner._MIGRATION_LOCK_KEY,),
                )
                with psycopg.connect(DSN) as connection:
                    with self.assertRaisesRegex(
                        runner.MigrationError,
                        "PostgreSQL migrations are currently running",
                    ):
                        runner.inspect_migrations(connection)

    def test_failed_migration_rolls_back_ddl_and_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "001_base.sql").write_text(
                "CREATE TABLE review_agent.rollback_probe (id integer PRIMARY KEY);\n",
                encoding="utf-8",
            )
            (directory / "002_broken.sql").write_text(
                "CREATE TABLE review_agent.never_committed (id integer);\n"
                "SELECT review_agent.missing_function();\n",
                encoding="utf-8",
            )
            with psycopg.connect(DSN) as connection:
                with self.assertRaisesRegex(
                    runner.MigrationError, "failed to apply 002_broken.sql"
                ):
                    runner.apply_migrations(connection, directory=directory)

        with psycopg.connect(DSN) as connection:
            namespace = connection.execute(
                "SELECT to_regnamespace('review_agent')::text"
            ).fetchone()
        self.assertEqual(namespace, (None,))

    def test_concurrent_runners_serialize_and_apply_each_version_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "001_concurrent.sql").write_text(
                "SELECT pg_sleep(0.5);\n"
                "CREATE TABLE review_agent.concurrent_probe (id integer PRIMARY KEY);\n",
                encoding="utf-8",
            )

            ready = Barrier(2, timeout=10)

            def apply_once(_: int) -> tuple[int, ...]:
                with psycopg.connect(DSN) as connection:
                    connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                    ready.wait()
                    return runner.apply_migrations(connection, directory=directory)

            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(apply_once, range(2)))

        self.assertCountEqual(results, [(1,), ()])
        with psycopg.connect(DSN) as connection:
            ledger = connection.execute(
                "SELECT version, count(*) FROM review_agent.schema_migrations GROUP BY version"
            ).fetchall()
        self.assertEqual(ledger, [(1, 1)])
