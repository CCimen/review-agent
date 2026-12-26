from __future__ import annotations

import email.message
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import IncompleteRead
import io
import json
from contextlib import nullcontext
from pathlib import Path
import sys
from types import SimpleNamespace
from threading import Barrier
import unittest
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from unittest.mock import Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from review_agent.domain.publication import CheckRunDelivery, PublicationPartType
from review_agent.domain.review import ReviewPurpose
from review_agent.github import gateway as gateway_module
from review_agent.github import (
    publication as publication_module,
    publication_gateway as publication_gateway_module,
)
from review_agent.github.gateway import (
    FeedbackAcknowledgementRequest,
    GitHubGatewayProtocolError,
    GitHubGatewayRejected,
    GitHubGatewayRetryable,
    ReviewAcknowledgementRequest,
    ReviewGitHubGateway,
    ReviewSourceRequest,
)
from review_agent.github.gateway_client import (
    AuthorizedPublicationGateway,
    ReviewGitHubGatewayClient,
)
from review_agent.github.publication import (
    GitHubPublicationAuthorityLost,
    GitHubPublicationError,
    GitHubIssueCommentGateway,
    IssueComment,
)
from review_agent.github.publication_gateway import (
    PublicationGatewayRequest,
    ReviewPublicationGateway,
)
from review_agent.github.source import (
    GitHubSourceError,
    ReviewComparison,
    ReviewFilePage,
    ReviewFilePatch,
    ReviewPullIdentity,
    ReviewPullSource,
    read_review_comparison,
    read_review_pull,
)
from review_agent.postgres import documentation_reviews, github_app, jobs, publications, review_runs
from review_agent.code_graph.contract import (
    GraphIdentity,
    GraphPolicy,
    GraphSubject,
)
from review_agent.github.client import (
    GitHubReadClient,
    GitHubReadError,
    PullSnapshot,
)


class _Response:
    def __init__(
        self,
        body: bytes,
        *,
        status: int = 200,
        headers: email.message.Message | None = None,
    ) -> None:
        self._body = body
        self.status = status
        self.headers = headers or email.message.Message()

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, limit: int = -1) -> bytes:
        return self._body if limit < 0 else self._body[:limit]


class _RedirectResponse(urllib.response.addinfourl):
    msg = "Redirect"

    def __init__(self, url: str, location: str, status: int) -> None:
        headers = email.message.Message()
        headers["Location"] = location
        super().__init__(io.BytesIO(), headers, url, status)


class _RedirectingTransport:
    def __init__(self, location: str, status: int) -> None:
        self.location = location
        self.status = status
        self.requests: list[urllib.request.Request] = []

    def open(self, request: urllib.request.Request) -> _RedirectResponse:
        self.requests.append(request)
        if len(self.requests) > 1:
            raise AssertionError("credentialed redirect performed a second request")
        return _RedirectResponse(request.full_url, self.location, self.status)


class _Opener(urllib.request.OpenerDirector):
    def __init__(self, body: bytes, *, status: int = 200) -> None:
        super().__init__()
        self.body = body
        self.status = status
        self.requests: list[urllib.request.Request] = []

    def open(
        self, fullurl: str | urllib.request.Request, data: object = None,
        timeout: float | None = None,
    ) -> _Response:
        if not isinstance(fullurl, urllib.request.Request) or data is not None:
            raise AssertionError("expected a complete gateway request")
        if timeout is None:
            raise AssertionError("gateway requests require a timeout")
        self.requests.append(fullurl)
        if self.status >= 400:
            raise urllib.error.HTTPError(
                fullurl.full_url, self.status, "gateway error",
                email.message.Message(), io.BytesIO(self.body),
            )
        return _Response(self.body, status=self.status)


def _request_body(request: urllib.request.Request) -> bytes:
    assert isinstance(request.data, bytes)
    return request.data


