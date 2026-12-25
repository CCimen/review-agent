from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import sys
from typing import Any, cast
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from review_agent.github import webhook as github_webhook  # noqa: E402
from review_agent.review import (  # noqa: E402
    contract as review_contract,
    runs as review_runs,
)
from review_agent.github import app_auth, app_processor  # noqa: E402
from review_agent.github.app_auth import (  # noqa: E402
    InstallationToken,
    GitHubAppTokenService,
)
from review_agent.github.gateway import (  # noqa: E402
    GitHubGatewayProtocolError,
    GitHubGatewayRejected,
    GitHubGatewayRetryable,
    ReviewGitHubGateway,
)
from review_agent.github.gateway_client import (  # noqa: E402
    ReviewGitHubGatewayClient,
)
from review_agent.github.publication import GitHubIssueCommentGateway  # noqa: E402
from review_agent.postgres import (  # noqa: E402
    feedback as postgres_feedback,
    github_app,
    deployment_settings,
    review_runs as postgres_review_runs,
    jobs,
    registry,
    review_requesters,
    webhook_deliveries,
)
from review_agent.postgres.runtime import PostgreSQLRuntime  # noqa: E402
from review_agent.postgres.migrations import runner  # noqa: E402
from review_agent.deployment_settings import DeploymentSettings  # noqa: E402
from review_agent.settings import PostgresDatabaseUrl  # noqa: E402
from review_agent.github.client import (  # noqa: E402
    GitHubReadClient,
    GitHubReadError,
)


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")


class _Tokens:
    def __init__(self) -> None:
        self.token_requests: list[tuple[int, str]] = []
        self.invalidated_repository_ids: list[int] = []
        self.repository_verifications: list[tuple[int, int, str]] = []

    def token_for(
        self, provider_repository_id: int, *, purpose: str = "review_read"
    ) -> InstallationToken:
        self.token_requests.append((provider_repository_id, purpose))
        return InstallationToken(
            "installation-token",
            datetime.now(timezone.utc) + timedelta(hours=1),
        )

    def invalidate(
        self, provider_repository_id: int, *, purpose: str = "review_read"
    ) -> None:
        del purpose
        self.invalidated_repository_ids.append(provider_repository_id)

    def app_bot_login(self) -> str:
        return "review-agent[bot]"

    def app_identity(self) -> app_auth.GitHubAppIdentity:
        return app_auth.GitHubAppIdentity(17, "review-agent", "CCimen", (), ("issue_comment", "pull_request", "check_run"))

    def verify_installation_repository(
        self,
        provider_installation_id: int,
        provider_repository_id: int,
        expected_full_name: str,
    ) -> app_auth.VerifiedInstallationRepository:
        self.repository_verifications.append(
            (
                provider_installation_id,
                provider_repository_id,
                expected_full_name,
            )
        )
        return app_auth.VerifiedInstallationRepository(
            provider_repository_id=provider_repository_id,
            full_name=expected_full_name,
            token=InstallationToken(
                "metadata-token", datetime.now(timezone.utc) + timedelta(hours=1)
            ),
        )


class _FeedbackGitHub:
    def __init__(self) -> None:
        self.reactions: list[tuple[str, int, str]] = []
        self.comments: list[tuple[str, int, str]] = []

    def create_issue_comment_reaction(
        self, repository: str, comment_id: int, content: str
    ) -> bool:
        self.reactions.append((repository, comment_id, content))
        return True

    def list_issue_comments(
        self,
        repository: str,
        issue_number: int,
        *,
        max_pages: int = 3,
        newest_first: bool = False,
    ) -> list[object]:
        del repository, issue_number, max_pages, newest_first
        return []

    def create_issue_comment(
        self, repository: str, issue_number: int, body: str
    ) -> object:
        self.comments.append((repository, issue_number, body))
        return object()


class _GitHub(GitHubReadClient):
    def __init__(
        self,
        *,
        permission_user_id: int = 5001,
        permission_login: str = "ccimen",
        permission: str = "write",
        head_repository_id: int | None = 9001,
        before_pull: object | None = None,
        request_error: GitHubReadError | None = None,
    ) -> None:
        super().__init__("unused")
        self.permission_user_id = permission_user_id
        self.permission_login = permission_login
        self.permission = permission
        self.head_repository_id = head_repository_id
        self.before_pull = before_pull
        self.request_error = request_error
        self.endpoints: list[str] = []
        self.state = "open"
        self.draft = False
        self.base_sha = "b" * 40
        self.head_sha = "a" * 40
        self.number = 42

    def request_json(self, endpoint: str, *, max_bytes: int = 2_000_000) -> object:
        self.endpoints.append(endpoint)
        if self.request_error is not None:
            raise self.request_error
        if endpoint.endswith("/permission"):
            return {
                "permission": self.permission,
                "user": {
                    "id": self.permission_user_id,
                    "login": self.permission_login,
                },
            }
        if callable(self.before_pull):
            self.before_pull()
        head_repository = (
            None
            if self.head_repository_id is None
            else {"id": self.head_repository_id, "full_name": "CCimen/review-agent"}
        )
        return {
            "number": self.number,
            "state": self.state,
            "draft": self.draft,
            "base": {
                "sha": self.base_sha,
                "ref": "main",
                "repo": {"id": 9001, "full_name": "CCimen/review-agent"},
            },
            "head": {"sha": self.head_sha, "repo": head_repository},
        }


class _RejectedGateway:
    def authorize_review_delivery(self, **_values: object) -> object:
        raise GitHubGatewayRejected("delivery_lease_lost")


class _ProtocolFailureGateway:
    def authorize_review_delivery(self, **_values: object) -> object:
        raise GitHubGatewayProtocolError("invalid response")


class _FeedbackAuthorizationProtocolFailureGateway:
    def authorize_feedback_delivery(self, **_values: object) -> object:
        raise GitHubGatewayProtocolError("invalid response")


class _AcknowledgementFailureGateway:
    def __init__(self, delegate: ReviewGitHubGateway) -> None:
        self._delegate = delegate

    def authorize_review_delivery(self, **values: object) -> object:
        return self._delegate.authorize_review_delivery(**values)

    def acknowledge_review(self, **_values: object) -> bool:
        raise GitHubGatewayRetryable("github_unreachable")


