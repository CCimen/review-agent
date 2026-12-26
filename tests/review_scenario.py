from __future__ import annotations

import os
import unittest
from dataclasses import dataclass, replace
from functools import cached_property
from uuid import uuid4

import psycopg

from review_agent.domain.finding import FindingInput
from review_agent.domain.publication import (
    PublicationFindingInput,
    PublicationFindingOutcome,
    PublicationPartInput,
    PublicationPartType,
    resolve_publication_plan,
)
from review_agent.domain.review import JsonObject, ReviewPhase, ReviewPurpose
from review_agent.postgres import publications, registry, review_runs as postgres_review_runs
from review_agent.postgres.migrations import runner
from review_agent.postgres.runtime import PostgreSQLRuntime
from review_agent.review import (
    contract as review_contract,
    findings as review_findings,
    runs as review_runs,
)
from review_agent.settings import PostgresDatabaseUrl
from tests import support

TEST_REVIEW_CONTRACT = review_contract.ReviewContract(
    profile="team-standard",
    hermes_image="hermes@test",
    model_provider="openai-codex",
    model="gpt-test",
    reasoning_effort="high",
    plugin_result_max_chars=160_000,
    profile_bundle_sha256="1" * 64,
    managed_config_sha256="2" * 64,
    engine_bundle_sha256="3" * 64,
    sha256="4" * 64,
)


