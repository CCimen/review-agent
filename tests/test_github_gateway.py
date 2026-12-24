from __future__ import annotations

import email.message
import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from contextlib import nullcontext
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import cast
import unittest
from uuid import uuid4
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import Mock, call, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from review_agent.domain.publication import (  # noqa: E402
    InlineSuggestionDelivery, IssueCommentDelivery, PublicationPartStatus, PublicationReviewSide, SuggestionReviewDelivery,
)
from review_agent.domain.review import ReviewPurpose  # noqa: E402
from review_agent.github import gateway as gateway_module  # noqa: E402
from review_agent.github import (  # noqa: E402
    publication as publication_module,
    publication_gateway as publication_gateway_module,
)
from review_agent.github.gateway import (  # noqa: E402
    FeedbackAcknowledgementRequest,
    GitHubGatewayProtocolError,
    GitHubGatewayRejected,
    GitHubGatewayRetryable,
    ReviewAcknowledgementRequest,
    ReviewGitHubGateway,
    ReviewSourceRequest,
)
from review_agent.github.gateway_client import (  # noqa: E402
    AuthorizedPublicationGateway,
    ReviewGitHubGatewayClient,
    _error_details,
)
from review_agent.github.publication import (  # noqa: E402
    GitHubPublicationAuthorityLost,
    GitHubPublicationError,
    GitHubIssueCommentGateway,
    IssueComment,
    InlineReviewComment,
    PullRequestState,
)
from review_agent.github.publication_gateway import (  # noqa: E402
    PublicationGatewayRequest,
    ReviewPublicationGateway,
)
from review_agent.github.source import (  # noqa: E402
    GitHubSourceError,
    ReviewComparison,
    ReviewFilePatch,
    ReviewPullSource,
    read_review_comparison,
    read_review_pull,
)
from review_agent.domain.source_access import ReviewSourceAccess, embedding_proof  # noqa: E402
from review_agent.postgres.review_runs import ReviewRunScope  # noqa: E402
from review_agent.publication.publish import failure_status_body, supersession_bodies  # noqa: E402
from review_agent.code_graph.contract import (  # noqa: E402
    GraphIdentity,
    GraphPolicy,
)
from review_agent.github.client import (  # noqa: E402
    GitHubReadError,
    PullSnapshot,
)
from review_agent.https import SameOriginHttpsRedirectHandler  # noqa: E402


_SOURCE_ACCESS = ReviewSourceAccess.for_lease(uuid4(), run_id=51, job_id=61, generation=7)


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


class _RedirectResponse(io.BytesIO):
    def __init__(self, url: str, location: str) -> None:
        super().__init__(b"")
        headers = email.message.Message()
        headers["Location"] = location
        self.code = 302
        self.status = 302
        self.msg = "Found"
        self.headers = headers
        self._url = url

    def info(self) -> email.message.Message:
        return self.headers

    def geturl(self) -> str:
        return self._url


class _RedirectingHttpsTransport(urllib.request.HTTPSHandler):
    def __init__(self, location: str) -> None:
        super().__init__()
        self.location = location
        self.requests: list[urllib.request.Request] = []

    def https_open(self, request: urllib.request.Request) -> _RedirectResponse:
        self.requests.append(request)
        if len(self.requests) > 1:
            raise AssertionError("credentialed redirect performed a second request")
        return _RedirectResponse(request.full_url, self.location)