class _FeedbackAcknowledgementProtocolFailureGateway:
    def __init__(self, delegate: ReviewGitHubGateway) -> None:
        self._delegate = delegate

    def authorize_feedback_delivery(self, **values: object) -> object:
        return self._delegate.authorize_feedback_delivery(**values)

    def acknowledge_feedback(self, **_values: object) -> bool:
        raise GitHubGatewayProtocolError("invalid response")


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class WebhookDeliveryProcessorTests(unittest.TestCase):
    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)
        self.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        self.runtime.open()
        self.addCleanup(self.runtime.close)
        self.tokens = _Tokens()
        self.feedback_github = _FeedbackGitHub()
        self.contract = review_contract.ReviewContract(
            profile="default-standard",
            hermes_image="hermes@sha256:" + "a" * 64,
            model_provider="openai-codex",
            model="gpt-test",
            reasoning_effort="high",
            plugin_result_max_chars=160_000,
            profile_bundle_sha256="1" * 64,
            managed_config_sha256="2" * 64,
            engine_bundle_sha256="3" * 64,
            sha256="4" * 64,
        )

        self.contract = review_contract.with_model_route(self.contract, provider="openai-codex", model="gpt-test", effort="high")

    def processor(
        self,
        github: _GitHub | None = None,
        gateway: object | None = None,
        *,
        acknowledgement_failure: bool = False,
        feedback_acknowledgement_protocol_failure: bool = False,
        capacity_retry_delay: timedelta = timedelta(0),
    ) -> app_processor.WebhookDeliveryProcessor:
        client = github or _GitHub()
        gateway_service = ReviewGitHubGateway(
            postgres=self.runtime,
            tokens=cast(GitHubAppTokenService, self.tokens),
            profile="default-standard",
            github_factory=lambda _: client,
            feedback_factory=lambda _: cast(
                GitHubIssueCommentGateway, self.feedback_github
            ),
        )
        selected_gateway: object = gateway if gateway is not None else gateway_service
        if acknowledgement_failure:
            selected_gateway = _AcknowledgementFailureGateway(gateway_service)
        if feedback_acknowledgement_protocol_failure:
            selected_gateway = _FeedbackAcknowledgementProtocolFailureGateway(
                gateway_service
            )
        return app_processor.WebhookDeliveryProcessor(
            postgres=self.runtime,
            gateway=cast(
                ReviewGitHubGatewayClient,
                selected_gateway,
            ),
            config=app_processor.WebhookDeliveryConfig(
                profile="default-standard",
                policy_revision="policy-v1",
                job_priority=0,
                job_max_attempts=3,
                active_job_limit=100,
                contract_environment={"REVIEW_AGENT_MODEL": "test-review-model"},
                retry_delay=timedelta(0),
                capacity_retry_delay=capacity_retry_delay,
            ),
        )

    def register(self, event: str, payload: object) -> int:
        normalized = github_webhook.normalize_event(event, payload)
        if normalized.event == "installation":
            category = webhook_deliveries.CommandCategory.INSTALLATION
        elif normalized.event == "installation_repositories":
            category = webhook_deliveries.CommandCategory.REPOSITORY_ACCESS
        elif normalized.command_kind is github_webhook.CommandKind.REVIEW:
            category = webhook_deliveries.CommandCategory.REVIEW
        elif normalized.command_kind in {
            github_webhook.CommandKind.FINDING_FEEDBACK,
            github_webhook.CommandKind.QUALITY_FEEDBACK,
            github_webhook.CommandKind.INVALID,
        }:
            category = webhook_deliveries.CommandCategory.FEEDBACK
        else:
            category = webhook_deliveries.CommandCategory.IGNORED
        with self.runtime.transaction() as connection:
            registered = webhook_deliveries.register_delivery(
                connection,
                definition=webhook_deliveries.DeliveryDefinition(
                    delivery_guid=str(uuid4()),
                    event=normalized.event,
                    action=normalized.action,
                    payload_sha256=hashlib.sha256(repr(payload).encode()).hexdigest(),
                    provider_installation_id=normalized.provider_installation_id,
                    provider_repository_id=normalized.provider_repository_id,
                    repository_full_name=normalized.repository,
                    command_category=category,
                    normalized_schema_version=normalized.schema_version,
                    normalized_payload=normalized.normalized,
                ),
                max_attempts=3,
            )
        return registered.delivery.id

    @staticmethod
    def installation_payload(*, selection: str = "selected") -> dict[str, object]:
        payload: dict[str, object] = {
            "action": "created",
            "installation": {
                "id": 7001,
                "account": {"id": 8001, "login": "CCimen", "type": "User"},
                "repository_selection": selection,
                "permissions": {
                    "contents": "read",
                    "issues": "write",
                    "pull_requests": "write",
                },
            },
        }
        if selection == "selected":
            payload["repositories"] = [{"id": 9001, "full_name": "CCimen/review-agent"}]
        return payload

    @staticmethod
    def review_payload() -> dict[str, object]:
        return {
            "action": "created",
            "installation": {
                "id": 7001,
                "repository_selection": "selected",
            },
            "repository": {"id": 9001, "full_name": "CCimen/review-agent"},
            "issue": {"number": 42, "pull_request": {"url": "pr"}},
            "comment": {
                "id": 6001,
                "body": "/review",
                "author_association": "MEMBER",
            },
            "sender": {"id": 5001, "login": "ccimen", "type": "User"},
        }

    def enable_repository(self) -> None:
        installation = self.register("installation", self.installation_payload())
        result = self.processor().process_next(lease_owner="worker-setup")
        self.assertEqual(result.delivery_id if result else None, installation)
        with self.runtime.transaction() as connection:
            authorization = github_app.authorize_review_read
            access = connection.execute(
                "SELECT repository_id FROM review_agent.github_app_repository_access"
            ).fetchone()
            assert access is not None
            github_app.enable_repository(
                connection,
                repository_id=access[0],
                profile_key="default-standard",
                trigger_mode=github_app.TriggerMode.MANUAL,
                actor="operator:test",
                reason="approve pilot",
            )
            authorization(connection, 9001)

    def enable_documentation(self, mode: str = "automatic") -> None:
        self.enable_repository()
        with self.runtime.transaction() as connection:
            connection.execute("UPDATE review_agent.github_app_installations SET checks_permission = 'write'")
            connection.execute("UPDATE review_agent.repositories SET documentation_mode = %s", (mode,))
            deployment_settings.save(connection, settings=DeploymentSettings(model="test-review-model", documentation_review_enabled=True),
                expected_revision=0, actor="operator:test", reason="Enable documentation for the fixture")

    def documentation_event(self, action: str = "synchronize") -> dict[str, object]:
        return {"action": action, "installation": {"id": 7001},
            "repository": {"id": 9001, "full_name": "CCimen/review-agent"},
            "pull_request": {"number": 42}, "sender": {"id": 5001, "login": "ccimen"}}

    def settle_documentation(self, delivery_id: int) -> None:
        with self.runtime.transaction() as connection:
            connection.execute("UPDATE review_agent.github_webhook_deliveries SET received_at = statement_timestamp() - interval '3 minutes', available_at = statement_timestamp() - interval '1 minute' WHERE id = %s", (delivery_id,))

    def test_documentation_debounce_uses_latest_delivery_and_fresh_subject_after_restart(self) -> None:
        self.enable_documentation()
        first = self.register("pull_request", self.documentation_event())
        second = self.register("pull_request", self.documentation_event())
        github = _GitHub()
        github.head_sha = "c" * 40
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            self.assertIsNone(self.processor(github).process_next(lease_owner="restart-before-settled"))
            self.settle_documentation(second)
            result = self.processor(github).process_next(lease_owner="restart-after-settled")
        assert result is not None and result.run_id is not None
        self.assertEqual(result.delivery_id, second)
        self.assertEqual(result.status, "accepted")
        self.assertFalse(any(endpoint.endswith("/permission") for endpoint in github.endpoints))
        with self.runtime.transaction() as connection:
            older = webhook_deliveries.get_delivery(connection, first)
            self.assertEqual(older.failure_code, "documentation_coalesced")
            self.assertIsNotNone(older.normalized_payload)
            scope = postgres_review_runs.get_run_scope(connection, result.run_id)
            self.assertEqual(scope.run.purpose.value, "documentation")
            self.assertEqual(scope.head_sha, github.head_sha)
            receipt = connection.execute("SELECT trigger_kind, policy_json FROM review_agent.documentation_admissions WHERE review_run_id = %s", (result.run_id,)).fetchone()
            self.assertEqual(receipt[0], "automatic")
            self.assertEqual(receipt[1]["effective_mode"], "automatic")

    def test_manual_docs_promotes_equivalent_automatic_and_survives_draft_control(self) -> None:
        self.enable_documentation()
        automatic = self.register("pull_request", self.documentation_event())
        self.settle_documentation(automatic)
        github = _GitHub()
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            original = self.processor(github).process_next(lease_owner="automatic")
            payload = self.review_payload()
            payload["comment"]["body"] = "/review docs"
            manual = self.register("issue_comment", payload)
            github.draft = True
            explicit = self.processor(github).process_next(lease_owner="manual-draft")
            assert explicit is not None and original is not None
            self.assertEqual(explicit.run_id, original.run_id)
            cast(dict[str, object], payload["comment"])["id"] = 6002
            self.register("issue_comment", payload)
            another = self.processor(github).process_next(lease_owner="manual-again")
            assert another is not None
            self.assertEqual(another.run_id, original.run_id)
            self.assertEqual(self.feedback_github.reactions, [("CCimen/review-agent", 6001, "eyes")])
            self.register("pull_request", self.documentation_event("converted_to_draft"))
            control = self.processor(github).process_next(lease_owner="draft-control")
            self.assertEqual(control.reason, "documentation_pull_ineligible")
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, original.run_id)
            self.assertEqual(run.status.value, "running")
            receipt = connection.execute("SELECT delivery_id, promoted_delivery_id FROM review_agent.documentation_admissions WHERE review_run_id = %s", (run.id,)).fetchone()
            self.assertEqual(receipt, (automatic, manual))
            job = connection.execute("SELECT priority FROM review_agent.review_jobs WHERE review_run_id = %s", (run.id,)).fetchone()
            self.assertEqual(job[0], 0)
            from review_agent.postgres import retention
            pruned = retention.prune_receipts(connection, target="terminal_webhook_deliveries",
                before=datetime.now(timezone.utc) + timedelta(seconds=1), limit=100, apply=True)
            self.assertGreater(pruned.deleted, 0)
            retained = connection.execute("SELECT trigger_json, promotion_json FROM review_agent.documentation_admissions WHERE review_run_id = %s", (run.id,)).fetchone()
            self.assertEqual(retained[0]["event"], "pull_request")
            self.assertEqual(retained[1]["comment_id"], 6001)
        github.head_sha = "c" * 40
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            for comment_id in (6001, 6002):
                cast(dict[str, object], payload["comment"])["id"] = comment_id
                self.register("issue_comment", payload)
                replay = self.processor(github).process_next(lease_owner="replay")
                self.assertEqual(replay.reason if replay else None, "review_request_conflict")
        self.assertEqual(self.feedback_github.reactions, [("CCimen/review-agent", 6001, "eyes")])
        github.state = "closed"
        self.register("pull_request", self.documentation_event("closed"))
        closed = self.processor(github).process_next(lease_owner="closed-control")
        self.assertEqual(closed.reason, "documentation_pull_ineligible")
        with self.runtime.transaction() as connection:
            self.assertEqual(postgres_review_runs.get_run(connection, original.run_id).failure_code, "documentation_ineligible")

    def test_unpromoted_documentation_run_has_no_review_acknowledgement(self) -> None:
        self.enable_documentation()
        self.settle_documentation(self.register("pull_request", self.documentation_event()))
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            admitted = self.processor().process_next(lease_owner="automatic")
        assert admitted is not None and admitted.run_id is not None
        gateway = ReviewGitHubGateway(
            postgres=self.runtime,
            tokens=cast(GitHubAppTokenService, self.tokens),
            profile="default-standard",
            feedback_factory=lambda _: cast(GitHubIssueCommentGateway, self.feedback_github),
        )

        with self.assertRaises(GitHubGatewayRejected) as raised:
            gateway.acknowledge_review(run_id=admitted.run_id)

        self.assertEqual(raised.exception.reason, "review_acknowledgement_unavailable")
        self.assertEqual(self.feedback_github.reactions, [])

    def test_leased_automatic_event_cannot_admit_after_a_newer_update(self) -> None:
        self.enable_documentation()
        first = self.register("pull_request", self.documentation_event())
        self.settle_documentation(first)
        def next_update() -> None:
            self.register("pull_request", self.documentation_event())
        github = _GitHub(before_pull=next_update)
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            result = self.processor(github).process_next(lease_owner="older-leased")
        self.assertEqual(result.reason, "documentation_coalesced")
        with self.runtime.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM review_agent.review_runs").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM review_agent.github_webhook_deliveries WHERE status = 'received'").fetchone()[0], 1)

    def test_close_cancels_documentation_while_superseded_update_is_still_reading(self) -> None:
        self.enable_documentation()

        def close_during_update() -> None:
            closed = self.register("pull_request", self.documentation_event("closed"))
            github = _GitHub()
            github.state = "closed"
            result = self.processor(github).process_next(lease_owner="close")
            assert result is not None
            self.assertEqual(result.delivery_id, closed)
            self.assertEqual(result.reason, "documentation_pull_ineligible")

        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            self.settle_documentation(self.register("pull_request", self.documentation_event()))
            active = self.processor().process_next(lease_owner="original")
            assert active is not None and active.run_id is not None and active.job_id is not None
            self.settle_documentation(self.register("pull_request", self.documentation_event()))
            github = _GitHub(before_pull=close_during_update)
            github.head_sha = "c" * 40
            late = self.processor(github).process_next(lease_owner="update")
        self.assertEqual(late.reason if late else None, "documentation_coalesced")
        with self.runtime.transaction() as connection:
            run = postgres_review_runs.get_run(connection, active.run_id)
            self.assertEqual(run.failure_code, "documentation_ineligible")
            target = postgres_review_runs.failure_status_target(connection, active.run_id)
            self.assertEqual(target.delivery_status, "suppressed")
            self.assertEqual(target.delivery_attempt_count, 0)
            self.assertEqual(jobs.get_job(connection, active.job_id).status, jobs.ReviewJobStatus.FAILED)
            self.assertEqual(
                connection.execute("SELECT count(*) FROM review_agent.review_runs").fetchone()[0], 1
            )

    def test_stale_close_cannot_cancel_active_documentation(self) -> None:
        self.enable_documentation()
        self.settle_documentation(self.register("pull_request", self.documentation_event()))
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            active = self.processor().process_next(lease_owner="original")
        assert active is not None and active.run_id is not None
        github = _GitHub()
        github.state = "closed"
        authorize = ReviewGitHubGateway.authorize_review_delivery

        def delayed_close(gateway: ReviewGitHubGateway, **lease: Any) -> object:
            snapshot = authorize(gateway, **lease)
            if reason == "documentation_coalesced":
                self.register("pull_request", self.documentation_event("reopened"))
            else:
                with self.runtime.transaction() as connection:
                    connection.execute(
                        "UPDATE review_agent.github_webhook_deliveries "
                        "SET lease_expires_at = last_heartbeat_at WHERE id = %s",
                        (lease["delivery_id"],),
                    )
            return snapshot

        for reason in ("documentation_coalesced", "delivery_lease_lost"):
            self.register("pull_request", self.documentation_event("closed"))
            with self.subTest(reason=reason), patch.object(
                ReviewGitHubGateway, "authorize_review_delivery", delayed_close
            ):
                result = self.processor(github).process_next(lease_owner="late-close")
                self.assertEqual(result.reason if result else None, reason)
                with self.runtime.transaction() as connection:
                    run = postgres_review_runs.get_run(connection, active.run_id)
                self.assertEqual(run.status, "running")

    def publish_documentation(self) -> tuple[int, int]:
        from review_agent.domain.documentation_review import DocumentationOutcome
        from review_agent.postgres import documentation_reviews
        from review_agent.publication.publish import (
            prepare_documentation_publication,
            publish_publication,
        )
        from tests.test_postgres_documentation_reviews import scope
        from tests.test_postgres_publications import FakePostgresPublicationGitHub
        payload = self.review_payload()
        payload["comment"]["body"] = "/review docs"
        self.register("issue_comment", payload)
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            request = self.processor().process_next(lease_owner="manual-docs")
        assert request is not None and request.run_id is not None
        with self.runtime.transaction() as connection:
            job = jobs.claim_next_job(connection, lease_owner="docs-execution", lease_duration=timedelta(minutes=5), priority_aging_interval=timedelta(minutes=15))
            assert job is not None
            documentation_reviews.initialize(connection, run_id=request.run_id, comparison_sha="c" * 40)
            documentation_reviews.freeze_scope(connection, run_id=request.run_id, scope=replace(scope(), areas=(), documents=(), changed_files=()))
            documentation_reviews.finalize(connection, run_id=request.run_id, outcome=DocumentationOutcome.NOT_NEEDED, semantic_inference_used=False, coverage_complete=True)
        prepared = prepare_documentation_publication(self.runtime, run_id=request.run_id, max_comment_bytes=60_000, review_job_id=job.id, review_lease_generation=job.lease_generation)
        published = publish_publication(self.runtime, publication_id=prepared.publication_id, github=FakePostgresPublicationGitHub(self.runtime), max_comment_bytes=60_000)
        self.assertEqual(published.status, "posted")
        with self.runtime.transaction() as connection:
            check_id = connection.execute("SELECT external_id FROM review_agent.publication_parts WHERE publication_id = %s AND part_type = 'check_run'", (prepared.publication_id,)).fetchone()[0]
        return request.run_id, check_id

    def test_automatic_reuses_only_current_completed_subject_and_new_base_reassesses(self) -> None:
        self.enable_documentation()
        completed_run, _ = self.publish_documentation()
        github = _GitHub()
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            unchanged = self.register("pull_request", self.documentation_event())
            self.settle_documentation(unchanged)
            reused = self.processor(github).process_next(lease_owner="unchanged")
            self.assertEqual(reused.run_id, completed_run)
            github.base_sha = "d" * 40
            retargeted = self.register("pull_request", self.documentation_event("reopened"))
            self.settle_documentation(retargeted)
            newer = self.processor(github).process_next(lease_owner="new-base")
            self.assertNotEqual(newer.run_id, completed_run)
        with self.runtime.transaction() as connection:
            scope = postgres_review_runs.get_run_scope(connection, newer.run_id)
            self.assertEqual(scope.base_sha, github.base_sha)
            self.assertEqual(scope.head_sha, github.head_sha)

    def test_profile_only_request_replay_is_terminal_and_does_not_stop_admission(self) -> None:
        from review_agent.domain.review import ReviewPurpose
        from review_agent.review import runs

        self.enable_documentation("manual")
        legacy = runs.RunRequest(
            provider="github", provider_repository_id=9001, repository="CCimen/review-agent",
            pr_number=42, base_sha="b" * 40, head_sha="a" * 40, policy_revision="profile@1",
            resolved_config_schema_version=1, resolved_config={"profile": "default-standard"},
            request_key="github:issue-comment:6001", purpose=ReviewPurpose.DOCUMENTATION,
        )
        with self.runtime.transaction() as connection:
            pull, subject = runs.ensure_review_scope(connection, legacy)
            original = postgres_review_runs.start_run(
                connection, pull_request_id=pull, review_subject_id=subject, request_key=legacy.request_key,
            ).run
        payload = self.review_payload()
        payload["comment"]["body"] = "/review docs"
        self.register("issue_comment", payload)
        payload["comment"].update(id=6002, body="/review")
        self.register("issue_comment", payload)
        processor = self.processor()
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            conflict = processor.process_next(lease_owner="replay")
            self.assertEqual((conflict.status, conflict.reason), ("rejected", "review_request_conflict"))
            self.assertEqual(processor.process_next(lease_owner="replay").status, "accepted")
        with self.runtime.transaction() as connection:
            self.assertEqual(postgres_review_runs.get_run(connection, original.id).status, "running")

    @staticmethod
    def check_payload(check_id: int) -> dict[str, object]:
        return {"action": "rerequested", "installation": {"id": 7001},
            "repository": {"id": 9001, "full_name": "CCimen/review-agent"},
            "sender": {"id": 5001, "login": "ccimen"},
            "check_run": {"id": check_id, "app": {"id": 17}, "pull_requests": [{"number": 999}]}}

    def test_stalled_owned_check_only_blocks_its_own_documentation_target(self) -> None:
        self.enable_documentation("manual")
        _, check_id = self.publish_documentation()
        self.register("check_run", self.check_payload(check_id))
        with self.runtime.transaction() as connection:
            stalled = webhook_deliveries.claim_next_delivery(
                connection, lease_owner="stalled", lease_duration=timedelta(minutes=5),
            )
        payload = self.review_payload()
        payload["comment"].update(body="/review docs", id=6002)
        self.register("issue_comment", payload)
        payload["issue"]["number"] = 43
        payload["comment"]["id"] = 6003
        other = self.register("issue_comment", payload)
        github = _GitHub()
        github.number = 43
        processor = self.processor(github)
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            admitted = processor.process_next(lease_owner="another")
            self.assertIsNotNone(admitted)
            self.assertEqual((admitted.delivery_id, admitted.status), (other, "accepted"))
            self.assertIsNone(processor.process_next(lease_owner="another"))
        self.assertEqual(stalled.pr_number, 42)

    def test_check_rerun_uses_stored_app_owned_pr_and_reauthorizes_requester(self) -> None:
        self.enable_documentation("manual")
        completed_run, check_id = self.publish_documentation()
        payload = self.check_payload(check_id)
        github = _GitHub()
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            self.register("check_run", payload)
            rerun = self.processor(github).process_next(lease_owner="check-rerun")
            self.assertEqual(rerun.status, "accepted")
            self.assertNotEqual(rerun.run_id, completed_run)
            self.assertIn("/repos/CCimen/review-agent/pulls/42", github.endpoints)
            self.assertFalse(any("999" in endpoint for endpoint in github.endpoints))
            github.permission = "read"
            self.register("check_run", payload)
            denied = self.processor(github).process_next(lease_owner="unauthorized-rerun")
            self.assertEqual(denied.reason, "sender_not_authorized")
            payload["check_run"]["app"]["id"] = 18
            self.register("check_run", payload)
            unowned = self.processor(github).process_next(lease_owner="other-app")
            self.assertEqual(unowned.reason, "check_run_not_owned")

    def test_manual_mode_retires_queued_automatic_and_off_preserves_only_code(self) -> None:
        from review_agent.domain.documentation_operating_policy import DocumentationMode
        from review_agent.postgres import documentation_admissions
        self.enable_documentation()
        github = _GitHub()
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            automatic_runs = []
            for number in (42, 43):
                payload = self.documentation_event()
                payload["pull_request"]["number"] = number
                event = self.register("pull_request", payload)
                self.settle_documentation(event)
                github.number = number
                automatic_runs.append(self.processor(github).process_next(lease_owner=f"auto-{number}").run_id)
            with self.runtime.transaction() as connection:
                leased = jobs.claim_next_job(connection, lease_owner="already-running", lease_duration=timedelta(minutes=5), priority_aging_interval=timedelta(minutes=15))
                self.assertEqual(leased.review_run_id, automatic_runs[0])
            explicit_runs = []
            for comment_id, body in ((6002, "/review docs"), (6003, "/review")):
                payload = self.review_payload()
                payload["comment"].update(id=comment_id, body=body)
                payload["issue"]["number"] = 44
                github.number = 44
                self.register("issue_comment", payload)
                explicit_runs.append(self.processor(github).process_next(lease_owner=f"explicit-{comment_id}").run_id)
        pending = self.register("pull_request", self.documentation_event())
        with self.runtime.transaction() as connection:
            connection.execute("UPDATE review_agent.repositories SET documentation_mode = 'manual'")
            documentation_admissions.cancel_ineligible(connection, effective_mode=DocumentationMode.MANUAL)
            self.assertEqual(postgres_review_runs.get_run(connection, automatic_runs[0]).status.value, "running")
            self.assertEqual(postgres_review_runs.get_run(connection, automatic_runs[1]).status.value, "failed")
            self.assertTrue(all(postgres_review_runs.get_run(connection, run).status.value == "running" for run in explicit_runs))
            self.assertEqual(webhook_deliveries.get_delivery(connection, pending).status.value, "ignored")
            revision = deployment_settings.latest(connection)
            deployment_settings.save(connection, settings=DeploymentSettings(model="test-review-model", documentation_review_enabled=False),
                expected_revision=revision.id, actor="operator:test", reason="Stop documentation")
            self.assertEqual(postgres_review_runs.get_run(connection, automatic_runs[0]).failure_code, "documentation_disabled")
            self.assertEqual(postgres_review_runs.get_run(connection, explicit_runs[0]).failure_code, "documentation_disabled")
            self.assertEqual(postgres_review_runs.get_run(connection, explicit_runs[1]).status.value, "running")
            failure = postgres_review_runs.claim_next_failure_status(connection, lease_owner="failure-publisher", lease_duration=timedelta(minutes=5))
            assert failure is not None
        from review_agent.github.publication_gateway import (
            PublicationGatewayRequest,
            ReviewPublicationGateway,
        )
        writer = Mock()
        publication_gateway = ReviewPublicationGateway(postgres=self.runtime, tokens=cast(GitHubAppTokenService, self.tokens), profile="default-standard", github_factory=lambda _: writer)
        with self.assertRaises(GitHubGatewayRejected) as rejected:
            publication_gateway.execute(PublicationGatewayRequest.from_mapping({
                "scope_kind": "failure_status", "scope_id": failure.target.run_id,
                "lease_owner": "failure-publisher", "lease_generation": failure.target.delivery_lease_generation,
                "operation": "get_pull",
            }))
        self.assertEqual(rejected.exception.reason, "documentation_disabled")
        writer.get_pull.assert_not_called()

    def test_documentation_fork_and_closed_manual_requests_are_rejected_before_admission(self) -> None:
        self.enable_documentation("manual")
        for index, expected in enumerate(("fork_source_not_supported", "pull_request_not_open", "documentation_checks_missing", "documentation_disabled")):
            github = _GitHub(head_repository_id=9002 if index == 0 else 9001)
            if index == 1:
                github.state = "closed"
            with self.runtime.transaction() as connection:
                if index == 2:
                    connection.execute("UPDATE review_agent.github_app_installations SET checks_permission = 'none'")
                elif index == 3:
                    connection.execute("UPDATE review_agent.github_app_installations SET checks_permission = 'write'")
                    connection.execute("UPDATE review_agent.repositories SET documentation_mode = 'off'")
            payload = self.review_payload()
            payload["comment"].update(id=6100 + index, body="/review docs")
            self.register("issue_comment", payload)
            result = self.processor(github).process_next(lease_owner=f"ineligible-{index}")
            self.assertEqual(result.reason, expected)
        with self.runtime.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM review_agent.review_runs").fetchone()[0], 0)

    def test_installation_created_grants_selected_repositories_disabled(self) -> None:
        payload = self.installation_payload()
        repositories = payload["repositories"]
        assert isinstance(repositories, list)
        repositories.append({"id": 9002, "full_name": "CCimen/second-repository"})
        delivery_id = self.register("installation", payload)

        result = self.processor().process_next(lease_owner="worker-1")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "accepted")
        with self.runtime.transaction() as connection:
            installation = github_app.get_installation_by_provider_id(connection, 7001)
            access = connection.execute(
                "SELECT repository_id, enabled, trigger_mode "
                "FROM review_agent.github_app_repository_access "
                "ORDER BY repository_id"
            ).fetchall()
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
        self.assertEqual(installation.repository_selection, "selected")
        self.assertEqual(len(access), 2)
        self.assertTrue(all(not row[1] for row in access))
        self.assertEqual({row[2] for row in access}, {"automatic"})
        self.assertIsNone(delivery.normalized_payload)

    def test_installation_created_accepts_no_selected_repositories(self) -> None:
        payload = self.installation_payload()
        payload["repositories"] = []
        delivery_id = self.register("installation", payload)

        result = self.processor().process_next(lease_owner="worker-empty")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "accepted")
        with self.runtime.transaction() as connection:
            access_count = connection.execute(
                "SELECT count(*) "
                "FROM review_agent.github_app_repository_access"
            ).fetchone()
        self.assertEqual(access_count, (0,))

    def test_all_repository_installation_is_accepted_but_not_automatically_approved(
        self,
    ) -> None:
        delivery_id = self.register(
            "installation", self.installation_payload(selection="all")
        )

        result = self.processor().process_next(lease_owner="worker-1")

        self.assertEqual(result.status if result else None, "accepted")
        with self.runtime.transaction() as connection:
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
            installation = github_app.get_installation_by_provider_id(
                connection, 7001
            )
            access_count = connection.execute(
                "SELECT count(*) FROM review_agent.github_app_repository_access"
            ).fetchone()
        self.assertEqual(delivery.status, "accepted")
        self.assertEqual(
            installation.repository_selection,
            github_app.RepositorySelection.ALL,
        )
        self.assertEqual(
            installation.repository_activation_policy,
            github_app.RepositoryActivationPolicy.EXPLICIT,
        )
        self.assertEqual(access_count, (0,))

    def test_repository_name_conflict_rolls_back_and_terminalizes(self) -> None:
        with self.runtime.transaction() as connection:
            registry.ensure_repository(
                connection,
                registry.RepositoryDefinition(
                    provider="github",
                    provider_repository_id=9002,
                    full_name="CCimen/review-agent",
                ),
            )
        delivery_id = self.register("installation", self.installation_payload())

        result = self.processor().process_next(lease_owner="worker-1")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.reason if result else None, "repository_name_conflict")
        with self.runtime.transaction() as connection:
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
            installation_count = connection.execute(
                "SELECT count(*) FROM review_agent.github_app_installations"
            ).fetchone()
        self.assertEqual(delivery.status, "rejected")
        self.assertEqual(installation_count, (0,))

    def test_removal_before_installation_defers_and_blocks_stale_onboarding(self) -> None:
        name = "CCimen/new"
        with self.runtime.transaction() as connection:
            before = github_app.observe_repository_access(connection, repository=name)
        self.register("installation_repositories", {
            "action": "added",
            "installation": {"id": 7001},
            "repository_selection": "selected",
            "repositories_added": [{"id": 9002, "full_name": name}],
        })
        early = self.processor().process_next(lease_owner="worker-add")
        self.assertEqual(early.status if early else None, "rejected")
        self.register("installation_repositories", {
            "action": "removed",
            "installation": {"id": 7001},
            "repository_selection": "selected",
            "repositories_removed": [{"id": 9002, "full_name": name}],
        })
        for expected in ("received", "received", "failed"):
            result = self.processor().process_next(lease_owner="worker-remove")
            self.assertEqual(result.status if result else None, expected)
        with self.assertRaises(github_app.RepositoryAccessChanged), self.runtime.transaction() as db:
            github_app.accept_verified_repository(
                db, observation=before, status=github_app.InstallationStatus.ACTIVE,
                definition=github_app.InstallationDefinition(
                    7001, 8001, "CCimen", github_app.AccountType.USER,
                    github_app.RepositorySelection.SELECTED, github_app.PermissionLevel.READ,
                    github_app.PermissionLevel.WRITE, github_app.PermissionLevel.WRITE,
                ),
                repository=github_app.InstallationRepositoryDefinition(9002, name),
                profile="standard", actor="admin", reason="onboard",
            )
        with self.runtime.transaction() as db:
            self.assertEqual(github_app.list_installations(db, limit=1), ())

    def test_scope_change_records_all_without_granting_new_repositories(self) -> None:
        self.enable_repository()
        self.register("installation_repositories", {
            "action": "added",
            "installation": {"id": 7001},
            "repository_selection": "all",
            "repositories_added": [{"id": 9002, "full_name": "CCimen/new"}],
        })
        self.processor().process_next(lease_owner="worker-add")
        with self.runtime.transaction() as connection:
            installation = github_app.get_installation_by_provider_id(connection, 7001)
            grants = github_app.list_repository_access(connection, limit=2)
        self.assertEqual(installation.repository_selection, "all")
        self.assertEqual([(r.provider_repository_id, r.enabled) for r in grants], [(9001, True)])

    def test_repository_changes_follow_current_installation_and_fence_stale_removal(
        self,
    ) -> None:
        self.enable_repository()
        replacement = self.installation_payload()
        replacement_installation = replacement["installation"]
        assert isinstance(replacement_installation, dict)
        replacement_installation["id"] = 7002
        replacement["repositories"] = []
        self.register("installation", replacement)
        self.processor().process_next(lease_owner="worker-replacement")

        def repository_change(action: str, installation_id: int) -> dict[str, object]:
            field = (
                "repositories_added" if action == "added" else "repositories_removed"
            )
            return {
                "action": action,
                "installation": {"id": installation_id},
                "repository_selection": "selected",
                field: [{"id": 9001, "full_name": "CCimen/review-agent"}],
            }

        added_id = self.register(
            "installation_repositories", repository_change("added", 7002)
        )
        added = self.processor().process_next(lease_owner="worker-add")
        stale_id = self.register(
            "installation_repositories", repository_change("removed", 7001)
        )
        stale = self.processor().process_next(lease_owner="worker-stale-remove")

        with self.runtime.transaction() as connection:
            current_installation = github_app.get_installation_by_provider_id(
                connection, 7002
            )
            repository_id = connection.execute(
                "SELECT id FROM review_agent.repositories "
                "WHERE provider = 'github' AND provider_repository_id = %s",
                (9001,),
            ).fetchone()
            assert repository_id is not None
            current_access = github_app.get_repository_access(
                connection, repository_id[0]
            )
        self.assertEqual(added.delivery_id if added else None, added_id)
        self.assertEqual(added.status if added else None, "accepted")
        self.assertEqual(stale.delivery_id if stale else None, stale_id)
        self.assertEqual(stale.status if stale else None, "accepted")
        self.assertIsNone(stale.reason if stale else None)
        self.assertEqual(current_access.installation_id, current_installation.id)
        self.assertEqual(
            current_access.access_state, github_app.RepositoryAccess.AVAILABLE
        )
        self.assertFalse(current_access.enabled)

        removed_id = self.register(
            "installation_repositories", repository_change("removed", 7002)
        )
        removed = self.processor().process_next(lease_owner="worker-remove")
        with self.runtime.transaction() as connection:
            removed_access = github_app.get_repository_access(
                connection, repository_id[0]
            )
        self.assertEqual(removed.delivery_id if removed else None, removed_id)
        self.assertEqual(removed.status if removed else None, "accepted")
        self.assertEqual(
            removed_access.access_state, github_app.RepositoryAccess.REMOVED
        )

    def test_installation_suspension_fences_an_enabled_repository(self) -> None:
        self.enable_repository()
        suspended_payload = self.installation_payload()
        suspended_payload["action"] = "suspend"
        delivery_id = self.register("installation", suspended_payload)

        result = self.processor().process_next(lease_owner="worker-suspend")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        with self.runtime.transaction() as connection:
            installation = github_app.get_installation_by_provider_id(connection, 7001)
            with self.assertRaises(github_app.GitHubAppRepositoryUnauthorized):
                github_app.authorize_review_read(connection, 9001)
        self.assertEqual(installation.status, github_app.InstallationStatus.SUSPENDED)

    def test_ignored_and_app_feedback_deliveries_terminalize(self) -> None:
        self.enable_repository()
        ignored_payload = self.review_payload()
        ignored_comment = ignored_payload["comment"]
        assert isinstance(ignored_comment, dict)
        ignored_comment["body"] = "not a review command"
        ignored_id = self.register("issue_comment", ignored_payload)

        feedback_payload = self.review_payload()
        feedback_comment = feedback_payload["comment"]
        assert isinstance(feedback_comment, dict)
        feedback_comment["body"] = (
            "/review false-positive F2 because Existing validation covers it."
        )
        feedback_id = self.register("issue_comment", feedback_payload)

        ignored = self.processor().process_next(lease_owner="worker-1")
        feedback = self.processor().process_next(lease_owner="worker-2")

        self.assertEqual(ignored.delivery_id if ignored else None, ignored_id)
        self.assertEqual(ignored.reason if ignored else None, "not_review_command")
        self.assertEqual(feedback.delivery_id if feedback else None, feedback_id)
        self.assertEqual(feedback.status if feedback else None, "accepted")
        self.assertIsNone(feedback.reason if feedback else None)
        self.assertEqual(
            self.feedback_github.reactions,
            [("CCimen/review-agent", 6001, "confused")],
        )
        self.assertEqual(len(self.feedback_github.comments), 1)

    def register_feedback(self) -> int:
        self.enable_repository()
        payload = self.review_payload()
        comment = payload["comment"]
        assert isinstance(comment, dict)
        comment["body"] = "/review false-positive F2 because Already checked."
        return self.register("issue_comment", payload)

    def assert_feedback_rolled_back(self) -> None:
        late = self.processor().process_next(lease_owner="worker")
        self.assertEqual(late.reason if late else None, "delivery_lease_lost")
        with self.runtime.transaction() as connection:
            recorded = connection.execute("SELECT outcome FROM review_agent.processed_feedback_events")
            self.assertIsNone(recorded.fetchone())
        self.assertFalse(self.feedback_github.comments or self.feedback_github.reactions)

    def test_feedback_expiring_after_recording_rolls_back_before_acknowledgement(self) -> None:
        delivery_id = self.register_feedback()
        complete = postgres_feedback.complete_event

        def expire_after_write(connection: psycopg.Connection, **values: Any) -> None:
            complete(connection, **values)
            connection.execute(
                "UPDATE review_agent.github_webhook_deliveries "
                "SET lease_expires_at = clock_timestamp() WHERE id = %s", (delivery_id,)
            )

        with patch.object(postgres_feedback, "complete_event", expire_after_write):
            self.assert_feedback_rolled_back()

    def test_reclaimed_feedback_rejects_late_authorization_before_recording(self) -> None:
        delivery_id = self.register_feedback()
        authorize = ReviewGitHubGateway.authorize_feedback_delivery

        def delayed_feedback(gateway: ReviewGitHubGateway, **lease: Any) -> object:
            authorized = authorize(gateway, **lease)
            # Even the same worker name cannot reuse the previous generation.
            with self.runtime.transaction() as connection:
                connection.execute(
                    "UPDATE review_agent.github_webhook_deliveries "
                    "SET lease_expires_at = last_heartbeat_at WHERE id = %s", (delivery_id,)
                )
                next_lease = webhook_deliveries.claim_next_delivery(
                    connection, lease_owner="worker", lease_duration=timedelta(minutes=5)
                )
                assert next_lease is not None and next_lease.id == delivery_id
            return authorized

        with patch.object(ReviewGitHubGateway, "authorize_feedback_delivery", delayed_feedback):
            self.assert_feedback_rolled_back()
        with self.runtime.transaction() as connection:
            live = webhook_deliveries.get_delivery(connection, delivery_id)
        self.assertEqual((live.status, live.lease_generation), ("processing", 2))

    def test_invalid_feedback_gets_confused_without_opening_feedback_state(self) -> None:
        self.enable_repository()
        payload = self.review_payload()
        comment = payload["comment"]
        assert isinstance(comment, dict)
        comment["body"] = "/review false-positive F1"
        delivery_id = self.register("issue_comment", payload)

        result = self.processor().process_next(lease_owner="worker-invalid")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "rejected")
        self.assertEqual(result.reason if result else None, "invalid_command")
        self.assertEqual(
            self.feedback_github.reactions,
            [("CCimen/review-agent", 6001, "confused")],
        )
        with self.runtime.transaction() as connection:
            count = connection.execute(
                "SELECT count(*) FROM review_agent.processed_feedback_events"
            ).fetchone()
        self.assertEqual(count, (0,))

    def test_unauthorized_feedback_produces_no_github_write(self) -> None:
        self.enable_repository()
        payload = self.review_payload()
        comment = payload["comment"]
        assert isinstance(comment, dict)
        comment["body"] = (
            "/review false-positive F2 because Existing validation covers it."
        )
        delivery_id = self.register("issue_comment", payload)

        result = self.processor(_GitHub(permission="read")).process_next(
            lease_owner="worker-unauthorized-feedback"
        )

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "rejected")
        self.assertEqual(result.reason if result else None, "sender_not_authorized")
        self.assertEqual(self.feedback_github.reactions, [])
        self.assertEqual(self.feedback_github.comments, [])

    def test_explicit_requester_grant_allows_read_only_user_and_revocation_stops_new_requests(self) -> None:
        self.enable_repository()
        with self.runtime.transaction() as connection:
            connection.execute("""INSERT INTO review_agent.repository_review_requesters
                (repository_id, github_user_id, github_login)
                SELECT id, 5001, 'previous-username' FROM review_agent.repositories
                WHERE provider_repository_id = 9001""")
        first = self.register("issue_comment", self.review_payload())
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            result = self.processor(_GitHub(permission="read")).process_next(lease_owner="allowed-reader")
        self.assertEqual(result.delivery_id if result else None, first)
        self.assertEqual(result.status if result else None, "accepted")
        with self.runtime.transaction() as connection:
            connection.execute("DELETE FROM review_agent.repository_review_requesters")
            other = registry.ensure_repository(connection, registry.RepositoryDefinition(
                provider="github", provider_repository_id=9002, full_name="CCimen/other"))
            connection.execute("""INSERT INTO review_agent.repository_review_requesters
                (repository_id, github_user_id, github_login) VALUES (%s, 5001, 'ccimen')""", (other.id,))
        payload = self.review_payload()
        payload["comment"]["id"] = 6002
        self.register("issue_comment", payload)
        denied = self.processor(_GitHub(permission="read")).process_next(lease_owner="revoked-reader")
        self.assertEqual(denied.reason if denied else None, "sender_not_authorized")

    def test_requester_grant_uses_account_id_and_does_not_authorize_feedback(self) -> None:
        self.enable_repository()
        with self.runtime.transaction() as connection:
            connection.execute("""INSERT INTO review_agent.repository_review_requesters
                (repository_id, github_user_id, github_login)
                SELECT id, 9999, 'ccimen' FROM review_agent.repositories
                WHERE provider_repository_id = 9001""")
        self.register("issue_comment", self.review_payload())
        denied = self.processor(_GitHub(permission="read")).process_next(lease_owner="different-account")
        self.assertEqual(denied.reason if denied else None, "sender_not_authorized")
        with self.runtime.transaction() as connection:
            connection.execute("UPDATE review_agent.repository_review_requesters SET github_user_id = 5001")
        payload = self.review_payload()
        payload["comment"]["body"] = "/review false-positive F2 because Existing validation covers it."
        self.register("issue_comment", payload)
        feedback = self.processor(_GitHub(permission="read")).process_next(lease_owner="feedback-reader")
        self.assertEqual(feedback.reason if feedback else None, "sender_not_authorized")

    def test_grant_revoked_during_github_read_cannot_authorize_review(self) -> None:
        self.enable_repository()
        with self.runtime.transaction() as connection:
            connection.execute("""INSERT INTO review_agent.repository_review_requesters
                (repository_id, github_user_id, github_login)
                SELECT id, 5001, 'ccimen' FROM review_agent.repositories
                WHERE provider_repository_id = 9001""")
        github = _GitHub(permission="read")
        original = github.request_json
        def revoke_during_read(endpoint: str, *, max_bytes: int = 2_000_000) -> object:
            if endpoint.endswith("/pulls/42"):
                with self.runtime.transaction() as connection:
                    connection.execute("DELETE FROM review_agent.repository_review_requesters")
            return original(endpoint, max_bytes=max_bytes)
        self.register("issue_comment", self.review_payload())
        with patch.object(github, "request_json", side_effect=revoke_during_read):
            result = self.processor(github).process_next(lease_owner="revoked-during-read")
        self.assertEqual(result.reason if result else None, "sender_not_authorized")

    def test_review_uses_live_identity_snapshot_and_atomic_existing_admission(
        self,
    ) -> None:
        self.enable_repository()
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.repositories "
                "SET name = %s, full_name = %s "
                "WHERE provider = 'github' AND provider_repository_id = %s",
                (
                    "review-agent-before-rename",
                    "CCimen/review-agent-before-rename",
                    9001,
                ),
            )
        first_delivery = self.register("issue_comment", self.review_payload())
        github = _GitHub()

        with patch.object(
            app_processor.review_contract,
            "load_packaged_contract",
            return_value=self.contract,
        ):
            first = self.processor(github).process_next(lease_owner="worker-1")
            second_delivery = self.register("issue_comment", self.review_payload())
            second = self.processor(github).process_next(lease_owner="worker-2")
            assert first is not None and first.run_id is not None
            with self.runtime.transaction() as connection:
                review_runs.fail_run_in_transaction(
                    connection,
                    review_runs.ReviewRunId(first.run_id),
                    failure_code="stale_timeout",
                )
            third_delivery = self.register("issue_comment", self.review_payload())
            third = self.processor(github).process_next(lease_owner="worker-3")

        self.assertEqual(first.delivery_id if first else None, first_delivery)
        self.assertEqual(second.delivery_id if second else None, second_delivery)
        self.assertEqual(
            first.run_id if first else None, second.run_id if second else None
        )
        self.assertEqual(
            first.job_id if first else None, second.job_id if second else None
        )
        self.assertEqual(third.delivery_id if third else None, third_delivery)
        self.assertEqual(third.status if third else None, "accepted")
        self.assertEqual(first.run_id, third.run_id if third else None)
        self.assertEqual(first.job_id, third.job_id if third else None)
        self.assertEqual(
            self.tokens.token_requests,
            [
                (9001, "review_read"),
                (9001, "publication"),
                (9001, "review_read"),
                (9001, "publication"),
                (9001, "review_read"),
                (9001, "publication"),
            ],
        )
        self.assertEqual(
            self.feedback_github.reactions,
            [
                ("CCimen/review-agent", 6001, "eyes"),
                ("CCimen/review-agent", 6001, "eyes"),
                ("CCimen/review-agent", 6001, "eyes"),
            ],
        )
        self.assertEqual(
            github.endpoints[0],
            "/repos/CCimen/review-agent/collaborators/ccimen/permission",
        )
        with self.runtime.transaction() as connection:
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
            repository_name = connection.execute(
                "SELECT full_name FROM review_agent.repositories "
                "WHERE provider = 'github' AND provider_repository_id = %s",
                (9001,),
            ).fetchone()
        self.assertEqual(counts, (1, 1))
        self.assertEqual(repository_name, ("CCimen/review-agent",))

    def test_redelivery_cannot_move_a_review_request_to_another_head(self) -> None:
        self.enable_repository()
        github = _GitHub()
        processor = self.processor(github)
        with patch.object(
            app_processor.review_contract, "load_packaged_contract", return_value=self.contract
        ):
            self.register("issue_comment", self.review_payload())
            first = processor.process_next(lease_owner="worker")
            assert first is not None and first.run_id is not None
            github.head_sha = "c" * 40
            replay = self.register("issue_comment", self.review_payload())
            rejected = processor.process_next(lease_owner="worker")
            assert rejected is not None
            self.assertEqual(rejected.status, "rejected")
            self.assertEqual(rejected.reason, "review_request_conflict")
            with self.runtime.transaction() as connection:
                delivery = webhook_deliveries.get_delivery(connection, replay)
                original = postgres_review_runs.get_run(connection, first.run_id)
            self.assertEqual(delivery.status, "rejected")
            self.assertEqual(original.status, "running")

            fresh = self.review_payload()
            cast(dict[str, object], fresh["comment"])["id"] = 6002
            self.register("issue_comment", fresh)
            accepted = processor.process_next(lease_owner="worker")
            assert accepted is not None and accepted.run_id is not None
            self.assertEqual(accepted.status, "accepted")
            self.assertNotEqual(accepted.run_id, first.run_id)
            with self.runtime.transaction() as connection:
                current = postgres_review_runs.get_run_scope(connection, accepted.run_id)
            self.assertEqual(current.head_sha, github.head_sha)
            self.assertEqual(
                self.feedback_github.reactions,
                [("CCimen/review-agent", 6001, "eyes"), ("CCimen/review-agent", 6002, "eyes")],
            )

    def test_shared_command_replays_the_installed_runtime_contract(self) -> None:
        self.enable_repository()
        installed = review_contract.with_model_route(
            replace(self.contract, managed_config_sha256="5" * 64),
            provider="openai-codex", model="runtime-default", effort="high",
        )
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.model_connections SET installed_contract = %s WHERE id = 1",
                (Jsonb(installed.to_json()),),
            )
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            self.register("issue_comment", self.review_payload())
            first = self.processor().process_next(lease_owner="original")
            assert first is not None and first.run_id is not None
            shared = self.review_payload()
            cast(dict[str, object], shared["comment"])["id"] = 6002
            for worker in ("shared", "replay"):
                self.register("issue_comment", shared)
                result = self.processor().process_next(lease_owner=worker)
                assert result is not None
                self.assertEqual(result.status, "accepted")
                self.assertEqual((result.run_id, result.job_id), (first.run_id, first.job_id))

        changed = review_contract.with_model_route(
            replace(self.contract, hermes_image="hermes@sha256:" + "b" * 64),
            provider="openai-codex", model="gpt-test", effort="high",
        )
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=changed):
            self.register("issue_comment", shared)
            conflict = self.processor().process_next(lease_owner="changed-image")
        self.assertEqual(conflict.reason if conflict else None, "review_request_conflict")
        with self.runtime.transaction() as connection:
            job_ids = connection.execute("SELECT id FROM review_agent.review_jobs").fetchall()
            self.assertEqual(job_ids, [(first.job_id,)])

    def test_new_model_policy_does_not_change_an_admitted_or_redelivered_review(self) -> None:
        self.enable_repository()
        self.register("issue_comment", self.review_payload())
        with patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract):
            first = self.processor().process_next(lease_owner="worker-1")
            assert first is not None and first.run_id is not None
            with self.runtime.transaction() as connection:
                frozen = postgres_review_runs.find_request_config(connection, "github:issue-comment:6001")
                deployment_settings.save(connection, settings=DeploymentSettings(model="next-model"), expected_revision=0, actor="admin:test", reason="select a new model")
            self.register("issue_comment", self.review_payload())
            repeated = self.processor().process_next(lease_owner="worker-2")
            self.assertEqual(repeated.run_id if repeated else None, first.run_id)
            payload = self.review_payload()
            payload["comment"] = {"id": 6002, "body": "/review", "author_association": "MEMBER"}
            self.register("issue_comment", payload)
            newest = self.processor().process_next(lease_owner="worker-3")
            self.assertNotEqual(newest.run_id if newest else None, first.run_id)
            with self.runtime.transaction() as connection:
                self.assertEqual(postgres_review_runs.find_request_config(connection, "github:issue-comment:6001"), frozen)
                selected = postgres_review_runs.find_request_config(connection, "github:issue-comment:6002")
            self.assertEqual(review_contract.queued_contract(selected).model, "next-model")

    def test_expired_review_yields_before_the_sweep_but_not_during_recovery(self) -> None:
        self.enable_repository()
        first = self.register("issue_comment", self.review_payload())
        payload = self.review_payload()
        payload["comment"] = {"id": 6002, "body": "/review", "author_association": "MEMBER"}
        second = self.register("issue_comment", payload)
        authorize = ReviewGitHubGateway.authorize_review_delivery

        def delayed_review(gateway: ReviewGitHubGateway, **lease: Any) -> object:
            snapshot = authorize(gateway, **lease)
            if lease["delivery_id"] != first:
                return snapshot
            github = _GitHub()
            github.head_sha = "c" * 40
            other = self.processor(github)
            self.assertIsNone(other.process_next(lease_owner="other"))
            with self.runtime.transaction() as connection:
                connection.execute(
                    "UPDATE review_agent.github_webhook_deliveries "
                    "SET lease_expires_at = last_heartbeat_at WHERE id = %s", (first,)
                )
            # A concurrent sweep owns the row but has not committed the recovery.
            with psycopg.connect(DSN) as writer, writer.transaction(force_rollback=True):
                recovered = webhook_deliveries.recover_expired_deliveries(
                    writer, limit=1, actor="sweep"
                )
                self.assertEqual([item.id for item in recovered], [first])
                self.assertIsNone(other.process_next(lease_owner="other"))
            admitted = other.process_next(lease_owner="other")
            assert admitted is not None
            self.assertEqual((admitted.delivery_id, admitted.status), (second, "accepted"))
            return snapshot

        with (
            patch.object(ReviewGitHubGateway, "authorize_review_delivery", delayed_review),
            patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract),
        ):
            late = self.processor().process_next(lease_owner="slow")
        self.assertEqual(late.reason if late else None, "delivery_lease_lost")
        with self.runtime.transaction() as connection:
            rows = connection.execute(
                "SELECT trigger_comment_id, status FROM review_agent.review_runs"
            ).fetchall()
        self.assertEqual(rows, [(6002, "running")])

    def test_review_admission_expires_after_its_deadline(self) -> None:
        self.enable_repository()
        expired_id = self.register("issue_comment", self.review_payload())
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.github_webhook_deliveries "
                "SET received_at = statement_timestamp() - interval '25 hours' WHERE id = %s",
                (expired_id,),
            )
        expired = self.processor().process_next(lease_owner="worker-expired")
        self.assertEqual(expired.status if expired else None, "failed")
        self.assertEqual(expired.reason if expired else None, "review_admission_expired")
        with self.runtime.transaction() as connection:
            expired_delivery = webhook_deliveries.get_delivery(connection, expired_id)
        self.assertIsNone(expired_delivery.normalized_payload)
        self.assertIsNotNone(expired_delivery.processed_at)

    def test_team_account_route_is_frozen_and_only_its_worker_can_claim(self) -> None:
        self.enable_repository()
        with self.runtime.transaction() as connection:
            actor_id = uuid4()
            connection.execute(
                "INSERT INTO review_agent.admin_users (id, email, hashed_password) VALUES (%s, 'routing@example.com', 'disabled-test-login')",
                (actor_id,),
            )
            team_id = connection.execute(
                "INSERT INTO review_agent.teams (name) VALUES ('Payments') RETURNING id"
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO review_agent.team_repositories (team_id, repository_id, assigned_by) "
                "SELECT %s, id, %s FROM review_agent.repositories WHERE provider_repository_id = 9001",
                (team_id, actor_id),
            )
            model_connection_id = connection.execute(
                "INSERT INTO review_agent.model_connections (runtime_key, name, team_id, state) "
                "VALUES ('payments', 'Payments account', %s, 'enabled') RETURNING id",
                (team_id,),
            ).fetchone()[0]
            connection.execute(
                "INSERT INTO review_agent.model_accounts (connection_id, provider, revision, identity_sha256) "
                "VALUES (%s, 'openai-codex', 7, %s)",
                (model_connection_id, "a" * 64),
            )
            connection.execute(
                "INSERT INTO review_agent.team_model_policies (team_id, connection_id, provider, model, reasoning_effort) "
                "VALUES (%s, %s, 'openai-codex', 'team-model', 'high')",
                (team_id, model_connection_id),
            )
        self.register("issue_comment", self.review_payload())
        with patch.object(
            app_processor.review_contract,
            "load_packaged_contract",
            return_value=self.contract,
        ):
            first = self.processor().process_next(lease_owner="webhook-1")
            self.assertIsNotNone(first.run_id if first else None)
            with self.runtime.transaction() as connection:
                frozen = postgres_review_runs.find_request_config(
                    connection, "github:issue-comment:6001"
                )
                self.assertEqual(frozen["model_route"]["team_id"], team_id)
                self.assertEqual(
                    frozen["model_route"]["connection_id"], model_connection_id
                )
                self.assertEqual(frozen["model_route"]["account_revision"], 7)
                self.assertEqual(
                    review_contract.queued_contract(frozen).model, "team-model"
                )
                connection.execute(
                    "UPDATE review_agent.team_model_policies SET connection_id = NULL, model = 'later-model', revision = revision + 1 WHERE team_id = %s",
                    (team_id,),
                )
                shared_claim = jobs.claim_next_job(
                    connection,
                    lease_owner="shared-worker",
                    lease_duration=timedelta(minutes=2),
                    priority_aging_interval=timedelta(minutes=15),
                )
                self.assertIsNone(shared_claim)
                connection.execute(
                    "UPDATE review_agent.model_connections SET state = 'disabled' WHERE id = %s",
                    (model_connection_id,),
                )
            self.register("issue_comment", self.review_payload())
            repeated = self.processor().process_next(lease_owner="webhook-2")
            self.assertEqual(repeated.run_id if repeated else None, first.run_id)
            with self.runtime.transaction() as connection:
                self.assertEqual(
                    postgres_review_runs.find_request_config(
                        connection, "github:issue-comment:6001"
                    ),
                    frozen,
                )
                self.assertIsNone(
                    jobs.claim_next_job(
                        connection,
                        lease_owner="team-worker",
                        lease_duration=timedelta(minutes=2),
                        priority_aging_interval=timedelta(minutes=15),
                        runtime_key="payments",
                    )
                )
                connection.execute(
                    "UPDATE review_agent.model_connections SET state = 'enabled' WHERE id = %s",
                    (model_connection_id,),
                )
                claimed = jobs.claim_next_job(
                    connection,
                    lease_owner="team-worker",
                    lease_duration=timedelta(minutes=2),
                    priority_aging_interval=timedelta(minutes=15),
                    runtime_key="payments",
                )
                self.assertEqual(
                    claimed.review_run_id if claimed else None, first.run_id
                )

    def test_admission_lock_failures_exhaust_the_attempt_budget(self) -> None:
        self.enable_repository()
        busy_id = self.register("issue_comment", self.review_payload())
        with (
            patch.object(
                app_processor.review_contract, "load_packaged_contract", return_value=self.contract
            ),
            patch.object(
                app_processor, "admit_review_in_transaction",
                side_effect=jobs.ReviewJobBusy("busy"),
            ),
        ):
            for expected in ("received", "received", "failed"):
                busy = self.processor().process_next(lease_owner="worker-busy")
                self.assertEqual(busy.status if busy else None, expected)
                self.assertEqual(busy.reason if busy else None, "review_admission_busy")
        with self.runtime.transaction() as connection:
            busy_delivery = webhook_deliveries.get_delivery(connection, busy_id)
        self.assertEqual(busy_delivery.attempt_count, 3)
        self.assertIsNone(busy_delivery.normalized_payload)

    def approve_automatic_installation(self) -> None:
        installation_delivery = self.register(
            "installation", self.installation_payload(selection="all")
        )
        installed = self.processor().process_next(lease_owner="worker-install")
        self.assertEqual(
            installed.delivery_id if installed else None,
            installation_delivery,
        )
        with self.runtime.transaction() as connection:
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

    def test_approved_all_repository_installation_activates_exact_repo_on_first_review(
        self,
    ) -> None:
        self.approve_automatic_installation()
        delivery_id = self.register("issue_comment", self.review_payload())

        with patch.object(
            app_processor.review_contract,
            "load_packaged_contract",
            return_value=self.contract,
        ):
            result = self.processor().process_next(lease_owner="worker-review")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "accepted")
        self.assertIsNotNone(result.run_id if result else None)
        self.assertEqual(
            self.tokens.repository_verifications,
            [(7001, 9001, "CCimen/review-agent")],
        )
        with self.runtime.transaction() as connection:
            access = github_app.get_repository_access_by_provider_id(
                connection, 9001
            )
        self.assertTrue(access.enabled)
        self.assertEqual(access.trigger_mode, github_app.TriggerMode.AUTOMATIC)
        self.assertEqual(access.profile_key, "default-standard")

    def test_automatic_activation_requires_a_permitted_sender(self) -> None:
        self.approve_automatic_installation()
        feedback = self.review_payload()
        comment = feedback["comment"]
        assert isinstance(comment, dict)
        comment.update(
            id=6002,
            body="/review false-positive F2 because Existing validation covers it.",
        )

        for payload in (self.review_payload(), feedback):
            delivery_id = self.register("issue_comment", payload)
            result = self.processor(_GitHub(permission="read")).process_next(
                lease_owner="worker-reader"
            )
            self.assertEqual(result.delivery_id if result else None, delivery_id)
            self.assertEqual(result.status if result else None, "rejected")
            self.assertEqual(result.reason if result else None, "sender_not_authorized")

        self.assertEqual(self.tokens.token_requests, [])
        with self.runtime.transaction() as connection:
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.repositories), "
                "(SELECT count(*) FROM review_agent.github_app_repository_access)"
            ).fetchone()
        self.assertEqual(counts, (0, 0))

    def test_requester_grant_lets_read_only_sender_activate_repo(self) -> None:
        self.approve_automatic_installation()
        with self.runtime.transaction() as connection:
            repository = registry.ensure_repository(connection, registry.RepositoryDefinition(
                provider="github", provider_repository_id=9001, full_name="CCimen/review-agent"))
            connection.execute("""INSERT INTO review_agent.repository_review_requesters
                (repository_id, github_user_id, github_login) VALUES (%s, 5001, 'ccimen')""",
                (repository.id,))
        self.register("issue_comment", self.review_payload())

        with patch.object(app_processor.review_contract, "load_packaged_contract",
                return_value=self.contract):
            result = self.processor(_GitHub(permission="read")).process_next(
                lease_owner="granted-reader"
            )

        self.assertEqual(result.status if result else None, "accepted")
        with self.runtime.transaction() as connection:
            enabled = github_app.get_repository_access_by_provider_id(connection, 9001).enabled
        self.assertTrue(enabled)

    def test_grant_revoked_during_automatic_activation_leaves_only_github_access(self) -> None:
        self.approve_automatic_installation()
        with self.runtime.transaction() as connection:
            repository = registry.ensure_repository(connection, registry.RepositoryDefinition(
                provider="github", provider_repository_id=9001, full_name="CCimen/review-agent"))
        check = review_requesters.is_allowed

        def revoke_after_check(connection: Any, **values: Any) -> bool:
            allowed = check(connection, **values)
            with psycopg.connect(DSN, autocommit=True) as other:
                other.execute("DELETE FROM review_agent.repository_review_requesters")
            return allowed

        def request(permission: str, comment_id: int) -> app_processor.ProcessingResult | None:
            with self.runtime.transaction() as connection:
                connection.execute("""INSERT INTO review_agent.repository_review_requesters
                    (repository_id, github_user_id, github_login) VALUES (%s, 5001, 'ccimen')""",
                    (repository.id,))
            payload = self.review_payload()
            comment = payload["comment"]
            assert isinstance(comment, dict)
            comment["id"] = comment_id
            self.register("issue_comment", payload)
            with (
                patch.object(review_requesters, "is_allowed", side_effect=revoke_after_check),
                patch.object(app_processor.review_contract, "load_packaged_contract",
                    return_value=self.contract),
            ):
                return self.processor(_GitHub(permission=permission)).process_next(
                    lease_owner=f"revoked-{permission}"
                )

        reader = request("read", 6001)
        self.assertEqual(reader.reason if reader else None, "sender_not_authorized")
        self.assertEqual(self.tokens.token_requests, [])
        with self.runtime.transaction() as connection:
            access = connection.execute(
                "SELECT count(*) FROM review_agent.github_app_repository_access"
            ).fetchone()
        self.assertEqual(access, (0,))

        writer = request("write", 6002)
        self.assertEqual(writer.status if writer else None, "accepted")
        with self.runtime.transaction() as connection:
            enabled = github_app.get_repository_access_by_provider_id(connection, 9001).enabled
        self.assertTrue(enabled)

    def activate_while_verifying(
        self, *changes: Callable[[psycopg.Connection[Any]], object]
    ) -> app_processor.ProcessingResult | None:
        """Commit one change before each GitHub verification of automatic activation."""
        verify = self.tokens.verify_installation_repository
        pending = list(changes)

        def verify_after_change(*args: Any) -> app_auth.VerifiedInstallationRepository:
            if pending:
                with self.runtime.transaction() as connection:
                    pending.pop(0)(connection)
            return verify(*args)

        with (
            patch.object(self.tokens, "verify_installation_repository", side_effect=verify_after_change),
            patch.object(app_processor.review_contract, "load_packaged_contract", return_value=self.contract),
        ):
            return self.processor().process_next(lease_owner="activating-worker")

    @staticmethod
    def remove_on_github(repository_id: int = 9001) -> Callable[[psycopg.Connection[Any]], object]:
        return lambda connection: github_app.remove_repository_access_for_installation(
            connection, provider_repository_id=repository_id, expected_provider_installation_id=7001,
            actor="github-app:test", reason="removed on GitHub",
        )

    @staticmethod
    def activate_elsewhere(connection: psycopg.Connection[Any]) -> object:
        installation = github_app.get_installation_by_provider_id(connection, 7001)
        access = github_app.grant_repository_access(
            connection, installation_id=installation.id, provider_repository_id=9001,
            full_name="CCimen/review-agent", actor="github-app:test", reason="other command",
            trigger_mode=github_app.TriggerMode.AUTOMATIC,
        )
        return github_app.enable_repository(
            connection, repository_id=access.repository_id, profile_key="default-standard",
            trigger_mode=github_app.TriggerMode.AUTOMATIC, actor="github-app:test",
            reason="other command",
        )

    @staticmethod
    def refused_by_github(_connection: psycopg.Connection[Any]) -> object:
        raise app_auth.GitHubAppTokenPermanent("repository is no longer installed")

    def test_lease_lost_during_automatic_activation_enables_nothing(self) -> None:
        self.approve_automatic_installation()
        delivery_id = self.register("issue_comment", self.review_payload())

        result = self.activate_while_verifying(lambda connection: connection.execute(
            "UPDATE review_agent.github_webhook_deliveries SET lease_expires_at = last_heartbeat_at WHERE id = %s",
            (delivery_id,),
        ))

        self.assertEqual(result.reason if result else None, "delivery_lease_lost")
        self.assertEqual(self.tokens.repository_verifications, [(7001, 9001, "CCimen/review-agent")])
        with self.runtime.transaction() as connection:
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.repositories), "
                "(SELECT count(*) FROM review_agent.github_app_repository_access)"
            ).fetchone()
        self.assertEqual(counts, (0, 0))

    def test_removal_during_automatic_activation_is_not_overwritten(self) -> None:
        self.approve_automatic_installation()
        with self.runtime.transaction() as connection:
            installation = github_app.get_installation_by_provider_id(connection, 7001)
            github_app.grant_repository_access(
                connection, installation_id=installation.id, provider_repository_id=9001,
                full_name="CCimen/review-agent", actor="github-app:test", reason="listed",
            )
        self.register("issue_comment", self.review_payload())

        result = self.activate_while_verifying(self.remove_on_github(), self.refused_by_github)

        with self.runtime.transaction() as connection:
            access = github_app.get_repository_access_by_provider_id(connection, 9001)
        self.assertEqual(access.access_state, github_app.RepositoryAccess.REMOVED)
        self.assertFalse(access.enabled)
        self.assertEqual(result.reason if result else None, "provider_authorization_denied")

    def test_removal_of_ungranted_repository_during_activation_enables_nothing(self) -> None:
        self.approve_automatic_installation()
        self.register("issue_comment", self.review_payload())

        result = self.activate_while_verifying(self.remove_on_github(), self.refused_by_github)

        with self.runtime.transaction() as connection:
            access = connection.execute(
                "SELECT count(*) FROM review_agent.github_app_repository_access"
            ).fetchone()
        self.assertEqual(access, (0,))
        self.assertEqual(result.reason if result else None, "provider_authorization_denied")

    def test_unrelated_removal_during_activation_admits_on_the_same_attempt(self) -> None:
        self.approve_automatic_installation()
        self.register("issue_comment", self.review_payload())

        # Another repository is removed, then another command enables this one.
        result = self.activate_while_verifying(self.remove_on_github(9002), self.activate_elsewhere)

        self.assertEqual(result.status if result else None, "accepted")
        self.assertEqual(len(self.tokens.repository_verifications), 2)

    def test_concurrent_activation_admits_the_waiting_delivery(self) -> None:
        self.approve_automatic_installation()
        delivery_id = self.register("issue_comment", self.review_payload())

        # Admission takes the other command's activation without asking GitHub again.
        result = self.activate_while_verifying(self.activate_elsewhere, self.refused_by_github)

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "accepted")
        self.assertEqual(len(self.tokens.repository_verifications), 1)

    def test_unapproved_all_repository_installation_does_not_verify_or_admit_repo(
        self,
    ) -> None:
        self.register("installation", self.installation_payload(selection="all"))
        self.processor().process_next(lease_owner="worker-install")
        delivery_id = self.register("issue_comment", self.review_payload())

        result = self.processor().process_next(lease_owner="worker-review")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "rejected")
        self.assertEqual(result.reason if result else None, "repository_not_authorized")
        self.assertEqual(self.tokens.repository_verifications, [])
        with self.runtime.transaction() as connection:
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.repositories), "
                "(SELECT count(*) FROM review_agent.review_runs)"
            ).fetchone()
        self.assertEqual(counts, (0, 0))

    def test_review_acknowledgement_failure_keeps_durable_admission_accepted(
        self,
    ) -> None:
        self.enable_repository()
        delivery_id = self.register("issue_comment", self.review_payload())

        with patch.object(
            app_processor.review_contract,
            "load_packaged_contract",
            return_value=self.contract,
        ):
            result = self.processor(
                acknowledgement_failure=True
            ).process_next(lease_owner="worker-ack-failure")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "accepted")
        self.assertIsNotNone(result.run_id if result else None)
        self.assertIsNotNone(result.job_id if result else None)
        with self.runtime.transaction() as connection:
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
        self.assertEqual(delivery.status, webhook_deliveries.DeliveryStatus.ACCEPTED)
        self.assertEqual(counts, (1, 1))
        self.assertEqual(self.feedback_github.reactions, [])

    def test_lost_gateway_lease_stops_without_terminalizing_or_admitting(self) -> None:
        self.enable_repository()
        delivery_id = self.register("issue_comment", self.review_payload())

        result = self.processor(gateway=_RejectedGateway()).process_next(
            lease_owner="worker-1"
        )

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "processing")
        self.assertEqual(result.reason if result else None, "delivery_lease_lost")
        with self.runtime.transaction() as connection:
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
        self.assertEqual(delivery.status, webhook_deliveries.DeliveryStatus.PROCESSING)
        self.assertEqual(counts, (0, 0))

    def test_review_gateway_protocol_failure_terminalizes_without_admitting(
        self,
    ) -> None:
        self.enable_repository()
        delivery_id = self.register("issue_comment", self.review_payload())

        with self.assertLogs(app_processor.logger.name, level="WARNING") as logs:
            result = self.processor(gateway=_ProtocolFailureGateway()).process_next(
                lease_owner="worker-1"
            )

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "failed")
        self.assertEqual(
            result.reason if result else None, "github_gateway_invalid_response"
        )
        with self.runtime.transaction() as connection:
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
        self.assertEqual(delivery.attempt_count, 1)
        self.assertEqual(delivery.failure_code, "github_gateway_invalid_response")
        self.assertIsNone(delivery.normalized_payload)
        self.assertEqual(counts, (0, 0))
        self.assertIn(
            f"GitHub gateway protocol failure for delivery {delivery_id}: "
            "GitHubGatewayProtocolError",
            "\n".join(logs.output),
        )

    def test_feedback_gateway_protocol_failure_terminalizes_before_recording(
        self,
    ) -> None:
        self.enable_repository()
        payload = self.review_payload()
        comment = payload["comment"]
        assert isinstance(comment, dict)
        comment["body"] = (
            "/review false-positive F2 because Existing validation covers it."
        )
        delivery_id = self.register("issue_comment", payload)

        result = self.processor(
            gateway=_FeedbackAuthorizationProtocolFailureGateway()
        ).process_next(lease_owner="worker-feedback-protocol")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "failed")
        self.assertEqual(
            result.reason if result else None, "github_gateway_invalid_response"
        )
        with self.runtime.transaction() as connection:
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
            feedback_count = connection.execute(
                "SELECT count(*) FROM review_agent.processed_feedback_events"
            ).fetchone()
        self.assertEqual(delivery.attempt_count, 1)
        self.assertEqual(delivery.failure_code, "github_gateway_invalid_response")
        self.assertIsNone(delivery.normalized_payload)
        self.assertEqual(feedback_count, (0,))

    def test_feedback_acknowledgement_protocol_failure_accepts_recorded_feedback(
        self,
    ) -> None:
        self.enable_repository()
        payload = self.review_payload()
        comment = payload["comment"]
        assert isinstance(comment, dict)
        comment["body"] = (
            "/review false-positive F2 because Existing validation covers it."
        )
        delivery_id = self.register("issue_comment", payload)

        with self.assertLogs(app_processor.logger.name, level="WARNING") as logs:
            result = self.processor(
                feedback_acknowledgement_protocol_failure=True
            ).process_next(lease_owner="worker-feedback-ack-protocol")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "accepted")
        self.assertIsNone(result.reason if result else None)
        self.assertIsNone(
            self.processor().process_next(lease_owner="worker-feedback-retry")
        )
        with self.runtime.transaction() as connection:
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
            feedback_count = connection.execute(
                "SELECT count(*) FROM review_agent.processed_feedback_events"
            ).fetchone()
        self.assertEqual(delivery.attempt_count, 1)
        self.assertIsNone(delivery.failure_code)
        self.assertIsNone(delivery.normalized_payload)
        self.assertEqual(feedback_count, (1,))
        self.assertIn(
            f"Feedback for delivery {delivery_id} was recorded without a "
            "GitHub acknowledgement: GitHubGatewayProtocolError",
            "\n".join(logs.output),
        )

    def test_mismatched_sender_and_cross_repository_head_reject(self) -> None:
        self.enable_repository()
        unauthorized_id = self.register("issue_comment", self.review_payload())
        unauthorized = self.processor(_GitHub(permission_user_id=9999)).process_next(
            lease_owner="worker-1"
        )
        fork_id = self.register("issue_comment", self.review_payload())
        fork = self.processor(_GitHub(head_repository_id=9002)).process_next(
            lease_owner="worker-2"
        )

        self.assertEqual(
            unauthorized.delivery_id if unauthorized else None, unauthorized_id
        )
        self.assertEqual(
            unauthorized.reason if unauthorized else None, "sender_not_authorized"
        )
        self.assertEqual(fork.delivery_id if fork else None, fork_id)
        self.assertEqual(fork.reason if fork else None, "fork_source_not_supported")

    def test_provider_denials_terminalize_while_rate_limits_retry(self) -> None:
        self.enable_repository()
        for kind, expected_status, expected_reason in (
            ("unauthorized", "rejected", "provider_authorization_denied"),
            ("forbidden", "rejected", "provider_authorization_denied"),
            ("rate_limited", "received", "github_read_unavailable"),
        ):
            with self.subTest(kind=kind):
                delivery_id = self.register("issue_comment", self.review_payload())
                result = self.processor(
                    _GitHub(
                        request_error=GitHubReadError(
                            kind,
                            "provider failure",
                            retryable=kind == "rate_limited",
                        )
                    )
                ).process_next(lease_owner=f"worker-{kind}")
                self.assertEqual(result.delivery_id if result else None, delivery_id)
                self.assertEqual(result.status if result else None, expected_status)
                self.assertEqual(result.reason if result else None, expected_reason)

    def test_revocation_during_github_io_cannot_commit_a_run(self) -> None:
        self.enable_repository()
        delivery_id = self.register("issue_comment", self.review_payload())

        def revoke() -> None:
            with psycopg.connect(DSN) as connection:
                with connection.transaction():
                    row = connection.execute(
                        "SELECT repository_id "
                        "FROM review_agent.github_app_repository_access"
                    ).fetchone()
                    assert row is not None
                    github_app.disable_repository(
                        connection,
                        repository_id=row[0],
                        actor="operator:test",
                        reason="revoke during provider read",
                    )

        with patch.object(
            app_processor.review_contract,
            "load_packaged_contract",
            return_value=self.contract,
        ):
            result = self.processor(_GitHub(before_pull=revoke)).process_next(
                lease_owner="worker-1"
            )

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.reason if result else None, "repository_not_authorized")
        with self.runtime.transaction() as connection:
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
        self.assertEqual(counts, (0, 0))

    def test_provider_cooldown_survives_processor_restart_without_extra_attempts(self) -> None:
        self.enable_repository()
        delivery_id = self.register("issue_comment", self.review_payload())
        retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        gateway = Mock(spec=ReviewGitHubGateway)
        gateway.authorize_review_delivery.side_effect = GitHubGatewayRetryable(
            "github_read_unavailable", retry_at=retry_at,
        )
        result = self.processor(gateway=gateway).process_next(lease_owner="worker-1")
        self.assertEqual(result.reason if result else None, "github_read_unavailable")
        for _ in range(3):
            self.assertIsNone(self.processor(gateway=gateway).process_next(lease_owner="restarted"))
        gateway.authorize_review_delivery.assert_called_once()
        with self.runtime.transaction() as connection:
            stored = webhook_deliveries.get_delivery(connection, delivery_id)
            self.assertEqual(stored.attempt_count, 1)
            self.assertEqual(stored.available_at, retry_at)
            self.assertIsNotNone(stored.normalized_payload)
            connection.execute(
                "UPDATE review_agent.github_webhook_deliveries "
                "SET available_at = statement_timestamp() WHERE id = %s", (delivery_id,),
            )
        with patch.object(
            app_processor.review_contract, "load_packaged_contract", return_value=self.contract,
        ):
            admitted = self.processor().process_next(lease_owner="restarted")
        self.assertIsNotNone(admitted.run_id if admitted else None)

    def test_cooldown_wakes_at_admission_expiry_without_an_early_provider_retry(self) -> None:
        self.enable_repository()
        delivery_id = self.register("issue_comment", self.review_payload())
        gateway = Mock(spec=ReviewGitHubGateway)
        gateway.authorize_review_delivery.side_effect = GitHubGatewayRetryable(
            "github_read_unavailable", retry_at=datetime.now(timezone.utc) + timedelta(days=30),
        )
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.github_webhook_deliveries "
                "SET received_at = statement_timestamp() - INTERVAL '23 hours' WHERE id = %s",
                (delivery_id,),
            )
        self.processor(gateway=gateway).process_next(lease_owner="worker")
        with self.runtime.transaction() as connection:
            stored = webhook_deliveries.get_delivery(connection, delivery_id)
            self.assertEqual(stored.available_at, stored.received_at + timedelta(hours=24))
            connection.execute(
                "UPDATE review_agent.github_webhook_deliveries "
                "SET received_at = statement_timestamp() - INTERVAL '25 hours', "
                "available_at = statement_timestamp() WHERE id = %s", (delivery_id,),
            )
        expired = self.processor(gateway=gateway).process_next(lease_owner="restarted")
        self.assertEqual(expired.reason if expired else None, "review_admission_expired")
        gateway.authorize_review_delivery.assert_called_once()

    def test_queue_pressure_retries_without_leaving_a_run(self) -> None:
        self.enable_repository()
        delivery_id = self.register("issue_comment", self.review_payload())
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.github_webhook_deliveries "
                "SET received_at = statement_timestamp() - interval '2 hours' WHERE id = %s",
                (delivery_id,),
            )

        with (
            patch.object(
                app_processor.review_contract,
                "load_packaged_contract",
                return_value=self.contract,
            ),
            patch.object(
                app_processor,
                "admit_review_in_transaction",
                side_effect=jobs.ReviewQueueFull("full"),
            ),
        ):
            delayed = self.processor(capacity_retry_delay=timedelta(minutes=5))
            waiting = delayed.process_next(lease_owner="worker-delayed")
            self.assertEqual(waiting.status if waiting else None, "received")
            self.assertIsNone(delayed.process_next(lease_owner="worker-too-soon"))
            with self.runtime.transaction() as connection:
                connection.execute(
                    "UPDATE review_agent.github_webhook_deliveries "
                    "SET available_at = statement_timestamp() WHERE id = %s",
                    (delivery_id,),
                )
            for attempt in range(4):
                result = self.processor().process_next(lease_owner=f"worker-{attempt}")
                self.assertEqual(result.status if result else None, "received")

        self.assertEqual(result.delivery_id if result else None, delivery_id)
        self.assertEqual(result.status if result else None, "received")
        self.assertEqual(result.reason if result else None, "review_waiting_for_capacity")
        with self.runtime.transaction() as connection:
            delivery = webhook_deliveries.get_delivery(connection, delivery_id)
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
        self.assertIsNotNone(delivery.normalized_payload)
        self.assertEqual(delivery.attempt_count, 0)
        self.assertEqual(counts, (0, 0))

        with patch.object(
            app_processor.review_contract, "load_packaged_contract", return_value=self.contract
        ):
            admitted = self.processor().process_next(lease_owner="worker-after-restart")
            self.assertEqual(admitted.status if admitted else None, "accepted")
            self.assertIsNone(self.processor().process_next(lease_owner="worker-next"))
        with self.runtime.transaction() as connection:
            counts = connection.execute(
                "SELECT (SELECT count(*) FROM review_agent.review_runs), "
                "(SELECT count(*) FROM review_agent.review_jobs)"
            ).fetchone()
        self.assertEqual(counts, (1, 1))


if __name__ == "__main__":
    unittest.main()