class ReviewGitHubGatewayClientTests(unittest.TestCase):
    def test_comparison_retains_exact_base_head_and_merge_base(self) -> None:
        github = Mock()
        github.request_json.return_value = {
            "base_commit": {"sha": "b" * 40},
            "merge_base_commit": {"sha": "c" * 40},
        }
        result = read_review_comparison(github, self._scope())
        self.assertEqual(result, ReviewComparison("b" * 40, "a" * 40, "c" * 40))
        self.assertEqual(ReviewComparison.from_mapping(result.to_mapping()), result)
        github.request_json.assert_called_once_with(
            f"/repos/CCimen/review-agent/compare/{'b' * 40}...{'a' * 40}?per_page=1&page=2",
            max_bytes=2_000_000,
        )
        github.request_json.return_value["base_commit"]["sha"] = "d" * 40
        with self.assertRaisesRegex(GitHubSourceError, "requested base"):
            read_review_comparison(github, self._scope())

    def test_comparison_absence_and_identity_violation_have_distinct_reasons(self) -> None:
        runtime = Mock()
        runtime.transaction.return_value = nullcontext(Mock())
        github = Mock(spec_set=GitHubReadClient)
        gateway = ReviewGitHubGateway(
            postgres=runtime, tokens=Mock(), profile="default-standard", github_factory=lambda _: github,
        )
        request = ReviewSourceRequest("documentation_comparison", 51, 61, 7)
        with (
            patch.object(jobs, "require_live_lease"),
            patch.object(review_runs, "get_run_scope", return_value=self._scope(ReviewPurpose.DOCUMENTATION)),
            patch.object(github_app, "authorize_review_read"),
            patch.object(github_app, "authorize_documentation_review"),
            patch.object(documentation_reviews, "get_result", return_value=None),
        ):
            for base, merge, expected in (
                ("b" * 40, None, "documentation_comparison_unavailable"),
                ("d" * 40, None, "github_read_invalid"),
                ("b" * 40, {"sha": "bad"}, "github_read_invalid"),
            ):
                github.request_json.return_value = {"base_commit": {"sha": base}, "merge_base_commit": merge}
                with self.subTest(base=base, merge=merge), self.assertRaises(GitHubGatewayRejected) as rejected:
                    gateway.read_review_source(request)
                self.assertEqual(rejected.exception.reason, expected)

    @staticmethod
    def _scope(purpose: ReviewPurpose = ReviewPurpose.CODE) -> review_runs.ReviewRunScope:
        return review_runs.ReviewRunScope(
            run=Mock(spec_set=review_runs.ReviewRun, id=51, purpose=purpose),
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
            base_sha="b" * 40,
            head_sha="a" * 40,
            resolved_config=Mock(),
        )

    @staticmethod
    def _pull_payload(*, base_id: int = 9001, head_id: int = 9001) -> dict[str, object]:
        return {
            "state": "open",
            "draft": False,
            "title": "Review source cutover",
            "html_url": "https://github.com/CCimen/review-agent/pull/42",
            "user": {"login": "ccimen"},
            "base": {
                "sha": "b" * 40,
                "ref": "main",
                "repo": {"id": base_id, "full_name": "CCimen/review-agent"},
            },
            "head": {
                "sha": "a" * 40,
                "ref": "feature/source-cutover",
                "repo": {"id": head_id, "full_name": "CCimen/review-agent"},
            },
            "changed_files": 3,
            "additions": 20,
            "deletions": 5,
        }

    def test_publication_gateway_preserves_failure_classification(self) -> None:
        client = Mock()
        gateway = AuthorizedPublicationGateway(
            client,
            scope_kind="publication",
            scope_id=71,
            lease_owner="publisher-1",
            lease_generation=3,
        )
        client.execute_publication_operation.side_effect = GitHubGatewayRejected(
            "repository_not_authorized"
        )

        with self.assertRaises(GitHubPublicationError) as rejected:
            gateway.current_user_login()

        self.assertFalse(rejected.exception.retryable)
        self.assertEqual(rejected.exception.code, "repository_not_authorized")

        client.execute_publication_operation.side_effect = GitHubGatewayRejected(
            "publication_lease_lost"
        )
        with self.assertRaises(GitHubPublicationAuthorityLost):
            gateway.current_user_login()

    def test_publication_gateway_rejects_caller_subject_drift(self) -> None:
        client = Mock()
        client.execute_publication_operation.return_value = {
            "kind": "pull",
            "state": "open",
            "draft": False,
            "base_sha": "b" * 40,
            "head_sha": "a" * 40,
        }
        gateway = AuthorizedPublicationGateway(
            client,
            scope_kind="publication",
            scope_id=71,
            lease_owner="publisher-1",
            lease_generation=3,
        )

        gateway.get_pull_request("CCimen/review-agent", 42)
        with self.assertRaisesRegex(
            GitHubPublicationError, "publication_subject_mismatch"
        ):
            gateway.get_pull_request("CCimen/other", 42)

        client.execute_publication_operation.assert_called_once()

    def test_provider_rejects_comment_without_positive_id(self) -> None:
        response = _Response(b'[{"body":"text","user":{"login":"bot"}}]')
        opener = Mock(spec=urllib.request.OpenerDirector)
        opener.open.return_value = response
        gateway = GitHubIssueCommentGateway(
            "installation-token",
            max_attempts=1,
            opener=opener,
        )

        with self.assertRaisesRegex(
            GitHubPublicationError, "github_bad_comments_response"
        ):
            gateway.list_issue_comments("CCimen/review-agent", 42)

    def test_newest_issue_comment_scan_reads_tail_pages_within_budget(self) -> None:
        def page(*comment_ids: int) -> bytes:
            return json.dumps(
                [
                    {
                        "id": comment_id,
                        "body": f"comment {comment_id}",
                        "user": {"login": "review-agent[bot]"},
                    }
                    for comment_id in comment_ids
                ]
            ).encode("utf-8")

        link_headers = email.message.Message()
        link_headers["Link"] = (
            '<https://api.github.com/repos/CCimen/review-agent/issues/42/comments'
            '?per_page=100&page=2>; rel="next", '
            '<https://api.github.com/repos/CCimen/review-agent/issues/42/comments'
            '?per_page=100&page=20>; rel="last"'
        )
        opener = Mock(spec=urllib.request.OpenerDirector)
        opener.open.side_effect = (
            _Response(page(*range(1, 101)), headers=link_headers),
            _Response(page(1901, 1902)),
            _Response(page(*range(1801, 1901)), headers=link_headers),
        )
        gateway = GitHubIssueCommentGateway(
            "installation-token",
            max_attempts=1,
            opener=opener,
        )

        comments = gateway.list_issue_comments(
            "CCimen/review-agent",
            42,
            max_pages=3,
            newest_first=True,
        )

        self.assertEqual(
            [comment.comment_id for comment in comments],
            list(range(1902, 1800, -1)),
        )
        requests = [item.args[0] for item in opener.open.call_args_list]
        self.assertEqual(len(requests), 3)
        urls = [request.full_url for request in requests]
        self.assertIn("page=1", urls[0])
        self.assertIn("page=20", urls[1])
        self.assertIn("page=19", urls[2])
        self.assertTrue(all("sort=" not in url for url in urls))
        self.assertTrue(all("direction=" not in url for url in urls))

    @staticmethod
    def comment_page(
        request: urllib.request.Request, items: list[dict[str, object]], *, delete_id: int | None = None
    ) -> _Response:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        size, number = int(query["per_page"][0]), int(query["page"][0])
        headers = email.message.Message()
        last = (len(items) + size - 1) // size
        if number != last:
            headers["Link"] = f'<https://api.github.com/?page={last}>; rel="last"'
        page = items[(number - 1) * size : number * size]
        if number > 1 and page and page[-1]["id"] == delete_id:
            items.pop()
        return _Response(json.dumps(page, ensure_ascii=False).encode(), headers=headers)

    def test_oversized_issue_comment_pages_keep_order_and_offsets(self) -> None:
        large = "x" * 61_500
        # Total comments, range with large bodies (inclusive), body and read budget.
        cases = (
            (33, 1, 33, large, 3), (133, 101, 133, large, 4), (50, 1, 50, large, 3),
            (150, 101, 150, large, 4), (100, 1, 100, large, 5), (12, 1, 12, "界" * 61_500, 7),
            (101, 1, 101, large, 6), (135, 1, 135, large, 8), (136, 1, 136, large, 8),
            (200, 1, 200, "x" * 25_000, 10), (100, 26, 50, "界" * 40_000, 10),
        )
        for total, start, end, body, requests in cases:
            items: list[dict[str, object]] = [
                {"id": i, "body": body if start <= i <= end else "", "user": {"login": "bot"}}
                for i in range(1, total + 1)
            ]

            def page(request: urllib.request.Request, *, timeout: float) -> _Response:
                return self.comment_page(request, items)

            for newest in (False, True):
                budget = requests + int(start > 100 and newest)
                with self.subTest(start=start, newest=newest, total=total):
                    opener = Mock(spec=urllib.request.OpenerDirector)
                    opener.open.side_effect = page
                    gateway = GitHubIssueCommentGateway("token", opener=opener)
                    comments = gateway.list_issue_comments(
                        "org/repo", 42, max_pages=budget, newest_first=newest
                    )
                    expected = list(range(1, len(items) + 1))
                    self.assertEqual(
                        [c.comment_id for c in comments],
                        expected[::-1] if newest else expected,
                    )
                    self.assertLessEqual(opener.open.call_count, budget)

    def test_comment_recovery_retries_when_a_collected_tail_disappears(self) -> None:
        # Delete the sole marker on the last chunk or page after it was read.
        for count, body in ((51, "x" * 42_000), (101, ""), (126, "界" * 26_500), (901, "")):
            with self.subTest(count=count):
                items: list[dict[str, object]] = [{"id": i, "body": body, "user": {}} for i in range(1, count)]
                marker = "pending review marker"
                if count == 126:
                    # Only the second page overflows. Its first 25 comments fit.
                    for item in items[:100]:
                        item["body"] = ""
                    marker += "x" * 20_000
                items.append({"id": count, "body": marker, "user": {}})

                def page(request: urllib.request.Request, *, timeout: float) -> _Response:
                    delete = count != 126 or "per_page=25" in request.full_url
                    return self.comment_page(request, items, delete_id=count if delete else None)

                opener = Mock(spec=urllib.request.OpenerDirector)
                opener.open.side_effect = page
                gateway = GitHubIssueCommentGateway("token", opener=opener)
                with self.assertRaisesRegex(GitHubPublicationError, "github_comments_changed") as caught:
                    gateway.list_issue_comments("org/repo", 42, max_pages=10, newest_first=True)
                self.assertTrue(caught.exception.retryable)

    def test_deletion_across_comment_pages_does_not_hide_a_published_part(self) -> None:
        def response(first: int, count: int, *, more: bool = False) -> _Response:
            headers = email.message.Message()
            if more:
                headers["Link"] = '<https://api.github.com/?page=2>; rel="last"'
            items: list[dict[str, object]] = [{"id": i, "user": {}} for i in range(first, first + count)]
            return _Response(json.dumps(items).encode(), headers=headers)

        opener = Mock(spec=urllib.request.OpenerDirector)
        opener.open.side_effect = (
            response(1, 100, more=True),
            # Deleting id 1 moves the existing part at id 101 to page one.
            response(102, 34),
            response(2, 100, more=True),
        )
        gateway = GitHubIssueCommentGateway("token", opener=opener)
        comments = gateway.list_issue_comments("org/repo", 42, max_pages=3, newest_first=True)
        self.assertEqual([item.comment_id for item in comments], list(range(135, 1, -1)))

    def test_oversized_discovery_skips_body_outside_recovery_window(self) -> None:
        headers = email.message.Message()
        headers["Link"] = '<https://api.github.com/?page=4>; rel="last"'
        opener = Mock(spec=urllib.request.OpenerDirector)
        opener.open.side_effect = (
            _Response(b"x" * (publication_module.PROVIDER_RESPONSE_MAX_BYTES + 1), headers=headers),
            _Response(b'[{"id":301,"user":{}}]'),
            _Response(json.dumps([{"id": i, "user": {}} for i in range(201, 301)]).encode(), headers=headers),
        )
        gateway = GitHubIssueCommentGateway("token", opener=opener)
        comments = gateway.list_issue_comments("org/repo", 42, max_pages=3, newest_first=True)
        self.assertEqual([item.comment_id for item in comments], list(range(301, 200, -1)))
        self.assertEqual(opener.open.call_count, 3)

    def test_oversized_issue_comment_scan_cannot_return_partial_results(self) -> None:
        opener = Mock(spec=urllib.request.OpenerDirector)
        opener.open.side_effect = (
            _Response(b"x" * (publication_module.PROVIDER_RESPONSE_MAX_BYTES + 1)),
            _Response(json.dumps([{"id": 26, "user": {}}]).encode()),
        )
        gateway = GitHubIssueCommentGateway("token", opener=opener)
        with self.assertRaisesRegex(
            GitHubPublicationError, "github_comment_scan_budget_too_small"
        ):
            gateway.list_issue_comments("org/repo", 42, max_pages=2, newest_first=True)
        self.assertEqual(opener.open.call_count, 2)

    def test_comment_scan_rejects_short_interior_page_or_shifted_boundary(self) -> None:
        def response(first: int, count: int, last: int | None = None) -> _Response:
            headers = email.message.Message()
            if last:
                headers["Link"] = f'<https://api.github.com/?page={last}>; rel="last"'
            items: list[dict[str, object]] = [{"id": i, "user": {}} for i in range(first, first + count)]
            return _Response(json.dumps(items).encode(), headers=headers)

        for pages, error in (
            ([response(26, 24, 4)], "github_bad_comments_pagination"),
            # ID 1 disappeared after reading the tail. ID 26 is on both pages.
            ([response(26, 8), response(2, 25, 2)], "github_comments_changed"),
        ):
            opener = Mock(spec=urllib.request.OpenerDirector)
            opener.open.side_effect = [
                _Response(b"x" * (publication_module.PROVIDER_RESPONSE_MAX_BYTES + 1)),
                *pages,
            ]
            gateway = GitHubIssueCommentGateway("token", opener=opener)
            with self.assertRaisesRegex(GitHubPublicationError, error):
                gateway.list_issue_comments("org/repo", 42, newest_first=True)

    def test_feedback_reaction_reports_only_new_creation(self) -> None:
        for status, expected in ((201, True), (200, False)):
            opener = _Opener(b'{"id":1}', status=status)
            gateway = GitHubIssueCommentGateway(
                "installation-token",
                max_attempts=1,
                opener=opener,
            )
            with self.subTest(status=status):
                created = gateway.create_issue_comment_reaction(
                    "CCimen/review-agent", 6001, "confused"
                )
                self.assertEqual(created, expected)

    def test_publication_transport_classifies_provider_failures(self) -> None:
        cases: tuple[tuple[int, dict[str, str], bytes, bool], ...] = (
            (400, {}, b"", False),
            (403, {}, b"", False),
            (403, {"Retry-After": "30"}, b"", True),
            (403, {}, b'{"message":"secondary rate limit"}', True),
            (408, {}, b"", True),
            (425, {}, b"", True),
            (429, {}, b"", True),
            (409, {}, b"", False),
            (422, {}, b"", False),
            (500, {}, b"", True),
            (503, {"Retry-After": "300"}, b"", True),
        )
        for status, raw_headers, body, expected_retryable in cases:
            headers = email.message.Message()
            for name, value in raw_headers.items():
                headers[name] = value
            provider_error = urllib.error.HTTPError(
                "https://api.github.com/repos/example/project/pulls/1",
                status,
                "provider failure",
                headers,
                io.BytesIO(body),
            )
            opener = Mock(spec=urllib.request.OpenerDirector)
            opener.open.side_effect = provider_error
            gateway = GitHubIssueCommentGateway(
                "installation-token",
                max_attempts=1,
                opener=opener,
            )

            with self.subTest(status=status, headers=raw_headers, body=body):
                with self.assertRaises(GitHubPublicationError) as raised:
                    gateway.get_pull_request("example/project", 1)
                self.assertEqual(raised.exception.retryable, expected_retryable)
                self.assertEqual(
                    raised.exception.retry_at is not None,
                    expected_retryable and (status in {403, 429} or "Retry-After" in raw_headers),
                )
                self.assertEqual(opener.open.call_count, 1)
                self.assertTrue(provider_error.closed)
                self.assertNotIn("installation-token", str(raised.exception))

    def test_publication_redirect_does_not_forward_the_token(self) -> None:
        transport = _RedirectingTransport("https://redirect.test/pulls/1", 302)
        gateway = GitHubIssueCommentGateway("installation-token", max_attempts=1)
        with (
            patch.object(urllib.request.HTTPSHandler, "https_open", side_effect=transport.open),
            self.assertRaises(GitHubPublicationError),
        ):
            gateway.get_pull_request("example/project", 1)

        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(
            transport.requests[0].get_header("Authorization"),
            "Bearer installation-token",
        )

    def test_publication_network_failure_is_retryable(self) -> None:
        opener = Mock(spec=urllib.request.OpenerDirector)
        opener.open.side_effect = urllib.error.URLError("offline")
        gateway = GitHubIssueCommentGateway(
            "installation-token",
            max_attempts=1,
            opener=opener,
        )

        with self.assertRaises(GitHubPublicationError) as raised:
            gateway.get_pull_request("example/project", 1)

        self.assertTrue(raised.exception.retryable)

    def test_publication_rate_limit_waits_for_the_durable_retry(self) -> None:
        headers = email.message.Message()
        headers["Retry-After"] = "30"
        provider_error = urllib.error.HTTPError(
            "https://api.github.com/repos/example/project/pulls/1",
            403,
            "rate limited",
            headers,
            io.BytesIO(b""),
        )
        opener = Mock(spec=urllib.request.OpenerDirector)
        opener.open.side_effect = provider_error
        gateway = GitHubIssueCommentGateway(
            "installation-token",
            max_attempts=3,
            opener=opener,
        )

        with self.assertRaises(GitHubPublicationError) as raised:
            gateway.get_pull_request("example/project", 1)

        self.assertTrue(raised.exception.retryable)
        self.assertEqual(opener.open.call_count, 1)

    def test_operator_redirect_does_not_forward_the_key(self) -> None:
        transport = _RedirectingTransport("http://other-service:8646/v1/status", 307)
        gateway = ReviewGitHubGatewayClient(
            "http://review-github-gateway:8646", operator_key="operator-secret"
        )
        with (
            patch.object(urllib.request.HTTPHandler, "http_open", side_effect=transport.open),
            self.assertRaisesRegex(GitHubGatewayProtocolError, "unexpected HTTP status 307"),
        ):
            gateway.operator_status()

        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(transport.requests[0].get_header("Authorization"), "Bearer operator-secret")

    def test_failure_status_gateway_rejects_scan_above_page_contract(self) -> None:
        request = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "failure_status",
                "scope_id": 51,
                "lease_owner": "publisher-1",
                "lease_generation": 3,
                "operation": "list_issue_comments",
                "max_pages": publication_module.PUBLICATION_REQUEST_MAX_PAGES,
                "newest_first": True,
            }
        )
        self.assertEqual(
            request.max_pages, publication_module.PUBLICATION_REQUEST_MAX_PAGES
        )
        with self.assertRaises(GitHubGatewayProtocolError):
            PublicationGatewayRequest.from_mapping(
                {
                    "scope_kind": "failure_status",
                    "scope_id": 51,
                    "lease_owner": "publisher-1",
                    "lease_generation": 3,
                    "operation": "list_issue_comments",
                    "max_pages": (
                        publication_module.PUBLICATION_REQUEST_MAX_PAGES + 1
                    ),
                    "newest_first": True,
                }
            )

    def test_source_contract_rejects_caller_selected_repository_or_revision(self) -> None:
        request = {
            "operation": "pull",
            "run_id": 51,
            "job_id": 61,
            "lease_generation": 7,
        }
        for field, value in (
            ("repository", "other/repository"),
            ("head_sha", "a" * 40),
            ("token", "secret"),
        ):
            with self.subTest(field=field), self.assertRaises(
                GitHubGatewayProtocolError
            ):
                ReviewSourceRequest.from_mapping({**request, field: value})

    def test_publication_contract_rejects_caller_selected_authority(self) -> None:
        request = {
            "scope_kind": "publication",
            "scope_id": 71,
            "lease_owner": "publisher-1",
            "lease_generation": 3,
            "operation": "current_user",
        }
        for field, value in (
            ("repository", "other/repository"),
            ("pr_number", 99),
            ("token", "secret"),
            ("url", "https://example.invalid"),
        ):
            with self.subTest(field=field), self.assertRaises(
                GitHubGatewayProtocolError
            ):
                PublicationGatewayRequest.from_mapping({**request, field: value})

        posted_request = {
            "scope_kind": "posted_publication",
            "scope_id": 71,
            "operation": "current_user",
        }
        with self.assertRaises(GitHubGatewayProtocolError):
            PublicationGatewayRequest.from_mapping(
                {**posted_request, "lease_owner": "publisher-1"}
            )

        feedback_request = {
            "delivery_id": 32,
            "lease_owner": "worker-feedback",
            "lease_generation": 5,
            "status": "recorded",
        }
        for field, value in (
            ("repository", "other/repository"),
            ("comment_id", 999),
            ("token", "secret"),
            ("body", "caller-controlled"),
        ):
            with self.subTest(field=field), self.assertRaises(
                GitHubGatewayProtocolError
            ):
                FeedbackAcknowledgementRequest.from_mapping(
                    {**feedback_request, field: value}
                )

        review_request = {"run_id": 51}
        for field, value in (
            ("repository", "other/repository"),
            ("comment_id", 999),
            ("token", "secret"),
        ):
            with self.subTest(field=field), self.assertRaises(
                GitHubGatewayProtocolError
            ):
                ReviewAcknowledgementRequest.from_mapping(
                    {**review_request, field: value}
                )

    def test_review_ack_rechecks_run_and_uses_write_scoped_token(self) -> None:
        runtime = Mock()
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        github = Mock()
        github.create_issue_comment_reaction.return_value = True
        factory = Mock(return_value=github)
        service = ReviewGitHubGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
            feedback_factory=factory,
        )
        target = SimpleNamespace(
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            comment_id=6001,
        )

        with patch.object(
            ReviewGitHubGateway,
            "_require_review_acknowledgement",
            side_effect=(target, target),
        ) as authorize:
            acknowledged = service.acknowledge_review(run_id=51)

        self.assertTrue(acknowledged)
        self.assertEqual(authorize.call_count, 2)
        tokens.token_for.assert_called_once_with(9001, purpose="publication")
        factory.assert_called_once_with("installation-token")
        github.create_issue_comment_reaction.assert_called_once_with(
            "CCimen/review-agent", 6001, "eyes"
        )

    def test_feedback_ack_rechecks_lease_and_uses_write_scoped_token(self) -> None:
        runtime = Mock()
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        github = Mock()
        github.create_issue_comment_reaction.return_value = True
        factory = Mock(return_value=github)
        service = ReviewGitHubGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
            feedback_factory=factory,
        )
        command = SimpleNamespace(
            purpose=ReviewPurpose.CODE,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
            comment_id=6001,
        )

        with patch.object(
            ReviewGitHubGateway,
            "_require_authority",
            side_effect=(command, command),
        ) as authorize:
            acknowledged = service.acknowledge_feedback(
                delivery_id=32,
                lease_owner="worker-feedback",
                lease_generation=5,
                status="recorded",
            )

        self.assertTrue(acknowledged)
        self.assertEqual(authorize.call_count, 2)
        tokens.token_for.assert_called_once_with(9001, purpose="publication")
        factory.assert_called_once_with("installation-token")
        github.create_issue_comment_reaction.assert_called_once_with(
            "CCimen/review-agent", 6001, "+1"
        )
        github.create_issue_comment.assert_not_called()

    def test_stale_intentional_feedback_gets_a_deterministic_retry_message(self) -> None:
        runtime = Mock()
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        github = Mock()
        github.create_issue_comment.return_value = IssueComment(
            7001,
            "stale",
            "review-agent[bot]",
        )
        github.list_issue_comments.return_value = []
        github.create_issue_comment_reaction.return_value = True
        service = ReviewGitHubGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
            feedback_factory=Mock(return_value=github),
        )
        command = SimpleNamespace(
            purpose=ReviewPurpose.CODE,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
            comment_id=6001,
        )

        with patch.object(
            ReviewGitHubGateway,
            "_require_authority",
            side_effect=(command, command, command),
        ):
            acknowledged = service.acknowledge_feedback(
                delivery_id=32,
                lease_owner="worker-feedback",
                lease_generation=5,
                status="stale",
            )

        self.assertTrue(acknowledged)
        github.create_issue_comment_reaction.assert_called_once_with(
            "CCimen/review-agent", 6001, "confused"
        )
        body = github.create_issue_comment.call_args.args[2]
        self.assertIn("exact accepted ADR snapshot and path", body)
        self.assertIn("Run `/review`", body)

    def test_feedback_ack_recovers_a_comment_after_an_ambiguous_write(self) -> None:
        runtime = Mock()
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        tokens.app_bot_login.return_value = "review-agent[bot]"
        github = Mock()
        marker = "<!-- review-agent:feedback-ack source-comment=6001 -->"
        github.list_issue_comments.side_effect = (
            [],
            [IssueComment(7001, f"status\n\n{marker}", "review-agent[bot]")],
        )
        github.create_issue_comment.side_effect = GitHubPublicationError(
            "github_unreachable", status=503, retryable=True
        )
        github.create_issue_comment_reaction.return_value = True
        service = ReviewGitHubGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
            feedback_factory=Mock(return_value=github),
        )
        command = SimpleNamespace(
            purpose=ReviewPurpose.CODE,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
            comment_id=6001,
        )

        with patch.object(
            ReviewGitHubGateway,
            "_require_authority",
            side_effect=(command, command, command, command),
        ):
            with self.assertRaises(GitHubGatewayRetryable):
                service.acknowledge_feedback(
                    delivery_id=32,
                    lease_owner="worker-feedback",
                    lease_generation=5,
                    status="no_mapping",
                )
            acknowledged = service.acknowledge_feedback(
                delivery_id=32,
                lease_owner="worker-feedback",
                lease_generation=5,
                status="no_mapping",
            )

        self.assertTrue(acknowledged)
        self.assertEqual(github.create_issue_comment.call_count, 1)
        tokens.app_bot_login.assert_called()
        github.current_user_login.assert_not_called()
        github.create_issue_comment_reaction.assert_called_once_with(
            "CCimen/review-agent", 6001, "confused"
        )

    def test_posted_publication_rejects_new_provider_writes(self) -> None:
        runtime = Mock()
        runtime.transaction.return_value = nullcontext(Mock())
        tokens = Mock()
        service = ReviewPublicationGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
        )
        request = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "posted_publication",
                "scope_id": 71,
                "operation": "create_issue_comment",
                "body": "must not be accepted",
            }
        )

        with self.assertRaises(GitHubGatewayRejected) as raised:
            service.execute(request)

        self.assertEqual(
            raised.exception.reason, "publication_operation_not_allowed"
        )
        tokens.token_for.assert_not_called()

    def test_publication_rechecks_lease_and_uses_write_scoped_token(self) -> None:
        runtime = Mock()
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        github = Mock()
        github.create_issue_comment.return_value = IssueComment(
            comment_id=81,
            body="published",
            author_login="review-agent[bot]",
        )
        factory = Mock(return_value=github)
        service = ReviewPublicationGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
            github_factory=factory,
        )
        scope = SimpleNamespace(
            purpose=ReviewPurpose.CODE,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
        )
        request = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "publication",
                "scope_id": 71,
                "lease_owner": "publisher-1",
                "lease_generation": 3,
                "operation": "create_issue_comment",
                "body": "published",
            }
        )

        with patch.object(
            ReviewPublicationGateway,
            "_require_authority",
            side_effect=(scope, scope),
        ) as authorize:
            result = service.execute(request)

        self.assertEqual(result, github.create_issue_comment.return_value)
        self.assertEqual(authorize.call_count, 2)
        tokens.token_for.assert_called_once_with(9001, purpose="publication")
        factory.assert_called_once_with("installation-token")
        github.create_issue_comment.assert_called_once_with(
            "CCimen/review-agent", 42, "published"
        )

    def test_publication_retries_one_invalid_token_only_once(self) -> None:
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        github = Mock()
        github.create_issue_comment.side_effect = (
            GitHubPublicationError(
                "github_401_create_issue_comment",
                status=401,
                retryable=False,
            ),
            GitHubPublicationError(
                "github_401_create_issue_comment",
                status=401,
                retryable=False,
            ),
        )
        service = ReviewPublicationGateway(
            postgres=Mock(),
            tokens=tokens,
            profile="default-standard",
            github_factory=Mock(return_value=github),
        )
        scope = SimpleNamespace(
            purpose=ReviewPurpose.CODE,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
        )
        request = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "publication",
                "scope_id": 71,
                "lease_owner": "publisher-1",
                "lease_generation": 3,
                "operation": "create_issue_comment",
                "body": "published",
            }
        )

        with (
            patch.object(
                ReviewPublicationGateway, "_require_authority", return_value=scope
            ),
            self.assertRaises(GitHubGatewayRejected),
        ):
            service.execute(request)

        self.assertEqual(tokens.token_for.call_count, 2)
        tokens.invalidate.assert_called_once_with(9001, purpose="publication")

    def test_publication_gateway_preserves_transport_retry_classification(self) -> None:
        retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        for retryable, expected in (
            (True, GitHubGatewayRetryable),
            (False, GitHubGatewayRejected),
        ):
            tokens = Mock()
            tokens.token_for.return_value = SimpleNamespace(
                value="installation-token"
            )
            github = Mock()
            github.get_pull_request.side_effect = GitHubPublicationError(
                "github_http_503_get_pull_request" if retryable else "github_http_422_get_pull_request",
                status=503 if retryable else 422,
                retryable=retryable,
                retry_at=retry_at if retryable else None,
            )
            service = ReviewPublicationGateway(
                postgres=Mock(),
                tokens=tokens,
                profile="default-standard",
                github_factory=Mock(return_value=github),
            )
            scope = SimpleNamespace(
                purpose=ReviewPurpose.CODE,
                provider_repository_id=9001,
                repository="CCimen/review-agent",
                pr_number=42,
            )
            request = PublicationGatewayRequest.from_mapping(
                {
                    "scope_kind": "publication",
                    "scope_id": 71,
                    "lease_owner": "publisher-1",
                    "lease_generation": 3,
                    "operation": "get_pull",
                }
            )

            with (
                self.subTest(retryable=retryable),
                patch.object(
                    ReviewPublicationGateway,
                    "_require_authority",
                    return_value=scope,
                ),
                self.assertRaises(expected) as raised,
            ):
                service.execute(request)

            if isinstance(raised.exception, GitHubGatewayRetryable):
                self.assertEqual(raised.exception.retry_at, retry_at)

    def test_publication_provider_call_fits_inside_client_deadline(self) -> None:
        runtime = Mock()
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        github = Mock()
        github.get_pull_request.return_value = Mock()
        service = ReviewPublicationGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
        )
        scope = SimpleNamespace(
            purpose=ReviewPurpose.CODE,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
        )
        request = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "publication",
                "scope_id": 71,
                "lease_owner": "publisher-1",
                "lease_generation": 3,
                "operation": "get_pull",
            }
        )

        with (
            patch.object(
                ReviewPublicationGateway,
                "_require_authority",
                side_effect=(scope, scope),
            ),
            patch.object(
                publication_gateway_module,
                "GitHubIssueCommentGateway",
                return_value=github,
            ) as gateway_class,
        ):
            service.execute(request)

        gateway_class.assert_called_once_with(
            "installation-token",
            request_timeout_seconds=10.0,
            max_attempts=1,
        )

    def test_publication_identity_uses_app_jwt_not_installation_token(self) -> None:
        runtime = Mock()
        tokens = Mock()
        tokens.app_bot_login.return_value = "review-agent[bot]"
        factory = Mock()
        service = ReviewPublicationGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
            github_factory=factory,
        )
        scope = SimpleNamespace(
            purpose=ReviewPurpose.CODE,
            provider_repository_id=9001,
            repository="CCimen/review-agent",
            pr_number=42,
        )
        request = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "publication",
                "scope_id": 71,
                "lease_owner": "publisher-1",
                "lease_generation": 3,
                "operation": "current_user",
            }
        )

        with patch.object(
            ReviewPublicationGateway,
            "_require_authority",
            side_effect=(scope, scope),
        ) as authorize:
            result = service.execute(request)

        self.assertEqual(result, "review-agent[bot]")
        self.assertEqual(authorize.call_count, 2)
        tokens.app_bot_login.assert_called_once_with()
        tokens.token_for.assert_not_called()
        factory.assert_not_called()

    def test_source_read_rechecks_authority_after_provider_io(self) -> None:
        runtime = Mock()
        runtime.transaction.return_value = nullcontext(Mock())
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        github = Mock()
        service = ReviewGitHubGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
            github_factory=Mock(return_value=github),
        )
        scope = self._scope()
        result = ReviewPullSource(
            repository="CCimen/review-agent",
            pr_number=42,
            payload={"state": "open"},
        )
        request = ReviewSourceRequest.from_mapping(
            {
                "operation": "pull",
                "run_id": 51,
                "job_id": 61,
                "lease_generation": 7,
            }
        )

        with (
            patch.object(
                ReviewGitHubGateway,
                "_require_source_authority",
                side_effect=(scope, GitHubGatewayRejected("review_job_lease_lost")),
            ) as authorize,
            patch.object(
                gateway_module,
                "read_review_pull",
                return_value=result,
            ) as read,
            self.assertRaisesRegex(
                GitHubGatewayRejected, "review_job_lease_lost"
            ),
        ):
            service.read_review_source(request)

        self.assertEqual(authorize.call_count, 2)
        read.assert_called_once_with(github, scope)

    def test_history_continuation_checks_authority_without_a_live_pull(self) -> None:
        factory = Mock()
        runtime = Mock()
        connection = Mock()
        runtime.transaction.return_value = nullcontext(connection)
        service = ReviewGitHubGateway(
            postgres=runtime, tokens=Mock(), profile="default-standard", github_factory=factory,
        )
        lease = dict(run_id=51, job_id=61, lease_generation=7)

        def post(request: urllib.request.Request, *, timeout: float) -> _Response:
            payload = json.loads(_request_body(request))
            result = service.read_review_source(ReviewSourceRequest.from_mapping(payload))
            assert isinstance(result, ReviewPullIdentity)
            return _Response(json.dumps(result.to_mapping()).encode())

        opener = Mock(spec=urllib.request.OpenerDirector)
        opener.open.side_effect = post
        client = ReviewGitHubGatewayClient("http://review-github-gateway:8646", opener=opener)
        with (
            patch.object(jobs, "require_live_lease") as require_lease,
            patch.object(review_runs, "get_run_scope", return_value=self._scope()),
            patch.object(github_app, "authorize_review_read"),
        ):
            identity = client.get_review_identity(**lease)
            self.assertEqual((identity.repository, identity.pr_number), ("CCimen/review-agent", 42))
            require_lease.assert_called_once_with(
                connection, job_id=61, review_run_id=51, lease_generation=7,
            )
            with self.assertRaises(GitHubSourceError):
                ReviewPullSource.from_mapping(identity.to_mapping())

            require_lease.side_effect = jobs.ReviewJobLeaseLost(Mock(spec=jobs.ReviewJob))
            with self.assertRaisesRegex(GitHubGatewayRejected, "review_job_lease_lost"):
                client.get_review_identity(**lease)
        factory.assert_not_called()

    def test_graph_archive_uses_persisted_subject_and_rechecks_authority(self) -> None:
        github = Mock()
        github.request_archive.return_value = b"archive"
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=tokens, profile="default-standard",
            github_factory=Mock(return_value=github),
            graph_policy=GraphPolicy(enabled=True),
        )
        request = ReviewSourceRequest.from_mapping({
            "operation": "archive", "run_id": 51, "job_id": 61, "lease_generation": 7,
        })
        scope = self._scope()
        with patch.object(
            ReviewGitHubGateway, "_require_source_authority", return_value=scope,
        ) as authority:
            self.assertEqual(service.read_review_source(request), b"archive")
            self.assertEqual(authority.call_count, 2)
        self.assertEqual(github.request_archive.call_args.args, (scope.repository, scope.head_sha))
        with patch.object(
            ReviewGitHubGateway, "_require_source_authority",
            side_effect=(scope, GitHubGatewayRejected("repository_not_authorized")),
        ), self.assertRaises(GitHubGatewayRejected):
            service.read_review_source(request)

    def test_graph_disabled_never_downloads_repository_or_requests_token(self) -> None:
        tokens = Mock()
        service = ReviewGitHubGateway(postgres=Mock(), tokens=tokens, profile="default-standard")
        identity = {"run_id": 51, "job_id": 61, "lease_generation": 7}
        with patch.object(ReviewGitHubGateway, "_require_source_authority", return_value=self._scope()):
            subject = service.read_review_source(ReviewSourceRequest.from_mapping({
                **identity, "operation": "graph_subject",
            }))
            assert isinstance(subject, GraphSubject)
            self.assertFalse(subject.enabled)
            with self.assertRaises(GitHubGatewayRejected):
                service.read_review_source(ReviewSourceRequest.from_mapping({
                    **identity, "operation": "archive",
                }))
        tokens.token_for.assert_not_called()

    def test_graph_access_follows_current_review_repository_authorization(self) -> None:
        runtime = Mock()
        runtime.transaction.return_value = nullcontext(Mock())
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        github = Mock()
        github.request_archive.return_value = b"archive"
        service = ReviewGitHubGateway(
            postgres=runtime, tokens=tokens, profile="default-standard",
            github_factory=Mock(return_value=github),
            graph_policy=GraphPolicy.from_environment({"REVIEW_AGENT_CODE_GRAPH_ENABLED": "true"}),
        )
        identity = {"run_id": 51, "job_id": 61, "lease_generation": 7}
        subject_request = ReviewSourceRequest.from_mapping({**identity, "operation": "graph_subject"})
        archive_request = ReviewSourceRequest.from_mapping({**identity, "operation": "archive"})
        with (
            patch.object(jobs, "require_live_lease"),
            patch.object(review_runs, "get_run_scope") as run_scope,
            patch.object(github_app, "authorize_review_read") as authorize,
        ):
            for scope in (self._scope(), replace(self._scope(), provider_repository_id=9002,
                                                repository="example/another", head_sha="c" * 40)):
                run_scope.return_value = scope
                subject = service.read_review_source(subject_request)
                self.assertEqual(subject, GraphSubject(
                    scope.provider_repository_id, scope.repository, scope.head_sha, True, "none",
                ))
                self.assertEqual(service.read_review_source(archive_request), b"archive")
                self.assertEqual(github.request_archive.call_args.args, (scope.repository, scope.head_sha))
            authorize.side_effect = github_app.GitHubAppRepositoryUnauthorized("disabled")
            github.reset_mock()
            tokens.reset_mock()
            for request in (subject_request, archive_request):
                with self.assertRaisesRegex(GitHubGatewayRejected, "repository_not_authorized"):
                    service.read_review_source(request)
            github.request_archive.assert_not_called()
            tokens.token_for.assert_not_called()

    def test_cloud_embeddings_require_opt_in_and_fresh_authority_after_provider_io(self) -> None:
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=Mock(), profile="default-standard",
            graph_policy=GraphPolicy(enabled=True, embeddings="openai", openai_api_key="synthetic-test-key"),
        )
        identity = GraphIdentity(51, 61, 7)
        request = {"model": "text-embedding-3-small", "input": ["public function metadata"]}
        with (
            patch.object(ReviewGitHubGateway, "_require_source_authority",
                         side_effect=(self._scope(), GitHubGatewayRejected("review_job_lease_lost"))),
            patch.object(gateway_module, "openai_embeddings", return_value={"data": []}) as provider,
            self.assertRaises(GitHubGatewayRejected),
        ):
            service.embed_code_graph(identity, request)
        provider.assert_called_once()
        disabled = ReviewGitHubGateway(postgres=Mock(), tokens=Mock(), profile="default-standard")
        with (
            patch.object(ReviewGitHubGateway, "_require_source_authority", return_value=self._scope()),
            patch.object(gateway_module, "openai_embeddings") as provider,
            self.assertRaises(GitHubGatewayRejected),
        ):
            disabled.embed_code_graph(identity, request)
        provider.assert_not_called()

    def test_concurrent_large_diffs_share_one_fetch_but_recheck_authority(self) -> None:
        scope = self._scope()
        misses = Barrier(3, timeout=5)

        def response(path: str, *, max_bytes: int) -> dict[str, object]:
            if "/pulls/" in path:
                # All three calls must miss the cache before a download can finish.
                misses.wait()
                return {**self._pull_payload(), "changed_files": 3001}
            return {"base_commit": {"sha": scope.base_sha}, "merge_base_commit": {"sha": "c" * 40}}

        github = Mock()
        github.request_json.side_effect = response
        github.request_large_diff.return_value = b"snapshot"
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=Mock(), profile="default-standard", github_factory=lambda _: github,
        )
        request = ReviewSourceRequest.from_mapping(
            {"operation": "large_diff", "run_id": 51, "job_id": 61, "lease_generation": 7}
        )
        with patch.object(service, "_require_source_authority", return_value=scope) as authority:
            with ThreadPoolExecutor(max_workers=3) as pool:
                requests = [replace(request, job_id=job) for job in (61, 62, 63)]
                results = list(pool.map(service.read_review_source, requests))
            self.assertEqual(results, [b"snapshot"] * 3)

            authority.side_effect = (
                GitHubGatewayRejected("review_job_lease_lost"),
                scope, GitHubGatewayRejected("repository_not_authorized"),
            )
            for reason in ("review_job_lease_lost", "repository_not_authorized"):
                with self.assertRaisesRegex(GitHubGatewayRejected, reason):
                    service.read_review_source(request)
            authority.side_effect = None
            self.assertEqual(service.read_review_source(request), b"snapshot")
        github.request_large_diff.assert_called_once_with(scope.repository, "c" * 40, scope.head_sha)

    def test_live_pull_checks_keep_a_large_diff_available_for_the_next_worker(self) -> None:
        scope = self._scope()
        github = Mock()
        pull = {**self._pull_payload(), "changed_files": 3001}
        comparison = {"base_commit": {"sha": scope.base_sha}, "merge_base_commit": {"sha": "c" * 40}}
        file = {"type": "file", "encoding": "base64", "size": 2, "content": base64.b64encode(b"x\n").decode("ascii")}
        github.request_json.side_effect = [pull, comparison, pull, file, pull, comparison, file]
        github.request_large_diff.return_value = b"snapshot"
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=Mock(), profile="default-standard", github_factory=lambda _: github,
        )
        request = ReviewSourceRequest("large_diff", 51, 61, 7)
        with (
            patch.object(service, "_require_source_authority", return_value=scope),
            patch("review_agent.github.source.monotonic", return_value=0) as clock,
        ):
            self.assertEqual(service.read_review_source(request), b"snapshot")
            clock.return_value = 800
            service.read_review_source(replace(request, operation="pull"))
            clock.return_value = 960
            service.expire_idle_sources()
            self.assertEqual(service.read_review_source(replace(request, job_id=62)), b"snapshot")
            file_request = replace(
                request, operation="file", path="a.py", side="head", start_line=1, max_lines=1, max_chars=1000,
            )
            page = service.read_review_source(file_request)
            self.assertEqual(service.read_review_source(file_request), page)
            github.request_large_diff.assert_called_once()
            self.assertEqual(github.request_json.call_count, 4)

            # Advance only the sweep clock so a lazy expiry on lookup cannot pass this test.
            with patch("review_agent.github.source.monotonic", return_value=960 + 901):
                service.expire_idle_sources()
            self.assertEqual(service.read_review_source(request), b"snapshot")
            self.assertEqual(service.read_review_source(file_request), page)
            self.assertEqual(github.request_large_diff.call_count, 2)
            self.assertEqual(github.request_json.call_count, 7)

    def test_interrupted_download_does_not_poison_a_retry(self) -> None:
        scope = self._scope()
        github = Mock()
        pull = {**self._pull_payload(), "changed_files": 3001}
        comparison = {"base_commit": {"sha": scope.base_sha}, "merge_base_commit": {"sha": "c" * 40}}
        retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        github.request_json.side_effect = [
            pull, GitHubReadError("forbidden", "denied", status=403),
            pull, GitHubReadError("http_error", "busy", status=503, retryable=True, retry_at=retry_at),
            pull, GitHubReadError("http_error", "gateway timeout", status=504, retryable=True),
            pull, GitHubReadError("timeout", "compare timed out", retryable=True),
            pull, comparison, pull, comparison,
        ]
        github.request_large_diff.side_effect = [TimeoutError(), b"snapshot"]
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=Mock(), profile="default-standard", github_factory=lambda _: github,
        )
        request = ReviewSourceRequest.from_mapping(
            {"operation": "large_diff", "run_id": 51, "job_id": 61, "lease_generation": 7}
        )
        with patch.object(service, "_require_source_authority", return_value=scope):
            with self.assertRaisesRegex(GitHubGatewayRejected, "provider_authorization_denied"):
                service.read_review_source(request)
            with self.assertRaisesRegex(GitHubGatewayRetryable, "github_read_unavailable") as delayed:
                service.read_review_source(request)
            self.assertEqual(delayed.exception.retry_at, retry_at)
            for _ in range(3):
                with self.assertRaisesRegex(GitHubGatewayRetryable, "large_diff_interrupted"):
                    service.read_review_source(request)
            self.assertEqual(service.read_review_source(request), b"snapshot")

    def test_cold_git_restore_distinguishes_stale_and_incomplete_pull_reads(self) -> None:
        scope = replace(self._scope(), registered_file_count=3001)
        missing = self._pull_payload()
        del missing["changed_files"]
        pushed = self._pull_payload()
        pushed["head"] = {"sha": "d" * 40, "repo": {"id": scope.provider_repository_id}}
        opener = Mock()
        github = GitHubReadClient("", opener=opener)
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=Mock(), profile="default-standard", github_factory=lambda _: github,
        )
        request = ReviewSourceRequest("large_diff", 51, 61, 7)
        with (
            patch.object(service, "_require_source_authority", return_value=scope) as authority,
            patch.object(github, "request_large_diff") as download,
        ):
            for stale in (pushed, dict(missing, state="closed")):
                opener.open.return_value = _Response(json.dumps(stale).encode())
                with self.assertRaisesRegex(GitHubGatewayRejected, "large_diff_unavailable"):
                    service.read_review_source(request)
            for body in (
                b'{"head":', json.dumps(missing).encode(),
                json.dumps(dict(missing, changed_files=3002)).encode(),
            ):
                opener.open.return_value = _Response(body)
                with self.assertRaisesRegex(GitHubGatewayRetryable, "github_read_unavailable"):
                    service.read_review_source(request)
            opener.open.side_effect = [
                _Response(json.dumps(dict(missing, changed_files=3001)).encode()),
                _Response(b'{"base_commit":'),
            ]
            with self.assertRaisesRegex(GitHubGatewayRetryable, "large_diff_interrupted"):
                service.read_review_source(request)
            authority.return_value = replace(scope, registered_file_count=None)
            opener.open.side_effect = [_Response(b'{"head":'), IncompleteRead(b"short")]
            for _ in range(2):
                with self.assertRaisesRegex(GitHubGatewayRetryable, "large_diff_interrupted"):
                    service.read_review_source(request)
            opener.open.side_effect = None
            for initial in (missing, dict(missing, changed_files=3000), dict(missing, changed_files=20001)):
                opener.open.return_value = _Response(json.dumps(initial).encode())
                with self.assertRaisesRegex(GitHubGatewayRetryable, "large_diff_interrupted"):
                    service.read_review_source(request)
            download.assert_not_called()

    def test_only_interrupted_large_diff_bodies_allow_final_rest_fallback(self) -> None:
        opener = Mock()
        opener.open.return_value = _Response(b"")
        client = ReviewGitHubGatewayClient("http://review-github-gateway:8646", opener=opener)
        identity = dict(run_id=51, job_id=61, lease_generation=7)
        for failure in (ConnectionResetError(), TimeoutError(), IncompleteRead(b"short")):
            opener.open.side_effect = failure
            for read in (client.get_review_pull, client.get_large_review_diff):
                with self.assertRaisesRegex(GitHubGatewayRetryable, "github_gateway_unavailable"):
                    read(**identity)
            opener.open.side_effect = None
            with patch.object(_Response, "read", side_effect=failure):
                with self.assertRaisesRegex(GitHubGatewayRetryable, "large_diff_interrupted"):
                    client.get_large_review_diff(**identity)
                with self.assertRaisesRegex(GitHubGatewayRetryable, "github_gateway_unavailable"):
                    client.get_review_pull(**identity)

        # A broken error body must never authorize the Git-specific REST fallback.
        for status, error in ((409, GitHubGatewayRejected), (503, GitHubGatewayRetryable)):
            body = Mock()
            body.read.side_effect = ConnectionResetError()
            opener.open.side_effect = urllib.error.HTTPError(
                "http://review-github-gateway:8646", status, "", email.message.Message(), body
            )
            for read in (client.get_review_pull, client.get_large_review_diff):
                with self.assertRaisesRegex(error, "github_gateway_invalid_response"):
                    read(**identity)

    def test_pull_retries_undecodable_bodies_but_rejects_protocol_errors(self) -> None:
        opener = Mock()
        client = ReviewGitHubGatewayClient("http://review-github-gateway:8646", opener=opener)
        for body in (b"", b'{"kind":', b'{"kind":"\xc3'):
            opener.open.return_value = _Response(body)
            with self.assertRaisesRegex(GitHubGatewayRetryable, "github_gateway_unavailable"):
                client.get_review_pull(run_id=51, job_id=61, lease_generation=7)
        for body in (b"{}", b" " * 65_537):
            opener.open.return_value = _Response(body)
            with self.assertRaises(GitHubGatewayProtocolError):
                client.get_review_pull(run_id=51, job_id=61, lease_generation=7)

    def test_cached_file_reads_still_check_authority_and_tokens(self) -> None:
        runtime = Mock()
        runtime.transaction.return_value = nullcontext(Mock())
        github = Mock(spec_set=GitHubReadClient)
        github.request_json.side_effect = [
            {"type": "file", "encoding": "base64", "size": len(body),
             "content": base64.b64encode(body).decode("ascii")}
            for body in (b"first\n", b"second\n")
        ]
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        service = ReviewGitHubGateway(
            postgres=runtime, tokens=tokens, profile="default-standard",
            github_factory=Mock(return_value=github),
        )
        fields = {
            "operation": "file", "run_id": 51, "job_id": 61, "lease_generation": 7,
            "path": "a.py", "side": "head", "start_line": 1, "max_lines": 1, "max_chars": 1000,
        }
        request = ReviewSourceRequest.from_mapping(fields)
        sibling = ReviewSourceRequest.from_mapping({**fields, "path": "a.py "})
        with (
            patch.object(jobs, "require_live_lease") as require_lease,
            patch.object(review_runs, "get_run_scope", return_value=self._scope()),
            patch.object(github_app, "authorize_review_read") as authorize,
        ):
            for source, expected in ((request, "1: first"), (sibling, "1: second")):
                page = service.read_review_source(source)
                assert isinstance(page, ReviewFilePage)
                self.assertEqual(page.content, expected)

            require_lease.side_effect = (None, jobs.ReviewJobLeaseLost(Mock(spec=jobs.ReviewJob)))
            with self.assertRaisesRegex(GitHubGatewayRejected, "review_job_lease_lost"):
                service.read_review_source(request)
            require_lease.side_effect = None
            authorize.side_effect = github_app.GitHubAppRepositoryUnauthorized("disabled")
            with self.assertRaisesRegex(GitHubGatewayRejected, "repository_not_authorized"):
                service.read_review_source(request)
        self.assertEqual(require_lease.call_count, 7)
        self.assertEqual(tokens.token_for.call_count, 3)
        self.assertEqual(github.request_json.call_count, 2)
        self.assertIn("/contents/a.py%20?ref=", github.request_json.call_args.args[0])

    def test_added_file_patch_is_built_from_the_runs_exact_head_blob(self) -> None:
        raw = b"first\nsecond\n"
        blob = hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()
        identity = {"operation": "added_file_patch", "run_id": 51, "job_id": 61, "lease_generation": 7}
        with self.assertRaises(GitHubGatewayProtocolError):
            ReviewSourceRequest.from_mapping({**identity, "path": "a.ts", "blob_sha": "A" * 40})
        with self.assertRaises(GitHubGatewayProtocolError):
            ReviewSourceRequest.from_mapping({**identity, "path": "a.ts", "blob_sha": blob, "side": "base"})
        github = Mock()
        github.request_json.return_value = {
            "type": "file", "encoding": "base64", "size": len(raw),
            "content": base64.b64encode(raw).decode("ascii"),
        }
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=tokens, profile="default-standard",
            github_factory=Mock(return_value=github),
        )
        request = ReviewSourceRequest.from_mapping({**identity, "path": "a.ts", "blob_sha": blob})
        with patch.object(ReviewGitHubGateway, "_require_source_authority", return_value=self._scope()):
            result = service.read_review_source(request)
        assert isinstance(result, ReviewFilePatch)
        self.assertEqual(result, ReviewFilePatch("ok", "@@ -0,0 +1,2 @@\n+first\n+second"))
        self.assertIn("ref=" + "a" * 40, github.request_json.call_args.args[0])

        opener = _Opener(json.dumps(result.to_mapping()).encode("utf-8"))
        client = ReviewGitHubGatewayClient(
            "http://review-github-gateway:8646",
            opener=opener,
        )
        self.assertEqual(
            client.get_added_file_patch(
                run_id=51, job_id=61, lease_generation=7, path="a.ts", blob_sha=blob
            ),
            result,
        )
        self.assertEqual(
            json.loads(_request_body(opener.requests[0])),
            {**identity, "path": "a.ts", "blob_sha": blob},
        )
        refused = _Opener(json.dumps({"kind": "file_patch", "state": "too_large", "patch": "x"}).encode())
        with self.assertRaises(GitHubGatewayProtocolError):
            ReviewGitHubGatewayClient(
                "http://review-github-gateway:8646",
                opener=refused,
            ).get_added_file_patch(
                run_id=51, job_id=61, lease_generation=7, path="a.ts", blob_sha=blob
            )

    def test_pull_retries_broken_responses_but_rejects_invalid_subjects(self) -> None:
        opener = Mock()
        github = GitHubReadClient("", opener=opener)
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=Mock(), profile="default-standard", github_factory=lambda _: github,
        )
        request = ReviewSourceRequest("pull", 51, 61, 7)
        with patch.object(service, "_require_source_authority", return_value=self._scope()):
            opener.open.side_effect = [
                _Response(b'{"head":'), IncompleteRead(b"short"), ConnectionResetError(),
                _Response(json.dumps(self._pull_payload(head_id=9002)).encode()),
                _Response(json.dumps(self._pull_payload()).encode()),
            ]
            for _ in range(3):
                with self.assertRaisesRegex(GitHubGatewayRetryable, "github_read_unavailable"):
                    service.read_review_source(request)
            with self.assertRaisesRegex(GitHubGatewayRejected, "github_read_invalid"):
                service.read_review_source(request)
            self.assertIsInstance(service.read_review_source(request), ReviewPullSource)

    def test_source_gateway_preserves_transport_retry_classification(self) -> None:
        request = ReviewSourceRequest.from_mapping(
            {
                "operation": "pull",
                "run_id": 51,
                "job_id": 61,
                "lease_generation": 7,
            }
        )
        retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        for retryable, expected in (
            (True, GitHubGatewayRetryable),
            (False, GitHubGatewayRejected),
        ):
            tokens = Mock()
            tokens.token_for.return_value = SimpleNamespace(value="installation-token")
            service = ReviewGitHubGateway(
                postgres=Mock(),
                tokens=tokens,
                profile="default-standard",
                github_factory=Mock(return_value=Mock()),
            )

            with (
                self.subTest(retryable=retryable),
                patch.object(
                    ReviewGitHubGateway,
                    "_require_source_authority",
                    return_value=self._scope(),
                ),
                patch.object(
                    gateway_module,
                    "read_review_pull",
                    side_effect=GitHubReadError(
                        "http_error",
                        "provider failure",
                        status=503 if retryable else 422,
                        retryable=retryable,
                        retry_at=retry_at if retryable else None,
                    ),
                ),
                self.assertRaises(expected) as raised,
            ):
                service.read_review_source(request)

            if isinstance(raised.exception, GitHubGatewayRetryable):
                self.assertEqual(raised.exception.retry_at, retry_at)

    def test_source_retries_one_invalid_token_only_once(self) -> None:
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        service = ReviewGitHubGateway(
            postgres=Mock(),
            tokens=tokens,
            profile="default-standard",
            github_factory=Mock(return_value=Mock()),
        )
        request = ReviewSourceRequest.from_mapping(
            {
                "operation": "pull",
                "run_id": 51,
                "job_id": 61,
                "lease_generation": 7,
            }
        )

        with (
            patch.object(
                ReviewGitHubGateway,
                "_require_source_authority",
                return_value=self._scope(),
            ),
            patch.object(
                gateway_module,
                "read_review_pull",
                side_effect=(
                    GitHubReadError("unauthorized", "invalid token", status=401),
                    GitHubReadError("unauthorized", "invalid token", status=401),
                ),
            ),
            self.assertRaises(GitHubGatewayRejected),
        ):
            service.read_review_source(request)

        self.assertEqual(tokens.token_for.call_count, 2)
        tokens.invalidate.assert_called_once_with(9001)

    def test_operator_smoke_reads_one_enabled_pull_and_proves_write_scope(self) -> None:
        runtime = Mock()
        tokens = Mock()
        tokens.token_for.side_effect = (
            SimpleNamespace(value="read-token"),
            SimpleNamespace(value="publication-token"),
        )
        github = Mock()
        factory = Mock(return_value=github)
        service = ReviewGitHubGateway(
            postgres=runtime,
            tokens=tokens,
            profile="default-standard",
            github_factory=factory,
        )
        access = SimpleNamespace(
            provider_repository_id=9001,
            full_name="CCimen/review-agent",
        )
        snapshot = PullSnapshot(
            repository_id=9001,
            repository="CCimen/review-agent",
            number=42,
            state="open",
            base_sha="b" * 40,
            head_sha="a" * 40,
            head_repository_id=9001,
            head_repository="CCimen/review-agent",
        )

        with (
            patch.object(
                ReviewGitHubGateway,
                "_require_operator_repository",
                side_effect=(access, access),
            ) as authorize,
            patch.object(
                gateway_module, "read_pull_snapshot", return_value=snapshot
            ) as read,
        ):
            result = service.operator_smoke(
                repository="CCimen/review-agent", pr_number=42
            )

        self.assertEqual(authorize.call_count, 2)
        self.assertEqual(result.repository_id, 9001)
        self.assertEqual(result.base_sha, "b" * 40)
        self.assertEqual(result.head_sha, "a" * 40)
        self.assertTrue(result.publication_permission)
        self.assertEqual(
            tokens.token_for.call_args_list,
            [
                call(9001),
                call(9001, purpose="publication"),
            ],
        )
        factory.assert_called_once_with("read-token")
        read.assert_called_once_with(github, "CCimen/review-agent", 42)
        for method in (
            "create_issue_comment",
            "create_pull_request_review",
            "update_issue_comment",
        ):
            getattr(github, method).assert_not_called()

    def test_pull_source_preserves_stable_repository_identity(self) -> None:
        github = Mock()
        github.request_json.return_value = self._pull_payload()

        result = read_review_pull(github, self._scope())

        self.assertEqual(result.repository, "CCimen/review-agent")
        self.assertEqual(result.payload["base"]["repo"]["id"], 9001)

    def test_a_missing_file_count_is_distinct_from_an_empty_pull(self) -> None:
        github = Mock()
        pull = self._pull_payload()
        github.request_json.return_value = pull
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=Mock(), profile="default-standard", github_factory=lambda _: github,
        )
        request = ReviewSourceRequest("pull", 51, 61, 7)
        with patch.object(service, "_require_source_authority", return_value=self._scope()):
            del pull["changed_files"]
            missing = service.read_review_source(request)
            assert isinstance(missing, ReviewPullSource)
            self.assertNotIn("changed_files", missing.payload)
            pull["changed_files"] = 0
            empty = service.read_review_source(request)
            assert isinstance(empty, ReviewPullSource)
            self.assertEqual(empty.payload["changed_files"], 0)

    def test_pull_source_rejects_repository_identity_change_or_fork(self) -> None:
        for payload, message in (
            (self._pull_payload(base_id=9002), "repository identity changed"),
            (self._pull_payload(head_id=9002), "fork source is not supported"),
        ):
            with self.subTest(message=message):
                github = Mock()
                github.request_json.return_value = payload
                with self.assertRaisesRegex(GitHubSourceError, message):
                    read_review_pull(github, self._scope())

    def test_invalid_remote_reason_uses_database_safe_protocol_code(self) -> None:
        client = ReviewGitHubGatewayClient(
            "http://review-github-gateway:8646",
            opener=_Opener(b'{"reason":"Not Found"}', status=409),
        )
        with self.assertRaises(GitHubGatewayRejected) as rejected:
            client.get_review_pull(run_id=51, job_id=61, lease_generation=7)
        self.assertEqual(rejected.exception.reason, "github_gateway_invalid_response")

    def test_malformed_gateway_retry_time_uses_a_one_minute_fallback(self) -> None:
        for value in ("broken", "2026-09-06T00:00:00", 12):
            with self.subTest(value=value):
                body = json.dumps({"reason": "github_read_unavailable", "retry_at": value}).encode()
                client = ReviewGitHubGatewayClient(
                    "http://review-github-gateway:8646", opener=_Opener(body, status=503),
                )
                before = datetime.now(timezone.utc)
                with self.assertRaises(GitHubGatewayRetryable) as unavailable:
                    client.get_review_pull(run_id=51, job_id=61, lease_generation=7)
                self.assertEqual(unavailable.exception.reason, "github_read_unavailable")
                retry_at = unavailable.exception.retry_at
                assert retry_at is not None
                self.assertGreaterEqual(retry_at, before + timedelta(minutes=1))
                self.assertLessEqual(retry_at, datetime.now(timezone.utc) + timedelta(minutes=1))

    def test_pull_source_read_sends_only_run_and_worker_lease_identity(self) -> None:
        opener = _Opener(
            json.dumps(
                {
                    "kind": "pull",
                    "repository": "CCimen/review-agent",
                    "pr_number": 42,
                    "payload": {"state": "open"},
                }
            ).encode("utf-8")
        )
        client = ReviewGitHubGatewayClient(
            "http://review-github-gateway:8646",
            opener=opener,
        )

        result = client.get_review_pull(
            run_id=51,
            job_id=61,
            lease_generation=7,
        )

        self.assertEqual(result.repository, "CCimen/review-agent")
        request = opener.requests[0]
        self.assertEqual(
            request.full_url,
            "http://review-github-gateway:8646/v1/review-sources/read",
        )
        self.assertEqual(
            json.loads(_request_body(request)),
            {
                "operation": "pull",
                "run_id": 51,
                "job_id": 61,
                "lease_generation": 7,
            },
        )