class _Opener:
    def __init__(self, body: bytes, *, status: int = 200) -> None:
        self.body = body
        self.status = status
        self.requests: list[object] = []

    def open(self, request: object, *, timeout: float) -> _Response:
        del timeout
        self.requests.append(request)
        return _Response(self.body, status=self.status)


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
            f"/repos/CCimen/review-agent/compare/{'b' * 40}...{'a' * 40}?per_page=1",
            max_bytes=2_000_000,
        )
        github.request_json.return_value["base_commit"]["sha"] = "d" * 40
        with self.assertRaisesRegex(GitHubSourceError, "requested base"):
            read_review_comparison(github, self._scope())

    def test_comparison_absence_and_identity_violation_have_distinct_reasons(self) -> None:
        from review_agent.github import gateway as module
        github = Mock()
        tokens = Mock()
        gateway = module.ReviewGitHubGateway(postgres=Mock(), tokens=tokens, profile="default-standard", github_factory=lambda _: github)
        for base, merge, expected in (("b" * 40, None, "documentation_comparison_unavailable"),
                                     ("d" * 40, None, "github_read_invalid"),
                                     ("b" * 40, {"sha": "bad"}, "github_read_invalid")):
            github.request_json.return_value = {"base_commit": {"sha": base}, "merge_base_commit": merge}
            with self.subTest(expected=expected, base=base), self.assertRaises(GitHubGatewayRejected) as rejected:
                gateway._provider_source(901, lambda provider: read_review_comparison(provider, self._scope()))
            self.assertEqual(rejected.exception.reason, expected)

    @staticmethod
    def _scope() -> ReviewRunScope:
        return ReviewRunScope(
            run=Mock(id=51),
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
            opener=cast(urllib.request.OpenerDirector, opener),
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
            opener=cast(urllib.request.OpenerDirector, opener),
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
            (501, 101, 200, "x" * 25_000, 10),
            (501, 201, 300, "x" * 25_000, 10),
        )
        for total, start, end, body, requests in cases:
            items = [
                {"id": i, "body": body if start <= i <= end else "", "user": {"login": "bot"}}
                for i in range(1, total + 1)
            ]
            for newest in (False, True):
                budget = min(
                    requests + int(start > 100 and newest),
                    publication_module.PUBLICATION_REQUEST_MAX_PAGES,
                )
                with self.subTest(start=start, newest=newest, total=total):
                    opener = Mock(spec=urllib.request.OpenerDirector)
                    opener.open.side_effect = lambda request, **_: self.comment_page(request, items)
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
                items = [{"id": i, "body": body, "user": {}} for i in range(1, count)]
                marker = "pending review marker"
                if count == 126:
                    # Only the second page overflows. Its first 25 comments fit.
                    for item in items[:100]:
                        item["body"] = ""
                    marker += "x" * 20_000
                items.append({"id": count, "body": marker, "user": {}})
                opener = Mock(spec=urllib.request.OpenerDirector)
                opener.open.side_effect = lambda request, **_: self.comment_page(
                    request, items,
                    delete_id=count if count != 126 or "per_page=25" in request.full_url else None,
                )
                gateway = GitHubIssueCommentGateway("token", opener=opener)
                with self.assertRaisesRegex(GitHubPublicationError, "github_comments_changed") as caught:
                    gateway.list_issue_comments("org/repo", 42, max_pages=10, newest_first=True)
                self.assertTrue(caught.exception.retryable)

    def test_deletion_across_comment_pages_does_not_hide_a_published_part(self) -> None:
        def response(first: int, count: int, *, more: bool = False) -> _Response:
            headers = email.message.Message()
            if more:
                headers["Link"] = '<https://api.github.com/?page=2>; rel="last"'
            items = [{"id": i, "user": {}} for i in range(first, first + count)]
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

    def test_summary_can_overflow_the_last_comment_page_before_continuation(self) -> None:
        # The discovery page can itself need multiple reads on the rescan.
        medium = "x" * 25_000
        large = "x" * 61_500
        for first, middle, tail in (
            ([], 500, [medium] * 79), ([], 600, [medium] * 79),
            ([], 600, [large] * 32), ([], 700, [medium] * 79),
            ([medium] * 100, 200, [medium] * 79), ([medium] * 100, 400, [medium] * 79),
            ([medium] * 200, 0, [medium] * 79), ([large] * 100, 300, [medium] * 79),
            ([""] * 50 + [large] * 50, 300, [medium] * 79),
            ([""] * 50 + [large] * 50, 300, ["界" * 26_333] * 25),
            ([""] * 25 + ["界" * 40_000] * 25 + [""] * 50, 0, []),
            ([], 200, ["界" * 27_500] * 24), ([], 700, ["界" * 27_500] * 24),
            ([medium] * 100, 0, ["界" * 27_500] * 24),
            ([medium] * 100, 0, ["界" * 27_500] * 24 + ["x" * 40_000] + [""] * 34),
            ([medium] * 100, 0, ["界" * 43_700] * 15),
            ([medium] * 100, 300, ["界" * 43_700] * 15),
            ([medium] * 100, 300, ["界" * 27_500] * 24),
            ([medium] * 100, 300, ["🙂" * 61_500] * 8),
            ([], 400, [large] * 100),
            ([], 400, [""] * 50 + [large] * 50),
            ([], 500, [large] * 75),
            ([medium] * 100, 200, [large] * 75),
            ([], 600, [large] * 50),
            ([medium] * 100, 400, [large] * 50),
            ([large] * 100, 200, [large] * 50),
            ([""] * 50 + [large] * 50, 0, ["界" * 47_000] * 14),
        ):
            with self.subTest(first=len(first), middle=middle, count=len(tail)):
                bodies = first + [""] * middle + tail
                items = [{"id": i, "body": body, "user": {}} for i, body in enumerate(bodies, 1)]
                opener = Mock(spec=urllib.request.OpenerDirector)
                opener.open.side_effect = lambda request, **_: self.comment_page(request, items)
                sizing = publication_module.CommentPageSizing()
                for summary in (False, True):
                    if summary:
                        items.append({"id": len(items) + 1, "body": "s" * 40_000, "user": {}})
                    opener.open.reset_mock()
                    gateway = GitHubIssueCommentGateway("token", opener=opener)
                    comments = gateway.list_issue_comments(
                        "org/repo", 42, max_pages=10, newest_first=True, sizing=sizing,
                    )
                    self.assertEqual([item.comment_id for item in comments], list(range(len(items), 0, -1)))
                    self.assertLessEqual(opener.open.call_count, 10)
                    if summary and not tail:
                        opener.open.reset_mock()
                        cold = gateway.list_issue_comments("org/repo", 42, max_pages=10, newest_first=True)
                        self.assertEqual(cold, comments)
                        self.assertLessEqual(opener.open.call_count, 10)

    def test_cold_scan_can_retry_a_tail_with_only_two_or_three_reads_left(self) -> None:
        for prefix, tail in (
            ([""] * 700, ["界" * 27_500] * 24), ([""] * 700, ["界" * 26_333] * 25),
            ([""] * 700, ["界" * 34_384] * 19),
            ([""] * 600, ["x" * 61_500] * 50),
            ([""] * 50 + ["x" * 61_500] * 50 + [""] * 300, ["界" * 26_333] * 25),
        ):
            with self.subTest(prefix=len(prefix), count=len(tail)):
                bodies = prefix + tail + ["s" * 40_000]
                items = [{"id": i, "body": body, "user": {}} for i, body in enumerate(bodies, 1)]
                opener = Mock(spec=urllib.request.OpenerDirector)
                opener.open.side_effect = lambda request, **_: self.comment_page(request, items)
                gateway = GitHubIssueCommentGateway("token", opener=opener)
                sizing = publication_module.CommentPageSizing()
                with self.assertRaisesRegex(GitHubPublicationError, "github_comment_scan_budget_too_small") as caught:
                    gateway.list_issue_comments("org/repo", 42, max_pages=10, newest_first=True, sizing=sizing)
                self.assertTrue(caught.exception.retryable)
                self.assertEqual(opener.open.call_count, 10)
                # Both the retry and the pre-write recheck must fit.
                for _ in range(2):
                    opener.open.reset_mock()
                    result = gateway.list_issue_comments("org/repo", 42, max_pages=10, newest_first=True, sizing=sizing)
                    self.assertEqual([item.comment_id for item in result], list(range(len(items), 0, -1)))
                    self.assertLessEqual(opener.open.call_count, 10)

    def test_retry_replans_a_cold_or_stale_comment_scan_without_reusing_rows(self) -> None:
        opener = Mock(spec=urllib.request.OpenerDirector)
        service = ReviewPublicationGateway(
            postgres=Mock(), tokens=Mock(), profile="repo",
            github_factory=lambda _: GitHubIssueCommentGateway("token", opener=opener),
        )
        scope = publication_gateway_module._PublicationScope(1, "org/repo", 42, publication=Mock())
        self.enterContext(patch.object(service, "_require_authority", return_value=scope))
        request = PublicationGatewayRequest("publication", 17, "publisher", 1, "list_issue_comments",
                                            max_pages=10, newest_first=True)
        # A previous process has already appended the summary on page six.
        bodies = [""] * 400 + ["x" * 61_500] * 100 + ["summary"]
        items = [{"id": i, "body": body, "user": {}} for i, body in enumerate(bodies, 1)]
        opener.open.side_effect = lambda request, **_: self.comment_page(request, items)
        for generation in (1, 3):
            if generation == 3:
                # Page five now fits. Spending four reads there would starve page four.
                for item in items[300:500]:
                    item["body"] = "y" * 25_000 if item["id"] <= 400 else ""
            opener.open.reset_mock()
            with self.assertRaisesRegex(GitHubGatewayRetryable, "github_comment_scan_budget_too_small"):
                service.execute(replace(request, lease_generation=generation))
            self.assertEqual(opener.open.call_count, 10)
            opener.open.reset_mock()
            result = service.execute(replace(request, lease_generation=generation + 1))
            self.assertEqual([c.body for c in result], [item["body"] for item in reversed(items)])
            self.assertLessEqual(opener.open.call_count, 10)

    def test_summary_after_two_oversized_pages_leaves_room_to_scan_for_a_continuation(self) -> None:
        body = "x" * 25_000
        items = [{"id": i, "body": body, "user": {}} for i in range(1, 201)]
        items.append({"id": 201, "body": "Summary", "user": {}})
        opener = Mock(spec=urllib.request.OpenerDirector)
        gateway = GitHubIssueCommentGateway("token", opener=opener)
        opener.open.side_effect = lambda request, **_: self.comment_page(request, items)
        comments = gateway.list_issue_comments("org/repo", 42, max_pages=10, newest_first=True)
        self.assertEqual([item.comment_id for item in comments], list(range(201, 0, -1)))
        self.assertLessEqual(opener.open.call_count, 10)

        def grow_after_tail(request, **_):
            page = self.comment_page(request, items)
            if request.full_url.endswith("per_page=100&page=3"):
                items.extend({"id": i, "body": "", "user": {}} for i in range(202, 302))
            return page

        opener.open.side_effect = grow_after_tail
        with self.assertRaisesRegex(GitHubPublicationError, "github_comments_changed") as caught:
            gateway.list_issue_comments("org/repo", 42, max_pages=10, newest_first=True)
        self.assertTrue(caught.exception.retryable)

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
            items = [{"id": i, "user": {}} for i in range(first, first + count)]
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
                opener=cast(urllib.request.OpenerDirector, opener),
            )
            with self.subTest(status=status):
                created = gateway.create_issue_comment_reaction(
                    "CCimen/review-agent", 6001, "confused"
                )
                self.assertEqual(created, expected)

    def test_publication_transport_classifies_provider_failures(self) -> None:
        cases = (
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
                opener=cast(urllib.request.OpenerDirector, opener),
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
        transport = _RedirectingHttpsTransport("https://redirect.test/pulls/1")
        opener = urllib.request.build_opener(
            SameOriginHttpsRedirectHandler(), transport
        )
        gateway = GitHubIssueCommentGateway(
            "installation-token",
            max_attempts=1,
            opener=opener,
        )

        with self.assertRaises(GitHubPublicationError):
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
            opener=cast(urllib.request.OpenerDirector, opener),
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
            opener=cast(urllib.request.OpenerDirector, opener),
        )

        with self.assertRaises(GitHubPublicationError) as raised:
            gateway.get_pull_request("example/project", 1)

        self.assertTrue(raised.exception.retryable)
        self.assertEqual(opener.open.call_count, 1)

    def test_credentialed_clients_install_the_redirect_policy(self) -> None:
        publication = GitHubIssueCommentGateway("installation-token")
        gateway = ReviewGitHubGatewayClient(
            "http://review-github-gateway:8646", operator_key="operator-secret"
        )

        for opener in (publication._opener, gateway._opener):
            self.assertTrue(
                any(
                    type(handler) is SameOriginHttpsRedirectHandler
                    for handler in opener.handlers
                )
            )

        handler = SameOriginHttpsRedirectHandler()
        request = urllib.request.Request(
            "http://review-github-gateway:8646/v1/status",
            headers={"Authorization": "Bearer operator-secret"},
        )
        self.assertIsNone(
            handler.redirect_request(
                request,
                io.BytesIO(),
                307,
                "temporary redirect",
                email.message.Message(),
                "http://other-service:8646/v1/status",
            )
        )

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
                "finalization_token": "00000000-0000-4000-8000-000000000001",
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

    def test_issue_write_requires_current_part_frozen_body_and_owned_comment(self) -> None:
        key = "sha256:" + "c" * 64
        marker = f"<!-- review-agent:canonical publication={key} part=2/2 -->"
        current = IssueComment(20, "earlier rendering\n" + marker, "review-agent[bot]")
        outsider = IssueComment(30, current.body, "contributor")
        frozen = "Frozen continuation\n" + marker
        pending = Mock(part_number=2, status=PublicationPartStatus.POSTING, delivery=IssueCommentDelivery(frozen))
        posted = Mock(part_number=1, status=PublicationPartStatus.POSTED, delivery=IssueCommentDelivery("posted"))
        publication = Mock(parts=(posted, pending), base_sha="b" * 40, head_sha="a" * 40)
        publication.plan.publication_key = key
        scope = publication_gateway_module._PublicationScope(1, "org/repo", 2, publication=publication)
        tokens, provider = Mock(), Mock()
        tokens.app_bot_login.return_value = current.author_login
        provider.list_issue_comments.return_value = [outsider, current]
        provider.get_pull_request.return_value = PullRequestState("open", False, "b" * 40, "a" * 40)
        service = ReviewPublicationGateway(postgres=Mock(), tokens=tokens, profile="repo", github_factory=lambda _: provider)
        request = PublicationGatewayRequest("publication", 17, "publisher", 2, "update_issue_comment",
                                            comment_id=current.comment_id, body=frozen)
        with patch.object(service, "_require_authority", return_value=scope):
            for rejected in (replace(request, body="edited"), replace(request, body="posted"),
                             replace(request, comment_id=outsider.comment_id), replace(request, comment_id=99),
                             replace(request, operation="delete_issue_comment")):
                with self.subTest(operation=rejected.operation, comment_id=rejected.comment_id), self.assertRaises(GitHubGatewayRejected):
                    service.execute(rejected)
            provider.update_issue_comment.assert_not_called()
            provider.delete_issue_comment.assert_not_called()
            service.execute(request)
            provider.update_issue_comment.assert_called_once_with("org/repo", 20, frozen)
            provider.issue_comment_on_pull.assert_not_called()
            exact = replace(current, body=frozen)
            provider.list_issue_comments.return_value = [exact]
            provider.issue_comment_on_pull.return_value = exact
            create = replace(request, operation="create_issue_comment", comment_id=None)
            self.assertEqual(service.execute(create), exact)
            provider.issue_comment_on_pull.assert_called_once_with("org/repo", 2, 20)
            for status in (401, 404):
                provider.issue_comment_on_pull.side_effect = GitHubPublicationError("missing", status=status)
                with self.assertRaisesRegex(GitHubGatewayRetryable, "github_comment_recovery_unconfirmed"):
                    service.execute(create)
            provider.create_issue_comment.assert_not_called()
            provider.list_issue_comments.return_value = []
            provider.get_pull_request.return_value = PullRequestState("open", False, "b" * 40, "d" * 40)
            with self.assertRaisesRegex(GitHubGatewayRejected, "head_sha_changed"):
                service.execute(replace(request, operation="create_issue_comment", comment_id=None))
            provider.create_issue_comment.assert_not_called()

    def test_comment_verification_requires_a_live_exact_part_on_both_sides_of_the_read(self) -> None:
        exact = IssueComment(31, "frozen", "review-agent[bot]")
        part = Mock(status=PublicationPartStatus.POSTING, delivery=IssueCommentDelivery(exact.body))
        scope = publication_gateway_module._PublicationScope(1, "org/repo", 2, publication=Mock(parts=(part,)))
        tokens, provider = Mock(), Mock()
        tokens.app_bot_login.return_value = exact.author_login
        runtime = Mock()
        runtime.transaction.return_value = nullcontext(Mock())
        service = ReviewPublicationGateway(postgres=runtime, tokens=tokens, profile="repo", github_factory=lambda _: provider)
        request = PublicationGatewayRequest("publication", 17, "publisher", 2, "verify_issue_comment", comment_id=31)
        with self.assertRaisesRegex(GitHubGatewayRejected, "publication_operation_not_allowed"):
            service.execute(replace(request, scope_kind="posted_publication"))
        tokens.token_for.assert_not_called()
        with patch.object(service, "_require_authority", return_value=scope) as authority:
            for changed in (replace(exact, body="edited"), replace(exact, author_login="contributor")):
                provider.issue_comment_on_pull.return_value = changed
                with self.assertRaises(GitHubGatewayRetryable):
                    service.execute(request)
            provider.issue_comment_on_pull.side_effect = (GitHubPublicationError("expired", status=401), exact)
            self.assertEqual(service.execute(request), exact)
            tokens.invalidate.assert_called_once_with(1, purpose="publication")
            provider.issue_comment_on_pull.side_effect = None
            provider.issue_comment_on_pull.return_value = exact
            authority.side_effect = (scope, GitHubGatewayRejected("publication_lease_lost"))
            with self.assertRaisesRegex(GitHubGatewayRejected, "publication_lease_lost"):
                service.execute(request)
        provider.create_issue_comment.assert_not_called()
        provider.update_issue_comment.assert_not_called()

    def test_suggestion_review_requires_frozen_commit_and_every_inline_field(self) -> None:
        frozen = SuggestionReviewDelivery("Frozen review", (
            InlineSuggestionDelivery("file.txt", "Fixed text", 10, PublicationReviewSide.RIGHT, 8, PublicationReviewSide.RIGHT),
        ))
        publication = Mock(base_sha="b" * 40, head_sha="a" * 40,
                           parts=(Mock(status=PublicationPartStatus.POSTING, delivery=frozen),))
        publication.plan.publication_key = "sha256:" + "c" * 64
        scope = publication_gateway_module._PublicationScope(1, "org/repo", 2, publication=publication)
        tokens, provider = Mock(), Mock()
        tokens.app_bot_login.return_value = "review-agent[bot]"
        provider.get_pull_request.return_value = PullRequestState("open", False, "b" * 40, "a" * 40)
        provider.list_pull_request_review_comments.return_value = []
        service = ReviewPublicationGateway(postgres=Mock(), tokens=tokens, profile="repo", github_factory=lambda _: provider)
        inline = InlineReviewComment("file.txt", "Fixed text", 10, "RIGHT", 8, "RIGHT")
        request = PublicationGatewayRequest("publication", 17, "publisher", 2, "create_pull_request_review",
                                            body=frozen.body, commit_id=publication.head_sha, comments=(inline,))
        with patch.object(service, "_require_authority", return_value=scope):
            for rejected in (replace(request, commit_id="d" * 40), replace(request, body="edited"),
                             replace(request, comments=(replace(inline, path="other.txt"),)),
                             replace(request, comments=(replace(inline, body="edited"),)),
                             replace(request, comments=(replace(inline, start_line=7),))):
                with self.assertRaises(GitHubGatewayRejected):
                    service.execute(rejected)
            provider.create_pull_request_review.assert_not_called()
            service.execute(request)
        provider.create_pull_request_review.assert_called_once_with(
            "org/repo", 2, commit_id=publication.head_sha, body=frozen.body, comments=(inline,),
        )

    def test_historical_overflow_body_is_bound_to_its_original_owned_comment(self) -> None:
        from review_agent.domain.publication import PublicationId
        from review_agent.postgres.publications import HistoricalPublication

        key = "sha256:" + "c" * 64
        historical = HistoricalPublication(
            publication_id=PublicationId(1), review_number=1, repository="org/repo", pr_number=2, head_sha="a" * 40,
            publication_key=key, rendered_markdown="Historical report", rendered_blocks_json="",
            comment_ids=(101, 102), current_findings_count=0, superseding_review_number=2, superseding_comment_id=200,
            finalization_token="00000000-0000-4000-8000-000000000001", max_comment_bytes=2_000,
        )
        first_body, overflow_body = supersession_bodies(historical)
        self.assertIn("retained only", overflow_body)
        scope = publication_gateway_module._PublicationScope(1, "org/repo", 2, historical=historical)
        tokens, provider = Mock(), Mock()
        tokens.app_bot_login.return_value = "review-agent[bot]"
        service = ReviewPublicationGateway(postgres=Mock(), tokens=tokens, profile="repo", github_factory=lambda _: provider)
        original = IssueComment(102, f"Earlier text\n<!-- review-agent:canonical publication={key} part=2/2 -->", "review-agent[bot]")
        request = PublicationGatewayRequest("posted_publication", 3, None, None, "update_issue_comment",
                                            body=overflow_body, comment_id=102, finalization_token=historical.finalization_token)
        with patch.object(service, "_require_authority", return_value=scope):
            with self.assertRaises(GitHubGatewayRejected):
                service.execute(replace(request, body=first_body))
            for wrong in (replace(original, author_login="contributor"), replace(original, body=first_body)):
                provider.issue_comment_on_pull.return_value = wrong
                with self.assertRaises(GitHubGatewayRejected):
                    service.execute(request)
            provider.update_issue_comment.assert_not_called()
            provider.issue_comment_on_pull.return_value = original
            service.execute(request)
        provider.update_issue_comment.assert_called_once_with("org/repo", 102, overflow_body)

    def test_repository_comment_lookup_requires_the_exact_pull_request(self) -> None:
        provider = GitHubIssueCommentGateway("fixture")
        data = {"id": 31, "issue_url": "https://api.github.com/repos/org/repo/issues/2",
                "body": "Notice", "user": {"login": "app[bot]"}}
        with patch.object(provider, "_request_json", return_value=data):
            self.assertEqual(provider.issue_comment_on_pull("org/repo", 2, 31), IssueComment(31, "Notice", "app[bot]"))
            for repo, pr, comment in (("org/repo", 3, 31), ("org/other", 2, 31), ("org/repo", 2, 11)):
                with self.assertRaisesRegex(GitHubPublicationError, "publication_comment_not_authorized"):
                    provider.issue_comment_on_pull(repo, pr, comment)

    def test_failure_status_retries_the_requested_review_purpose(self) -> None:
        for purpose, title, command in (
            (ReviewPurpose.CODE, "AI code & security review", "/review"),
            (ReviewPurpose.DOCUMENTATION, "Documentation review", "/review docs"),
        ):
            for code in ("snapshot_superseded", "review_deliver_error"):
                with self.subTest(purpose=purpose, code=code):
                    body = failure_status_body(19, "a" * 40, code, purpose=purpose)
                    self.assertTrue(body.startswith(f"## {title} — "))
                    self.assertIn(f"post `{command}`", body)

    def test_failure_recovery_verifies_the_listed_notice_before_acknowledging_it(self) -> None:
        failure = Mock(run_id=20, head_sha="a" * 40, failure_code="review_deliver_error")
        scope = publication_gateway_module._PublicationScope(1, "org/repo", 2, failure=failure)
        body = failure_status_body(20, failure.head_sha, failure.failure_code)
        notice = IssueComment(102, body, "review-agent[bot]")
        tokens, provider = Mock(), Mock()
        tokens.app_bot_login.return_value = notice.author_login
        provider.list_issue_comments.return_value = [notice]
        service = ReviewPublicationGateway(postgres=Mock(), tokens=tokens, profile="repo", github_factory=lambda _: provider)
        create = PublicationGatewayRequest("failure_status", 20, "publisher", 2, "create_issue_comment", body=body)
        update = replace(create, operation="update_issue_comment", comment_id=notice.comment_id)
        with patch.object(service, "_require_authority", return_value=scope):
            for request in (create, update):
                for changed in (
                    GitHubPublicationError("missing", status=404), replace(notice, body="edited"),
                    replace(notice, author_login="contributor"),
                ):
                    provider.issue_comment_on_pull.side_effect = [changed]
                    with self.assertRaisesRegex(GitHubGatewayRetryable, "github_comment_recovery_unconfirmed"):
                        service.execute(request)
                provider.issue_comment_on_pull.side_effect = [notice]
                self.assertEqual(service.execute(request), notice)
                provider.issue_comment_on_pull.assert_called_with("org/repo", 2, 102)

            # A close blocks the edit, but only a surviving notice can be acknowledged.
            edited = replace(notice, body="Edited\n" + body)
            provider.list_issue_comments.return_value = [edited]
            provider.get_pull_request.return_value.state = "closed"
            provider.issue_comment_on_pull.side_effect = [GitHubPublicationError("missing", status=404), edited]
            with self.assertRaisesRegex(GitHubGatewayRetryable, "github_comment_recovery_unconfirmed"):
                service.execute(update)
            self.assertEqual(service.execute(update), edited)

            # A PR already closed on the publisher's first read needs only a direct lookup.
            verify = replace(update, operation="verify_issue_comment", body=None)
            wrong_run = replace(edited, body=failure_status_body(19, failure.head_sha, failure.failure_code))
            provider.issue_comment_on_pull.side_effect = [wrong_run, edited]
            with self.assertRaisesRegex(GitHubGatewayRetryable, "github_comment_recovery_unconfirmed"):
                service.execute(verify)
            self.assertEqual(service.execute(verify), edited)
        provider.create_issue_comment.assert_not_called()
        provider.update_issue_comment.assert_not_called()

    def test_failure_cleanup_binds_author_purpose_run_and_closing_marker(self) -> None:
        failure = Mock(run_id=20, head_sha="a" * 40, failure_code="review_deliver_error")
        scope = publication_gateway_module._PublicationScope(1, "org/repo", 2, failure=failure)
        tokens, provider = Mock(), Mock()
        tokens.app_bot_login.return_value = "review-agent[bot]"
        service = ReviewPublicationGateway(postgres=Mock(), tokens=tokens, profile="repo", github_factory=lambda _: provider)
        request = PublicationGatewayRequest("failure_status", 20, "publisher", 2, "delete_issue_comment", comment_id=50)
        old = IssueComment(50, failure_status_body(19, failure.head_sha, failure.failure_code), "review-agent[bot]")
        with patch.object(service, "_require_authority", return_value=scope):
            for rejected in (
                replace(old, author_login="contributor"), replace(old, body=old.body + "quoted by a review"),
                replace(old, body=failure_status_body(20, failure.head_sha, failure.failure_code)),
                replace(old, body=failure_status_body(19, failure.head_sha, failure.failure_code, purpose=ReviewPurpose.DOCUMENTATION)),
            ):
                provider.issue_comment_on_pull.return_value = rejected
                with self.assertRaises(GitHubGatewayRejected):
                    service.execute(request)
            with self.assertRaises(GitHubGatewayRejected):
                service.execute(replace(request, operation="create_issue_comment", comment_id=None, body="edited"))
            provider.delete_issue_comment.assert_not_called()
            provider.create_issue_comment.assert_not_called()
            provider.issue_comment_on_pull.return_value = old
            service.execute(request)
        provider.delete_issue_comment.assert_called_once_with("org/repo", 50)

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
        scope = publication_gateway_module._PublicationScope(
            9001, "CCimen/review-agent", 42, publication=Mock(
                head_sha="a" * 40, base_sha="b" * 40,
                parts=(Mock(status=PublicationPartStatus.POSTING, part_number=1, delivery=IssueCommentDelivery("published")),),
            )
        )
        scope.publication.plan.publication_key = "sha256:" + "c" * 64
        tokens.app_bot_login.return_value = "review-agent[bot]"
        github.get_pull_request.return_value = PullRequestState("open", False, "b" * 40, "a" * 40)
        github.list_issue_comments.return_value = []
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
            return_value=scope,
        ) as authorize:
            result = service.execute(request)
            self.assertEqual(result, github.create_issue_comment.return_value)
            tokens.token_for.assert_called_once_with(9001, purpose="publication")
            factory.assert_called_once_with("installation-token")

            def lose_lease_during_read(repository: str, number: int) -> PullRequestState:
                authorize.side_effect = GitHubGatewayRejected("publication_lease_lost")
                return github.get_pull_request.return_value

            github.get_pull_request.side_effect = lose_lease_during_read
            with self.assertRaises(GitHubGatewayRejected) as rejected:
                service.execute(request)
            self.assertEqual(rejected.exception.reason, "publication_lease_lost")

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
        scope = publication_gateway_module._PublicationScope(
            9001, "CCimen/review-agent", 42, publication=Mock(
                head_sha="a" * 40, base_sha="b" * 40,
                parts=(Mock(status=PublicationPartStatus.POSTING, part_number=1, delivery=IssueCommentDelivery("published")),),
            )
        )
        scope.publication.plan.publication_key = "sha256:" + "c" * 64
        tokens.app_bot_login.return_value = "review-agent[bot]"
        github.get_pull_request.return_value = PullRequestState("open", False, "b" * 40, "a" * 40)
        github.list_issue_comments.return_value = []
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

    def test_source_and_graph_credentials_are_scoped_to_their_lease_and_operation(self) -> None:
        runtime = Mock()
        runtime.transaction.return_value = nullcontext(Mock())
        tokens = Mock()
        service = ReviewGitHubGateway(
            postgres=runtime, tokens=tokens, profile="default-standard",
            github_factory=Mock(),
            graph_policy=GraphPolicy(enabled=True, embeddings="openai", openai_api_key="synthetic-test-key"),
        )
        fields = {"run_id": 51, "job_id": 61, "lease_generation": 7}
        source = ReviewSourceRequest.from_mapping({**fields, "operation": "pull"})
        archive = ReviewSourceRequest.from_mapping({**fields, "operation": "archive"})
        subject = ReviewSourceRequest.from_mapping({**fields, "operation": "graph_subject"})
        parser = embedding_proof(_SOURCE_ACCESS.graph)
        other = ReviewSourceAccess.for_lease(uuid4(), run_id=52, job_id=62, generation=7)
        with (
            patch.object(gateway_module.jobs, "require_source_access", return_value=_SOURCE_ACCESS),
            patch.object(gateway_module.review_runs, "get_run_scope", return_value=self._scope()),
            patch.object(gateway_module.github_app, "authorize_review_read"),
            patch.object(gateway_module, "read_review_pull") as pull,
            patch.object(gateway_module, "openai_embeddings", return_value={"data": []}) as provider,
        ):
            self.assertTrue(service.read_review_source(subject, proof=_SOURCE_ACCESS.graph).enabled)
            for request, denied in (
                (source, other.review), (source, _SOURCE_ACCESS.graph), (source, parser),
                (archive, _SOURCE_ACCESS.review), (archive, parser), (archive, other.graph),
            ):
                with self.assertRaisesRegex(GitHubGatewayRejected, "review_job_lease_lost"):
                    service.read_review_source(request, proof=denied)
            for denied in (_SOURCE_ACCESS.review, _SOURCE_ACCESS.graph, embedding_proof(other.graph)):
                with self.assertRaisesRegex(GitHubGatewayRejected, "review_job_lease_lost"):
                    service.embed_code_graph(GraphIdentity(51, 61, 7, denied), {})
            tokens.token_for.assert_not_called()
            provider.assert_not_called()
            self.assertIs(service.read_review_source(source, proof=_SOURCE_ACCESS.review), pull.return_value)
            result = service.embed_code_graph(
                GraphIdentity(51, 61, 7, parser),
                {"model": "text-embedding-3-small", "input": ["symbol"]},
            )
            self.assertEqual(result, {"data": []})
            pull.assert_called_once()
            provider.assert_called_once()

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
            service.read_review_source(request, proof=_SOURCE_ACCESS.review)

        self.assertEqual(authorize.call_count, 2)
        read.assert_called_once_with(github, scope)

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
            self.assertEqual(service.read_review_source(request, proof=_SOURCE_ACCESS.graph), b"archive")
            self.assertEqual(authority.call_count, 2)
        self.assertEqual(github.request_archive.call_args.args, (scope.repository, scope.head_sha))
        with patch.object(
            ReviewGitHubGateway, "_require_source_authority",
            side_effect=(scope, GitHubGatewayRejected("repository_not_authorized")),
        ), self.assertRaises(GitHubGatewayRejected):
            service.read_review_source(request, proof=_SOURCE_ACCESS.graph)

    def test_graph_disabled_never_downloads_repository_or_requests_token(self) -> None:
        tokens = Mock()
        service = ReviewGitHubGateway(postgres=Mock(), tokens=tokens, profile="default-standard")
        identity = {"run_id": 51, "job_id": 61, "lease_generation": 7}
        with patch.object(ReviewGitHubGateway, "_require_source_authority", return_value=self._scope()):
            subject = service.read_review_source(ReviewSourceRequest.from_mapping({
                **identity, "operation": "graph_subject",
            }), proof=_SOURCE_ACCESS.graph)
            self.assertFalse(subject.enabled)
            with self.assertRaises(GitHubGatewayRejected):
                service.read_review_source(ReviewSourceRequest.from_mapping({
                    **identity, "operation": "archive",
                }), proof=_SOURCE_ACCESS.graph)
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
            patch.object(gateway_module.jobs, "require_source_access", return_value=_SOURCE_ACCESS),
            patch.object(gateway_module.review_runs, "get_run_scope") as run_scope,
            patch.object(gateway_module.github_app, "authorize_review_read") as authorize,
        ):
            for scope in (self._scope(), replace(self._scope(), provider_repository_id=9002,
                                                repository="example/another", head_sha="c" * 40)):
                run_scope.return_value = scope
                subject = service.read_review_source(subject_request, proof=_SOURCE_ACCESS.graph)
                self.assertTrue(subject.enabled)
                self.assertEqual(subject.repository_id, scope.provider_repository_id)
                self.assertEqual(service.read_review_source(archive_request, proof=_SOURCE_ACCESS.graph), b"archive")
                self.assertEqual(github.request_archive.call_args.args, (scope.repository, scope.head_sha))
            authorize.side_effect = gateway_module.github_app.GitHubAppRepositoryUnauthorized("disabled")
            github.reset_mock()
            tokens.reset_mock()
            for request in (subject_request, archive_request):
                with self.assertRaisesRegex(GitHubGatewayRejected, "repository_not_authorized"):
                    service.read_review_source(request, proof=_SOURCE_ACCESS.graph)
            github.request_archive.assert_not_called()
            tokens.token_for.assert_not_called()

    def test_cloud_embeddings_require_opt_in_and_fresh_authority_after_provider_io(self) -> None:
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=Mock(), profile="default-standard",
            graph_policy=GraphPolicy(enabled=True, embeddings="openai", openai_api_key="synthetic-test-key"),
        )
        identity = GraphIdentity(51, 61, 7, embedding_proof(_SOURCE_ACCESS.graph))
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

    def test_cached_file_reads_still_check_authority_and_tokens(self) -> None:
        github = Mock()
        github.request_json.side_effect = [
            {"type": "file", "encoding": "base64", "size": len(body),
             "content": base64.b64encode(body).decode("ascii")}
            for body in (b"first\n", b"second\n")
        ]
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        service = ReviewGitHubGateway(
            postgres=Mock(), tokens=tokens, profile="default-standard",
            github_factory=Mock(return_value=github),
        )
        scope = self._scope()
        fields = {
            "operation": "file", "run_id": 51, "job_id": 61, "lease_generation": 7,
            "path": "a.py", "side": "head", "start_line": 1, "max_lines": 1, "max_chars": 1000,
        }
        request = ReviewSourceRequest.from_mapping(fields)
        sibling = ReviewSourceRequest.from_mapping({**fields, "path": "a.py "})
        with patch.object(
            ReviewGitHubGateway, "_require_source_authority",
            side_effect=(scope, scope, scope, scope, scope, GitHubGatewayRejected("review_job_lease_lost"),
                         GitHubGatewayRejected("repository_not_authorized")),
        ) as authority:
            self.assertEqual(service.read_review_source(request, proof=_SOURCE_ACCESS.review).content, "1: first")
            self.assertEqual(service.read_review_source(sibling, proof=_SOURCE_ACCESS.review).content, "1: second")
            with self.assertRaises(GitHubGatewayRejected):
                service.read_review_source(request, proof=_SOURCE_ACCESS.review)
            with self.assertRaises(GitHubGatewayRejected):
                service.read_review_source(request, proof=_SOURCE_ACCESS.review)
        self.assertEqual(authority.call_count, 7)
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
            result = service.read_review_source(request, proof=_SOURCE_ACCESS.review)
        self.assertEqual(result, ReviewFilePatch("ok", "@@ -0,0 +1,2 @@\n+first\n+second"))
        self.assertIn("ref=" + "a" * 40, github.request_json.call_args.args[0])

        opener = _Opener(json.dumps(result.to_mapping()).encode("utf-8"))
        client = ReviewGitHubGatewayClient(
            "http://review-github-gateway:8646",
            opener=cast(urllib.request.OpenerDirector, opener), source_proof=_SOURCE_ACCESS.review,
        )
        self.assertEqual(
            client.get_added_file_patch(
                run_id=51, job_id=61, lease_generation=7, path="a.ts", blob_sha=blob
            ),
            result,
        )
        self.assertEqual(
            json.loads(getattr(opener.requests[0], "data")),
            {**identity, "path": "a.ts", "blob_sha": blob},
        )
        refused = _Opener(json.dumps({"kind": "file_patch", "state": "too_large", "patch": "x"}).encode())
        with self.assertRaises(GitHubGatewayProtocolError):
            ReviewGitHubGatewayClient(
                "http://review-github-gateway:8646",
                opener=cast(urllib.request.OpenerDirector, refused), source_proof=_SOURCE_ACCESS.review,
            ).get_added_file_patch(
                run_id=51, job_id=61, lease_generation=7, path="a.ts", blob_sha=blob
            )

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
                service.read_review_source(request, proof=_SOURCE_ACCESS.review)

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
            service.read_review_source(request, proof=_SOURCE_ACCESS.review)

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
        self.assertEqual(
            _error_details(b'{"reason":"Not Found"}')[0],
            "github_gateway_invalid_response",
        )

    def test_malformed_gateway_retry_time_uses_a_one_minute_fallback(self) -> None:
        for value in ("broken", "2026-09-06T00:00:00", 12):
            with self.subTest(value=value):
                before = datetime.now(timezone.utc)
                reason, retry_at = _error_details(json.dumps({
                    "reason": "github_read_unavailable", "retry_at": value,
                }).encode())
                self.assertEqual(reason, "github_read_unavailable")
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
            opener=cast(urllib.request.OpenerDirector, opener), source_proof=_SOURCE_ACCESS.review,
        )

        result = client.get_review_pull(
            run_id=51,
            job_id=61,
            lease_generation=7,
        )

        self.assertEqual(result.repository, "CCimen/review-agent")
        request = opener.requests[0]
        self.assertEqual(request.get_header("Authorization"), f"Bearer {_SOURCE_ACCESS.review}")
        self.assertEqual(
            getattr(request, "full_url"),
            "http://review-github-gateway:8646/v1/review-sources/read",
        )
        self.assertEqual(
            json.loads(getattr(request, "data")),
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
        from review_agent.domain.publication import CheckRunDelivery
        delivery = CheckRunDelivery("Documentation review", "a" * 40,
            "review-agent:canonical publication=sha256:" + "b" * 64,
            "neutral", "Documentation changes recommended", "Full report")
        opener = _Opener(json.dumps(self.check()).encode())
        gateway = GitHubIssueCommentGateway("installation-token", opener=opener)
        created = gateway.create_check_run("team/service", delivery=delivery, summary="Full report")
        self.assertEqual(created.check_run_id, 11)
        payload = json.loads(opener.requests[0].data)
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
        from review_agent.domain.publication import CheckRunDelivery
        from review_agent.github.publication import CheckRun, CheckRunScan
        delivery = CheckRunDelivery("Documentation review", "a" * 40,
            "review-agent:canonical publication=sha256:" + "b" * 64,
            "neutral", "Docs result", "Frozen report")
        publication = Mock(head_sha="a" * 40, base_sha="b" * 40,
            parts=(Mock(status=PublicationPartStatus.POSTING, delivery=delivery),))
        scope = publication_gateway_module._PublicationScope(
            901, "team/service", 41, delivery, "Frozen report", publication=publication)
        check = CheckRun(11, delivery.name, delivery.head_sha, delivery.external_id, 17, "completed", "neutral")
        tokens = Mock()
        tokens.token_for.return_value = SimpleNamespace(value="installation-token")
        tokens.app_identity.return_value = SimpleNamespace(provider_app_id=17)
        provider = Mock()
        provider.get_pull_request.return_value = PullRequestState("open", False, "b" * 40, "a" * 40)
        provider.create_check_run.return_value = check
        service = ReviewPublicationGateway(postgres=Mock(), tokens=tokens,
            profile="default-standard", github_factory=Mock(return_value=provider))
        request = PublicationGatewayRequest.from_mapping({
            "scope_kind": "publication", "scope_id": 31, "lease_owner": "publisher", "lease_generation": 4,
            "operation": "create_check_run"})
        with patch.object(ReviewPublicationGateway, "_require_authority", return_value=scope):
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
            with self.assertRaises(GitHubGatewayRejected):
                service.execute(denied)
            provider.update_check_run.assert_not_called()
            cancel = replace(denied, check_run_id=check.check_run_id, cancelled=True)
            with self.assertRaisesRegex(GitHubGatewayRejected, "publication_check_not_stale"):
                service.execute(cancel)
            provider.update_check_run.assert_not_called()
            provider.get_pull_request.return_value = PullRequestState("open", False, "b" * 40, "c" * 40)
            provider.update_check_run.return_value = replace(check, conclusion="cancelled")
            self.assertEqual(service.execute(cancel), provider.update_check_run.return_value)

            # On retry, restore only the acknowledged, cancelled check on the current head.
            publication.parts = (Mock(status=PublicationPartStatus.POSTED, delivery=delivery, external_id=11),)
            publication.delivery_attempt_count = 2
            provider.update_check_run.reset_mock()
            provider.get_pull_request.return_value = PullRequestState("open", False, "b" * 40, "a" * 40)
            restore = replace(cancel, cancelled=False)
            with self.assertRaises(GitHubGatewayRejected):
                service.execute(restore)
            cancelled = replace(check, conclusion="cancelled")
            provider.list_check_runs.return_value = CheckRunScan((replace(cancelled, check_run_id=99),), True, 17)
            with self.assertRaises(GitHubGatewayRejected):
                service.execute(denied)
            provider.list_check_runs.return_value = CheckRunScan((cancelled,), True, 17)
            with self.assertRaises(GitHubGatewayRejected):
                service.execute(request)
            provider.update_check_run.assert_not_called()
            provider.update_check_run.return_value = check
            self.assertEqual(service.execute(restore), check)
            provider.update_check_run.assert_called_once_with("team/service", 11, delivery=delivery,
                summary="Frozen report", cancelled=False)


if __name__ == "__main__":
    unittest.main()