@dataclass(slots=True)
class ReviewScenario:
    runtime: PostgreSQLRuntime
    repository: str = "example-org/example-repository"
    provider_repository_id: int = 930
    head_sha: str = "a" * 40

    def register_repository(self) -> None:
        with self.runtime.transaction() as connection:
            registry.ensure_repository(
                connection,
                registry.RepositoryDefinition(
                    provider="github",
                    provider_repository_id=self.provider_repository_id,
                    full_name=self.repository,
                ),
            )

    @staticmethod
    def finding(**overrides: object) -> FindingInput:
        item = FindingInput(
            rule_id="correctness.boolean-default",
            category="correctness",
            path="src/flags.py",
            line=2,
            symbol="safe",
            anchor="safe default",
            title="Safe mode defaults to disabled",
            severity="High",
            publication_score=9,
            confidence=0.95,
            evidence="The changed default is false.",
            disproof_checks="Checked all callers.",
            impact="Requests can run without the expected guard.",
            smallest_fix="Restore the true default.",
            introduced_by_diff=True,
        )
        return replace(item, **overrides)

    def start(
        self,
        *,
        pr_number: int,
        request_suffix: str,
        head_sha: str | None = None,
        paths: tuple[str, ...] = ("src/flags.py",),
        policy_revision: str = "profile@1",
        resolved_config: JsonObject | None = None,
        purpose: ReviewPurpose = ReviewPurpose.CODE,
    ) -> postgres_review_runs.StartedRun:
        selected_head = head_sha or self.head_sha
        result = support.start_review(
            self.runtime,
            review_runs.RunRequest(
                provider="github",
                provider_repository_id=self.provider_repository_id,
                repository=self.repository,
                pr_number=pr_number,
                base_sha="b" * 40,
                head_sha=selected_head,
                policy_revision=policy_revision,
                resolved_config_schema_version=(
                    2 if resolved_config is not None else 1
                ),
                resolved_config=(
                    resolved_config
                    if resolved_config is not None
                    else {"profile": "default-standard"}
                ),
                request_key=f"github:issue-comment:{request_suffix}",
                purpose=purpose,
            ),
        )
        assert isinstance(result, postgres_review_runs.StartedRun)
        support.register_changed_files(
            self.runtime,
            run_id=result.run.id,
            files=tuple(
                review_runs.RunChangedFile(
                    path=path, change_status="modified"
                )
                for path in paths
            ),
            changed_files_reported=len(paths),
            registration_complete=True,
        )
        return result

    def record_finding(
        self,
        run: postgres_review_runs.StartedRun,
        *,
        findings: tuple[FindingInput, ...] | None = None,
        context_hash: str = "c" * 40,
        head_sha: str | None = None,
    ) -> review_findings.FindingBatch:
        selected = findings if findings is not None else (self.finding(),)
        return review_findings.record_run_findings(
            self.runtime,
            run_id=run.run.id,
            head_sha=head_sha or self.head_sha,
            findings=selected,
            changed_files=tuple(
                review_findings.ChangedFileContext(
                    path=path,
                    context_hash=context_hash,
                    context_hash_source="blob",
                )
                for path in dict.fromkeys(item.path for item in selected)
            ),
        )

    def prepare_publication(
        self,
        run: postgres_review_runs.StartedRun,
        batch: review_findings.FindingBatch,
        *,
        key_character: str,
    ) -> publications.StoredPublication:
        for phase in (
            ReviewPhase.FETCHING_PR,
            ReviewPhase.COLLECTING_DIFF,
            ReviewPhase.REVIEWING,
            ReviewPhase.RENDERING,
        ):
            with self.runtime.transaction() as connection:
                postgres_review_runs.advance_phase(connection, run.run.id, phase)
        publication_key = "sha256:" + (key_character * 64)
        plan = resolve_publication_plan(
            publication_key=publication_key,
            rendered_markdown="## Review\n\nExact persisted review.\n",
            rendered_blocks_schema_version=1,
            rendered_blocks=(
                {"kind": "header", "markdown": "## Review"},
                {"kind": "finding", "markdown": "Exact persisted review."},
            ),
            parts=(
                PublicationPartInput(
                    part_type=PublicationPartType.SUMMARY,
                    part_number=1,
                    payload_schema_version=1,
                    payload={
                        "body": (
                            "Exact persisted review.\n\n"
                            "<!-- review-agent:canonical publication="
                            + publication_key
                            + " part=1/1 -->"
                        )
                    },
                ),
            ),
            findings=tuple(
                PublicationFindingInput(
                    finding_id=int(item.finding_id),
                    source_finding_occurrence_id=int(item.occurrence_id),
                    source_review_run_id=int(batch.run_id),
                    local_reference=item.local_reference,
                    outcome=PublicationFindingOutcome.CURRENT,
                )
                for item in batch.items
            ),
        )
        with self.runtime.transaction() as connection:
            return publications.prepare_publication(
                connection, run_id=run.run.id, plan=plan
            )

    def publish_run(
        self,
        run: postgres_review_runs.StartedRun,
        batch: review_findings.FindingBatch,
        *,
        key_character: str,
    ) -> publications.StoredPublication:
        prepared = self.prepare_publication(run, batch, key_character=key_character)
        with self.runtime.transaction() as connection:
            claim = publications.claim_publication(connection, prepared.id)
        assert claim.publication.posting_started_at is not None
        with self.runtime.transaction() as connection:
            publications.acknowledge_part(
                connection,
                publication_id=prepared.id,
                part_type=PublicationPartType.SUMMARY,
                part_number=1,
                external_id=900 + int(run.run.id),
                posting_started_at=claim.publication.posting_started_at,
            )
            posted = publications.complete_publication(
                connection,
                publication_id=prepared.id,
                posting_started_at=claim.publication.posting_started_at,
            )
            postgres_review_runs.advance_phase(connection, run.run.id, ReviewPhase.PUBLISHING)
            postgres_review_runs.complete_run(
                connection, run.run.id, findings_count=len(batch.items)
            )
        return posted


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class ReportingTestCase(unittest.TestCase):
    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)
        self.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        self.runtime.open()
        self.addCleanup(self.runtime.close)
        self.reviews = ReviewScenario(self.runtime)

    @cached_property
    def admin_access(self):
        from review_agent.postgres.team_access import AccessRequest

        user_id = uuid4()
        with self.runtime.transaction() as connection:
            connection.execute(
                "INSERT INTO review_agent.admin_users (id, email, hashed_password, is_superuser, is_platform_owner) VALUES (%s, 'report-test@example.test', 'unused-test-password-hash', true, true)",
                (user_id,),
            )
        return AccessRequest(user_id)
