from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import cast
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from review_agent.github.gateway import (  # noqa: E402
    AuthorizedFeedback,
    AuthorizedReviewSnapshot,
    GitHubGatewayProtocolError,
    GitHubGatewayRejected,
    GitHubGatewayRetryable,
    OperatorAppStatus,
    OperatorSmokeResult,
    ReviewSourceRequest,
    ReviewGitHubGateway,
)
from review_agent.github import gateway_client  # noqa: E402
from review_agent.github.gateway_client import (  # noqa: E402
    ReviewGitHubGatewayClient,
)
from review_agent.domain.review import ReviewPurpose  # noqa: E402
from review_agent.github.source import ReviewPullSource  # noqa: E402
from review_agent.github.publication_gateway import (  # noqa: E402
    ReviewPublicationGateway,
)
from review_agent.github.publication import (  # noqa: E402
    GitHubPublicationError,
    InlineReviewComment,
    IssueComment,
    PullRequestReview,
    PullRequestReviewComment,
    PullRequestState,
)
from review_agent.postgres.runtime import PostgreSQLRuntime  # noqa: E402
from review_agent.code_graph.contract import GraphIdentity  # noqa: E402
from review_agent.cli import github_gateway  # noqa: E402


class _Runtime:
    def readiness(self) -> object:
        return object()


class _Gateway:
    def __init__(self) -> None:
        self.expire_idle_sources = Mock()
        self.calls: list[dict[str, object]] = []
        self.source_calls: list[dict[str, object]] = []
        self.feedback_calls: list[dict[str, object]] = []
        self.review_acknowledgement_calls: list[dict[str, object]] = []
        self.acknowledgement_calls: list[dict[str, object]] = []
        self.failure: Exception | None = None
        self.operator_smoke_calls: list[dict[str, object]] = []

    def authorize_review_delivery(self, **values: object) -> AuthorizedReviewSnapshot:
        self.calls.append(values)
        if self.failure is not None:
            raise self.failure
        return AuthorizedReviewSnapshot(
            provider_installation_id=7001,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
            comment_id=6001,
            sender_login="ccimen",
            base_sha="b" * 40,
            head_sha="a" * 40,
        )

    def read_review_source(self, request: ReviewSourceRequest) -> ReviewPullSource | bytes:
        self.source_calls.append(
            {
                "run_id": request.run_id,
                "job_id": request.job_id,
                "lease_generation": request.lease_generation,
            }
        )
        if self.failure is not None:
            raise self.failure
        if request.operation == "archive":
            return b"bounded archive bytes"
        if request.operation == "large_diff":
            return b"bounded comparison bytes"
        return ReviewPullSource(
            repository="CCimen/review-agent",
            pr_number=42,
            payload={"state": "open"},
        )

    def authorize_feedback_delivery(self, **values: object) -> AuthorizedFeedback:
        self.feedback_calls.append(values)
        if self.failure is not None:
            raise self.failure
        return AuthorizedFeedback(
            provider_installation_id=7001,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
            comment_id=6001,
            sender_id=5001,
            sender_login="ccimen",
            author_association="MEMBER",
            authorization_version="sha256:" + ("a" * 64),
        )

    def acknowledge_feedback(self, **values: object) -> bool:
        self.acknowledgement_calls.append(values)
        if self.failure is not None:
            raise self.failure
        return True

    def acknowledge_review(self, **values: object) -> bool:
        self.review_acknowledgement_calls.append(values)
        if self.failure is not None:
            raise self.failure
        return True

    def operator_status(self) -> OperatorAppStatus:
        if self.failure is not None:
            raise self.failure
        return OperatorAppStatus(
            provider_app_id=1234,
            slug="review-agent-test",
            owner="CCimen",
            permissions=(
                ("contents", "read"),
                ("issues", "write"),
                ("pull_requests", "write"),
            ),
            events=("issue_comment",),
        )

    def operator_smoke(self, **values: object) -> OperatorSmokeResult:
        self.operator_smoke_calls.append(values)
        if self.failure is not None:
            raise self.failure
        return OperatorSmokeResult(
            repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
            base_sha="b" * 40,
            head_sha="a" * 40,
            publication_permission=True,
        )


class GitHubGatewayEntrypointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = github_gateway
        self.gateway = _Gateway()
        self.publication_gateway = Mock()
        self.publication_gateway.execute.return_value = "review-agent[bot]"
        self.server, self.base_url = self._serve(max_concurrent_requests=2)

    def _serve(self, *, max_concurrent_requests: int) -> tuple[github_gateway.GatewayServer, str]:
        server = self.module.GatewayServer(
            ("127.0.0.1", 0),
            gateway=cast(ReviewGitHubGateway, self.gateway),
            publication_gateway=cast(
                ReviewPublicationGateway, self.publication_gateway
            ),
            runtime=cast(PostgreSQLRuntime, _Runtime()),
            max_concurrent_requests=max_concurrent_requests,
            operator_key="operator-test-key",
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        host, port = server.server_address
        return server, f"http://{host}:{port}"

    def test_idle_gateway_sweeps_source_caches_without_sweeping_each_request(self) -> None:
        with patch.object(self.module, "monotonic", return_value=self.module.monotonic() + 31):
            self.server.service_actions()
            self.server.service_actions()
        self.gateway.expire_idle_sources.assert_called_once()

    def test_fixed_http_operation_round_trips_only_delivery_lease_identity(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)

        result = client.authorize_review_delivery(
            delivery_id=31,
            lease_owner="github-app:worker-1",
            lease_generation=4,
        )

        self.assertEqual(result.provider_repository_id, 9001)
        self.assertEqual(
            self.gateway.calls,
            [
                {
                    "delivery_id": 31,
                    "lease_owner": "github-app:worker-1",
                    "lease_generation": 4,
                }
            ],
        )

    def test_operator_routes_require_the_operator_key_and_remain_read_only(self) -> None:
        without_key = ReviewGitHubGatewayClient(self.base_url)
        with self.assertRaises(GitHubGatewayProtocolError):
            without_key.operator_status()

        client = ReviewGitHubGatewayClient(
            self.base_url,
            operator_key="operator-test-key",
        )
        status = client.operator_status()
        smoke = client.operator_smoke(
            repository="CCimen/review-agent",
            pr_number=42,
        )

        self.assertEqual(status.provider_app_id, 1234)
        self.assertEqual(smoke.repository_id, 9001)
        self.assertTrue(smoke.publication_permission)
        self.assertEqual(
            self.gateway.operator_smoke_calls,
            [{"repository": "CCimen/review-agent", "pr_number": 42}],
        )

    def test_operator_http_routes_reject_missing_or_wrong_bearer_token(self) -> None:
        requests = []
        for authorization in (None, "Bearer not-the-key"):
            status_headers = {}
            smoke_headers = {"Content-Type": "application/json"}
            if authorization is not None:
                status_headers["Authorization"] = authorization
                smoke_headers["Authorization"] = authorization
            requests.extend(
                (
                    urllib.request.Request(
                        f"{self.base_url}/v1/operator/status",
                        method="GET",
                        headers=status_headers,
                    ),
                    urllib.request.Request(
                        f"{self.base_url}/v1/operator/smoke",
                        data=b'{"repository":"CCimen/review-agent","pr_number":42}',
                        method="POST",
                        headers=smoke_headers,
                    ),
                )
            )

        for request in requests:
            with self.subTest(path=request.full_url):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(request)
                self.assertEqual(raised.exception.code, 401)
                raised.exception.close()
        self.assertEqual(self.gateway.operator_smoke_calls, [])

    def test_unknown_request_field_is_rejected_before_gateway_execution(self) -> None:
        request = urllib.request.Request(
            f"{self.base_url}/v1/review-deliveries/authorize",
            data=json.dumps(
                {
                    "delivery_id": 31,
                    "lease_owner": "worker",
                    "lease_generation": 4,
                    "provider_url": "https://example.invalid",
                }
            ).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )

        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)

        self.assertEqual(raised.exception.code, 400)
        self.assertEqual(self.gateway.calls, [])
        raised.exception.close()

    @contextmanager
    def _wait_for_transfer_release(self, server: github_gateway.GatewayServer) -> Iterator[None]:
        # The client can finish reading the response before the handler's
        # finally block returns the transfer slots.
        released = threading.Event()
        release = server.release_transfer

        def release_and_signal(slots: int) -> None:
            release(slots)
            released.set()

        with patch.object(server, "release_transfer", release_and_signal):
            yield
            self.assertTrue(released.wait(5), "gateway did not release the transfer")

    def test_bulk_transfers_are_exclusive_with_archives_but_leave_room_for_pull_reads(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)
        identity = GraphIdentity(51, 61, 7)

        def comparison() -> bytes:
            return client.get_large_review_diff(run_id=51, job_id=61, lease_generation=7)

        with self._wait_for_transfer_release(self.server):
            self.assertEqual(client.get_code_graph_archive(identity), b"bounded archive bytes")
        with self._wait_for_transfer_release(self.server):
            self.assertEqual(comparison(), b"bounded comparison bytes")
        slot = self.server.acquire_transfer(archive=False)
        self.assertTrue(slot)
        try:
            with self.assertRaises(GitHubGatewayRetryable) as archive_busy:
                client.get_code_graph_archive(identity)
            self.assertEqual(archive_busy.exception.reason, "code_graph_archive_busy")
            with self.assertRaises(GitHubGatewayRetryable) as comparison_busy:
                comparison()
            self.assertEqual(comparison_busy.exception.reason, "large_diff_busy")
            pull = client.get_review_pull(run_id=51, job_id=61, lease_generation=7)
            self.assertEqual(pull.repository, "CCimen/review-agent")
        finally:
            self.server.release_transfer(slot)
        self.assertEqual(client.get_code_graph_archive(identity), b"bounded archive bytes")

    def test_archive_needs_the_entire_budget_even_when_another_comparison_fits(self) -> None:
        server, url = self._serve(max_concurrent_requests=4)
        client = ReviewGitHubGatewayClient(url)
        identity = GraphIdentity(51, 61, 7)
        slot = server.acquire_transfer(archive=False)
        self.assertTrue(slot)
        try:
            with self._wait_for_transfer_release(server):
                self.assertEqual(
                    client.get_large_review_diff(run_id=51, job_id=61, lease_generation=7),
                    b"bounded comparison bytes",
                )
            with self.assertRaises(GitHubGatewayRetryable) as busy:
                client.get_code_graph_archive(identity)
            self.assertEqual(busy.exception.reason, "code_graph_archive_busy")
        finally:
            server.release_transfer(slot)
        self.assertEqual(client.get_code_graph_archive(identity), b"bounded archive bytes")

    def test_source_route_accepts_only_run_and_worker_lease_identity(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)

        result = client.get_review_pull(
            run_id=51,
            job_id=61,
            lease_generation=7,
        )

        self.assertEqual(result.repository, "CCimen/review-agent")
        self.assertEqual(
            self.gateway.source_calls,
            [{"run_id": 51, "job_id": 61, "lease_generation": 7}],
        )

        for path in ("docs/ ", "docs/a.md "):
            with self.subTest(path=path), self.assertRaisesRegex(
                GitHubGatewayProtocolError, "HTTP status 400"
            ):
                client.get_review_file_page(
                    run_id=51, job_id=61, lease_generation=7, purpose=ReviewPurpose.DOCUMENTATION,
                    path=path, side="head", start_line=1, max_lines=1, max_chars=1000,
                )

        request = urllib.request.Request(
            f"{self.base_url}/v1/review-sources/read",
            data=json.dumps(
                {
                    "operation": "pull",
                    "run_id": 51,
                    "job_id": 61,
                    "lease_generation": 7,
                    "repository": "other/repository",
                }
            ).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        self.assertEqual(raised.exception.code, 400)
        raised.exception.close()
        self.assertEqual(len(self.gateway.source_calls), 1)

    def test_feedback_routes_round_trip_only_lease_identity_and_fixed_status(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)

        authorized = client.authorize_feedback_delivery(
            delivery_id=32,
            lease_owner="worker-feedback",
            lease_generation=5,
        )
        acknowledged = client.acknowledge_feedback(
            delivery_id=32,
            lease_owner="worker-feedback",
            lease_generation=5,
            status="recorded",
        )

        self.assertEqual(authorized.sender_id, 5001)
        self.assertTrue(acknowledged)
        self.assertEqual(
            self.gateway.feedback_calls,
            [
                {
                    "delivery_id": 32,
                    "lease_owner": "worker-feedback",
                    "lease_generation": 5,
                }
            ],
        )
        self.assertEqual(
            self.gateway.acknowledgement_calls,
            [
                {
                    "delivery_id": 32,
                    "lease_owner": "worker-feedback",
                    "lease_generation": 5,
                    "status": "recorded",
                }
            ],
        )

    def test_review_acknowledgement_round_trips_only_admitted_run_identity(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)

        acknowledged = client.acknowledge_review(run_id=51)

        self.assertTrue(acknowledged)
        self.assertEqual(
            self.gateway.review_acknowledgement_calls,
            [
                {"run_id": 51}
            ],
        )

    def test_publication_route_uses_only_durable_lease_identity(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)

        login = client.for_publication(
            publication_id=71,
            lease_owner="publisher-1",
            lease_generation=3,
        ).current_user_login()

        self.assertEqual(login, "review-agent[bot]")
        request = self.publication_gateway.execute.call_args.args[0]
        self.assertEqual(request.scope_kind, "publication")
        self.assertEqual(request.scope_id, 71)
        self.assertEqual(request.lease_owner, "publisher-1")
        self.assertEqual(request.lease_generation, 3)
        self.assertEqual(request.operation, "current_user")

    def test_posted_publication_route_has_narrow_durable_identity(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)
        self.publication_gateway.execute.return_value = []

        comments = client.for_posted_publication(
            publication_id=71
        ).list_issue_comments(
            "CCimen/review-agent", 42, max_pages=1, newest_first=False
        )

        self.assertEqual(comments, [])
        request = self.publication_gateway.execute.call_args.args[0]
        self.assertEqual(request.scope_kind, "posted_publication")
        self.assertEqual(request.scope_id, 71)
        self.assertIsNone(request.lease_owner)
        self.assertIsNone(request.lease_generation)
        self.assertEqual(request.operation, "list_issue_comments")

    def test_publication_comments_preserve_unicode_within_the_byte_limit(self) -> None:
        gateway = ReviewGitHubGatewayClient(self.base_url).for_posted_publication(
            publication_id=71
        )
        comment = IssueComment(81, "å🙂" * 100 + "\ud800", "review-agent[bot]")
        self.publication_gateway.execute.return_value = [comment]
        with patch.object(gateway_client, "_MAX_PUBLICATION_RESPONSE_BYTES", 1024):
            self.assertEqual(
                gateway.list_issue_comments("CCimen/review-agent", 42), [comment]
            )
            self.publication_gateway.execute.return_value = [
                comment, IssueComment(82, comment.body, comment.author_login)
            ]
            with self.assertRaisesRegex(
                GitHubPublicationError, "github_gateway_invalid_response"
            ):
                gateway.list_issue_comments("CCimen/review-agent", 42)

    def test_publication_operations_round_trip_through_http_codec(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)
        gateway = client.for_publication(
            publication_id=71,
            lease_owner="publisher-1",
            lease_generation=3,
        )
        comment = IssueComment(81, "body", "review-agent[bot]")
        review = PullRequestReview(
            91, "review", "review-agent[bot]", "a" * 40, "COMMENTED"
        )
        review_comment = PullRequestReviewComment(
            101,
            91,
            "finding",
            "review-agent[bot]",
            "src/app.py",
            "a" * 40,
            12,
            "RIGHT",
            None,
            None,
        )
        cases = (
            (
                PullRequestState("open", False, "b" * 40, "a" * 40),
                lambda: gateway.get_pull_request("CCimen/review-agent", 42),
            ),
            (
                [comment],
                lambda: gateway.list_issue_comments(
                    "CCimen/review-agent", 42, max_pages=2, newest_first=True
                ),
            ),
            (
                comment,
                lambda: gateway.update_issue_comment(
                    "CCimen/review-agent", 81, "body"
                ),
            ),
            (
                comment,
                lambda: gateway.create_issue_comment(
                    "CCimen/review-agent", 42, "body"
                ),
            ),
            (
                None,
                lambda: gateway.delete_issue_comment("CCimen/review-agent", 81),
            ),
            (
                review,
                lambda: gateway.create_pull_request_review(
                    "CCimen/review-agent",
                    42,
                    commit_id="a" * 40,
                    body="review",
                    comments=(
                        InlineReviewComment(
                            path="src/app.py",
                            body="finding",
                            line=12,
                            side="RIGHT",
                        ),
                    ),
                ),
            ),
            (
                [review_comment],
                lambda: gateway.list_pull_request_review_comments(
                    "CCimen/review-agent", 42, max_pages=2
                ),
            ),
        )

        for provider_result, call in cases:
            with self.subTest(result_type=type(provider_result).__name__):
                self.publication_gateway.execute.return_value = provider_result
                result = call()
                self.assertEqual(result, provider_result)

    def test_publication_route_rejects_caller_selected_repository(self) -> None:
        request = urllib.request.Request(
            f"{self.base_url}/v1/review-publications/execute",
            data=json.dumps(
                {
                    "scope_kind": "publication",
                    "scope_id": 71,
                    "lease_owner": "publisher-1",
                    "lease_generation": 3,
                    "operation": "current_user",
                    "repository": "other/repository",
                }
            ).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )

        with self.assertRaises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)

        self.assertEqual(raised.exception.code, 400)
        raised.exception.close()
        self.publication_gateway.execute.assert_not_called()

    def test_retryable_gateway_failure_remains_typed_at_client(self) -> None:
        retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        self.gateway.failure = GitHubGatewayRetryable(
            "github_read_unavailable", retry_at=retry_at,
        )
        client = ReviewGitHubGatewayClient(self.base_url)

        with self.assertRaises(GitHubGatewayRetryable) as raised:
            client.authorize_review_delivery(
                delivery_id=31,
                lease_owner="worker",
                lease_generation=4,
            )

        self.assertEqual(raised.exception.reason, "github_read_unavailable")
        self.assertEqual(raised.exception.retry_at, retry_at)

    def test_rejected_gateway_failure_remains_typed_at_client(self) -> None:
        self.gateway.failure = GitHubGatewayRejected("delivery_lease_lost")
        client = ReviewGitHubGatewayClient(self.base_url)

        with self.assertRaises(GitHubGatewayRejected) as raised:
            client.authorize_review_delivery(
                delivery_id=31,
                lease_owner="worker",
                lease_generation=4,
            )

        self.assertEqual(raised.exception.reason, "delivery_lease_lost")

    def test_unexpected_http_status_is_a_retryable_protocol_failure(self) -> None:
        client = ReviewGitHubGatewayClient(self.base_url)

        with (
            patch.object(
                gateway_client,
                "AUTHORIZE_REVIEW_DELIVERY_PATH",
                "/wrong-version",
            ),
            self.assertRaises(GitHubGatewayProtocolError),
        ):
            client.authorize_review_delivery(
                delivery_id=31,
                lease_owner="worker",
                lease_generation=4,
            )

    def test_private_key_loader_remains_file_only_and_rejects_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            key = Path(temp) / "app.pem"
            key.write_text("private-key-pem", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"REVIEW_AGENT_GITHUB_APP_PRIVATE_KEY_FILE": str(key)},
                clear=False,
            ):
                self.assertEqual(self.module._private_key(), "private-key-pem")

            link = Path(temp) / "key-link.pem"
            link.symlink_to(key)
            with patch.dict(
                os.environ,
                {"REVIEW_AGENT_GITHUB_APP_PRIVATE_KEY_FILE": str(link)},
                clear=False,
            ):
                with self.assertRaises(self.module.GitHubGatewayConfigurationError):
                    self.module._private_key()


if __name__ == "__main__":
    unittest.main()