class DocumentationCheckProviderTests(unittest.TestCase):
    @staticmethod
    def check(check_id: int = 11) -> dict[str, object]:
        return {"id": check_id, "name": "Documentation review", "head_sha": "a" * 40,
                "external_id": "review-agent:canonical publication=sha256:" + "b" * 64,
                "app": {"id": 17}, "status": "completed", "conclusion": "neutral"}

    def test_exact_head_app_scan_uses_all_and_does_not_claim_partial_results_complete(self) -> None:
        opener = _Opener(json.dumps({"total_count": 101, "check_runs": [self.check(i + 1) for i in range(100)]}).encode())
        gateway = GitHubIssueCommentGateway("installation-token", opener=opener)
        result = gateway.list_check_runs("team/service", head_sha="a" * 40,
                                        name="Documentation review", app_id=17, max_pages=1)
        self.assertFalse(result.complete)
        self.assertEqual(len(result.check_runs), 100)
        request = opener.requests[0]
        self.assertIn("/commits/" + "a" * 40 + "/check-runs?", request.full_url)
        self.assertIn("check_name=Documentation+review", request.full_url)
        self.assertIn("app_id=17", request.full_url)
        self.assertIn("filter=all", request.full_url)
        self.assertNotIn("external_id=", request.full_url)

    def test_check_creation_freezes_exact_head_and_never_retries_ambiguous_post(self) -> None:
        delivery = CheckRunDelivery("Documentation review", "a" * 40,
            "review-agent:canonical publication=sha256:" + "b" * 64,
            "neutral", "Documentation changes recommended", "Full report")
        opener = _Opener(json.dumps(self.check()).encode())
        gateway = GitHubIssueCommentGateway("installation-token", opener=opener)
        created = gateway.create_check_run("team/service", delivery=delivery, summary="Full report")
        self.assertEqual(created.check_run_id, 11)
        payload = json.loads(_request_body(opener.requests[0]))
        self.assertEqual(payload["head_sha"], "a" * 40)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["output"]["summary"], "Full report")
        failing = Mock()
        failing.open.side_effect = TimeoutError()
        gateway = GitHubIssueCommentGateway("installation-token", opener=failing, max_attempts=3)
        with self.assertRaises(GitHubPublicationError):
            gateway.create_check_run("team/service", delivery=delivery, summary="Full report")
        self.assertEqual(failing.open.call_count, 1)

    def test_check_gateway_rejects_arbitrary_payload_and_nonpublication_authority(self) -> None:
        fields = {"scope_kind": "publication", "scope_id": 1, "lease_owner": "p", "lease_generation": 1,
                  "operation": "create_check_run"}
        with self.assertRaises(GitHubGatewayProtocolError):
            PublicationGatewayRequest.from_mapping({**fields, "head_sha": "a" * 40})
        with self.assertRaises(GitHubGatewayProtocolError):
            PublicationGatewayRequest.from_mapping({**fields, "scope_kind": "failure_status"})


    def test_gateway_reconciles_only_exact_app_marker_and_blocks_ambiguous_create(self) -> None:
        from review_agent.github.publication import CheckRun, CheckRunScan
        delivery = CheckRunDelivery("Documentation review", "a" * 40,
            "review-agent:canonical publication=sha256:" + "b" * 64,
            "neutral", "Docs result", "Frozen report")
        runtime = Mock()
        runtime.transaction.return_value = nullcontext(Mock())
        scope = Mock(
            spec_set=review_runs.ReviewRunScope, provider_repository_id=901,
            repository="team/service", pr_number=41,
        )
        part = Mock(
            spec_set=publications.StoredPublicationPart, part_type=PublicationPartType.CHECK_RUN, delivery=delivery,
        )
        publication = Mock(
            spec_set=publications.StoredPublication, review_run_id=51,
            repository=scope.repository, pr_number=scope.pr_number,
            purpose=ReviewPurpose.DOCUMENTATION, parts=(part,),
        )
        check = CheckRun(11, delivery.name, delivery.head_sha, delivery.external_id, 17, "completed", "neutral")
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        tokens.app_identity.return_value = SimpleNamespace(provider_app_id=17)
        provider = Mock()
        provider.create_check_run.return_value = check
        service = ReviewPublicationGateway(postgres=runtime, tokens=tokens,
            profile="default-standard", github_factory=Mock(return_value=provider))
        request = PublicationGatewayRequest.from_mapping({
            "scope_kind": "publication", "scope_id": 31, "lease_owner": "publisher", "lease_generation": 4,
            "operation": "create_check_run"})
        with (
            patch.object(publications, "require_live_publication_lease"),
            patch.object(publications, "get_publication", return_value=publication),
            patch.object(review_runs, "get_run_scope", return_value=scope),
            patch.object(github_app, "authorize_documentation_review"),
        ):
            for scan in (CheckRunScan((), False, 17), CheckRunScan((check, replace(check, check_run_id=12)), True, 17)):
                provider.list_check_runs.return_value = scan
                with self.assertRaises(GitHubGatewayRetryable):
                    service.execute(request)
                provider.create_check_run.assert_not_called()
            provider.list_check_runs.return_value = CheckRunScan((check,), True, 17)
            self.assertEqual(service.execute(request), check)
            provider.create_check_run.assert_not_called()
            provider.list_check_runs.return_value = CheckRunScan((replace(check, app_id=18), replace(check, external_id="other")), True, 17)
            self.assertEqual(service.execute(request), check)
            provider.create_check_run.assert_called_once_with("team/service", delivery=delivery, summary="Frozen report")
            denied = PublicationGatewayRequest.from_mapping({
                "scope_kind": "publication", "scope_id": 31, "lease_owner": "publisher", "lease_generation": 4,
                "operation": "update_check_run", "check_run_id": 99, "cancelled": False})
            provider.list_check_runs.return_value = CheckRunScan((check,), True, 17)
            with self.assertRaisesRegex(GitHubGatewayRejected, "publication_check_not_authorized"):
                service.execute(denied)
            provider.update_check_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
