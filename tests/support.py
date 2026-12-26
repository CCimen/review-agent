"""Database setup and seeding helpers for PostgreSQL tests.

Production code never imports this module.
"""

from __future__ import annotations

import unittest
from collections.abc import Sequence

import psycopg

from review_agent.domain.review import (
    DiffState,
    FileReadDefinition,
    ReviewRunId,
    resolve_changed_file,
    resolve_changed_file_count,
    resolve_diff_observation,
)
from review_agent.postgres import (
    coverage as postgres_coverage,
    github_app,
    review_runs as postgres_review_runs,
)
from review_agent.postgres.migrations import runner
from review_agent.postgres.runtime import PostgreSQLRuntime
from review_agent.review import runs as review_runs
from review_agent.settings import PostgresDatabaseUrl


def reset_postgres_schema(dsn: str) -> None:
    if not dsn:
        raise unittest.SkipTest("run through scripts/check_postgres_schema.sh")
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
    with psycopg.connect(dsn) as connection:
        runner.apply_migrations(connection)


def reset_postgres_runtime(case: unittest.TestCase, dsn: str) -> PostgreSQLRuntime:
    reset_postgres_schema(dsn)
    runtime = PostgreSQLRuntime(PostgresDatabaseUrl(dsn))
    runtime.open()
    case.addCleanup(runtime.close)
    return runtime


def installation_definition() -> github_app.InstallationDefinition:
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


def install_github_app(dsn: str) -> github_app.GitHubAppInstallation:
    with psycopg.connect(dsn) as connection, connection.transaction():
        return github_app.sync_installation(connection, installation_definition())


def start_review(
    runtime: PostgreSQLRuntime, request: review_runs.RunRequest
) -> postgres_review_runs.RunStart:
    """Start one exact review run without a durable job."""
    with runtime.transaction() as connection:
        pull_request_id, subject_id = review_runs.ensure_review_scope(
            connection, request
        )
        return review_runs.start_run_in_transaction(
            connection,
            pull_request_id=pull_request_id,
            review_subject_id=subject_id,
            request_key=request.request_key,
            trigger_comment_id=request.trigger_comment_id,
            trigger_user=request.trigger_user,
        )


def register_changed_files(
    runtime: PostgreSQLRuntime,
    *,
    run_id: ReviewRunId,
    files: Sequence[review_runs.RunChangedFile],
    changed_files_reported: int,
    registration_complete: bool,
) -> postgres_coverage.CoverageRegistration:
    """Register one changed-file batch for a run."""
    resolved = tuple(
        resolve_changed_file(
            path=item.path,
            change_status=item.change_status,
            previous_path=item.previous_path,
            domain=item.domain,
            review_mode=item.review_mode,
        )
        for item in files
    )
    with runtime.transaction() as connection:
        return postgres_coverage.insert_changed_files(
            connection,
            run_id=run_id,
            files=resolved,
            changed_files_reported=resolve_changed_file_count(changed_files_reported),
            registration_complete=registration_complete,
        )


def record_postgres_diff_observation(
    runtime: PostgreSQLRuntime,
    *,
    run_id: ReviewRunId,
    paths: Sequence[str],
    state: DiffState,
    unavailable_reason: str = "",
) -> int:
    """Record one diff outcome for registered paths."""
    observation = resolve_diff_observation(
        paths=paths, state=state, unavailable_reason=unavailable_reason
    )
    with runtime.transaction() as connection:
        return postgres_coverage.record_diff_observation(
            connection, run_id=run_id, observation=observation
        )


def record_file_reads(
    runtime: PostgreSQLRuntime,
    *,
    run_id: ReviewRunId,
    reads: Sequence[FileReadDefinition],
) -> postgres_coverage.FileReadBatch:
    """Record source ranges resolved with ``resolve_file_read``."""
    with runtime.transaction() as connection:
        return postgres_coverage.insert_file_reads(
            connection, run_id=run_id, reads=tuple(reads)
        )
