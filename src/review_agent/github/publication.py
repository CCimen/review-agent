"""Concrete GitHub delivery adapter for review publication."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from typing import Literal, NamedTuple, Protocol, cast

from ..domain.publication import CHECK_OUTPUT_MAX_BYTES, CheckConclusion, CheckRunDelivery
from ..https import SameOriginHttpsRedirectHandler
from ..settings import MAX_PUBLISH_MAX_BYTES
from .client import is_github_rate_limit_error, github_retry_at

_API_ROOT = "https://api.github.com"
_DEFAULT_MAX_ATTEMPTS = 3
_DEFAULT_REQUEST_TIMEOUT_SECONDS = 30.0
PROVIDER_RESPONSE_MAX_BYTES = 2_000_000
PUBLICATION_DEFAULT_MAX_PAGES = 3
PUBLICATION_REQUEST_MAX_PAGES = 10
COMMENT_RECOVERY_UNCONFIRMED = "github_comment_recovery_unconfirmed"
_RETRYABLE_METHODS = frozenset({"GET", "PATCH"})
ReviewCommentSide = Literal["LEFT", "RIGHT"]
IssueCommentReaction = Literal["+1", "confused", "eyes"]


@dataclass(frozen=True)
class PullRequestState:
    state: str
    draft: bool
    base_sha: str
    head_sha: str


@dataclass(frozen=True)
class IssueComment:
    comment_id: int
    body: str
    author_login: str = ""


@dataclass(frozen=True)
class InlineReviewComment:
    """One line or contiguous line range in a pull-request review."""

    path: str
    body: str
    line: int
    side: ReviewCommentSide
    start_line: int | None = None
    start_side: ReviewCommentSide | None = None


@dataclass(frozen=True)
class PullRequestReview:
    review_id: int
    body: str
    author_login: str
    commit_id: str
    state: str


@dataclass(frozen=True)
class PullRequestReviewComment:
    comment_id: int
    review_id: int
    body: str
    author_login: str
    path: str
    commit_id: str
    line: int | None
    side: ReviewCommentSide | None
    start_line: int | None
    start_side: ReviewCommentSide | None


@dataclass(frozen=True, slots=True)
class CheckRun:
    check_run_id: int
    name: str
    head_sha: str
    external_id: str
    app_id: int
    status: str
    conclusion: str | None


@dataclass(frozen=True, slots=True)
class CheckRunScan:
    check_runs: tuple[CheckRun, ...]
    complete: bool
    app_id: int


def check_run_from_json(value: object) -> CheckRun:
    code = "github_bad_check_run_response"
    root = _json_object(value, code)
    app = _json_object(root.get("app"), code)
    external_id = root.get("external_id")
    conclusion = root.get("conclusion")
    if external_id is not None and not isinstance(external_id, str):
        raise GitHubPublicationError(code)
    if conclusion is not None and not isinstance(conclusion, str):
        raise GitHubPublicationError(code)
    return CheckRun(
        _positive_int(root.get("id"), code), _nonempty_string(root.get("name"), code),
        _nonempty_string(root.get("head_sha"), code), external_id or "",
        _positive_int(app.get("id"), code), _nonempty_string(root.get("status"), code), conclusion,
    )


class GitHubPublicationGateway(Protocol):
    def list_check_runs(self, repository: str, *, max_pages: int = PUBLICATION_DEFAULT_MAX_PAGES) -> CheckRunScan: ...

    def create_check_run(self, repository: str) -> CheckRun: ...

    def update_check_run(self, repository: str, check_run_id: int, *, cancelled: bool = False) -> CheckRun: ...

    def current_user_login(self) -> str: ...

    def get_pull_request(self, repository: str, pr_number: int) -> PullRequestState: ...

    def list_issue_comments(
        self,
        repository: str,
        issue_number: int,
        *,
        max_pages: int = PUBLICATION_DEFAULT_MAX_PAGES,
        newest_first: bool = False,
    ) -> list[IssueComment]: ...

    def verify_issue_comment(
        self, repository: str, pr_number: int, comment_id: int
    ) -> IssueComment: ...

    def update_issue_comment(
        self, repository: str, comment_id: int, body: str
    ) -> IssueComment: ...

    def create_issue_comment(
        self, repository: str, issue_number: int, body: str
    ) -> IssueComment: ...

    def delete_issue_comment(self, repository: str, comment_id: int) -> None: ...

    def create_pull_request_review(
        self,
        repository: str,
        pr_number: int,
        *,
        commit_id: str,
        body: str,
        comments: Sequence[InlineReviewComment],
    ) -> PullRequestReview: ...

    def list_pull_request_review_comments(
        self,
        repository: str,
        pr_number: int,
        *,
        max_pages: int = PUBLICATION_DEFAULT_MAX_PAGES,
    ) -> list[PullRequestReviewComment]: ...


class GitHubPublicationError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        status: int | None = None,
        operation: str = "",
        retryable: bool = False,
        retry_at: datetime | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.operation = operation
        self.retryable = retryable
        self.retry_at = retry_at


def _comment_split_hint(data: bytes) -> int:
    # Scheduling hint only. The last UTF-8 character or object can be cut.
    # Never accept a comment or retain a body from an incomplete response.
    text = data.decode("utf-8", errors="replace")
    decoder = json.JSONDecoder()
    cursor = 0
    for complete in range(50):
        try:
            _, cursor = decoder.raw_decode(text, text.index("{", cursor))
        except (ValueError, RecursionError):
            return min(complete, 25)
    # At exactly the byte cap we may see only the separator before row 51.
    return 50 if text.find(",", cursor) >= 0 else 25


class _OversizedCommentPage(GitHubPublicationError):
    def __init__(self, link: str | None, split_hint: int | None = None) -> None:
        super().__init__("github_response_too_large", operation="list_issue_comments")
        self.link = link
        self.split_hint = split_hint


class GitHubPublicationAuthorityLost(GitHubPublicationError):
    """The durable authority for an in-flight publication is no longer live."""


def _owner_repo(repository: str) -> str:
    return urllib.parse.quote(repository, safe="/")


def _json_object(value: object, code: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise GitHubPublicationError(code)
    return cast(dict[str, object], value)


def _json_list(value: object, code: str) -> list[object]:
    if not isinstance(value, list):
        raise GitHubPublicationError(code)
    return cast(list[object], value)


def _positive_int(value: object, code: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise GitHubPublicationError(code)
    return value


def _nonempty_string(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GitHubPublicationError(code)
    return value


def _optional_positive_int(value: object, code: str) -> int | None:
    if value is None:
        return None
    return _positive_int(value, code)


def _optional_review_side(value: object, code: str) -> ReviewCommentSide | None:
    if value is None:
        return None
    if value not in {"LEFT", "RIGHT"}:
        raise GitHubPublicationError(code)
    return cast(ReviewCommentSide, value)


def _last_page_from_link_header(value: str | None) -> int:
    if value is None:
        return 1
    for item in value.split(","):
        parts = [part.strip() for part in item.split(";")]
        if 'rel="last"' not in parts[1:]:
            continue
        target = parts[0]
        if not target.startswith("<") or not target.endswith(">"):
            break
        pages = urllib.parse.parse_qs(
            urllib.parse.urlsplit(target[1:-1]).query
        ).get("page")
        if pages is not None and len(pages) == 1 and pages[0].isdigit():
            page = int(pages[0])
            if page > 0:
                return page
        break
    raise GitHubPublicationError(
        "github_bad_comments_pagination",
        operation="list_issue_comments",
        retryable=False,
    )


def _github_failure_code(status: int, operation: str) -> str:
    suffix = f"_{operation}" if operation else ""
    if status in {401, 403, 404}:
        return f"github_{status}{suffix}"
    return f"github_http_{status}{suffix}"


def _inline_review_comment_payload(
    comment: InlineReviewComment,
) -> dict[str, object]:
    if not comment.path.strip() or comment.path != comment.path.strip():
        raise GitHubPublicationError("invalid_review_comment_path")
    if not comment.body.strip():
        raise GitHubPublicationError("invalid_review_comment_body")
    line = _positive_int(comment.line, "invalid_review_comment_line")
    if comment.side not in {"LEFT", "RIGHT"}:
        raise GitHubPublicationError("invalid_review_comment_side")

    payload: dict[str, object] = {
        "path": comment.path,
        "body": comment.body,
        "line": line,
        "side": comment.side,
    }
    if comment.start_line is None:
        if comment.start_side is not None:
            raise GitHubPublicationError("invalid_review_comment_range")
        return payload

    start_line = _positive_int(comment.start_line, "invalid_review_comment_start_line")
    if start_line >= line or comment.start_side not in {"LEFT", "RIGHT"}:
        raise GitHubPublicationError("invalid_review_comment_range")
    payload["start_line"] = start_line
    payload["start_side"] = comment.start_side
    return payload


def _review_comment_from_json(value: object) -> PullRequestReviewComment:
    code = "github_bad_review_comments_response"
    root = _json_object(value, code)
    user = _json_object(root.get("user"), code)
    return PullRequestReviewComment(
        comment_id=_positive_int(root.get("id"), code),
        review_id=_positive_int(root.get("pull_request_review_id"), code),
        body=_nonempty_string(root.get("body"), code),
        author_login=_nonempty_string(user.get("login"), code),
        path=_nonempty_string(root.get("path"), code),
        commit_id=_nonempty_string(root.get("commit_id"), code),
        line=_optional_positive_int(root.get("line"), code),
        side=_optional_review_side(root.get("side"), code),
        start_line=_optional_positive_int(root.get("start_line"), code),
        start_side=_optional_review_side(root.get("start_side"), code),
    )


class _TailSplit(NamedTuple):
    page: int
    width: int
    reads: int
    measured: bool = False


@dataclass(slots=True)
class CommentPageSizing:
    """Optional scheduling hint between scans of one publication."""

    tail_split: _TailSplit | None = None


def _short_tail_width(prefix: int) -> int:
    return next(width for width in (25, 20, 10, 5) if width <= prefix)


class GitHubIssueCommentGateway:
    def __init__(
        self,
        token: str,
        *,
        request_timeout_seconds: float = _DEFAULT_REQUEST_TIMEOUT_SECONDS,
        max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
        opener: urllib.request.OpenerDirector | None = None,
    ) -> None:
        token = token.strip()
        if not token:
            raise GitHubPublicationError("missing_publish_token")
        if isinstance(request_timeout_seconds, bool) or request_timeout_seconds <= 0:
            raise ValueError("request_timeout_seconds must be positive")
        if isinstance(max_attempts, bool) or max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        self._token = token
        self._request_timeout_seconds = request_timeout_seconds
        self._max_attempts = max_attempts
        self._opener = opener or urllib.request.build_opener(
            SameOriginHttpsRedirectHandler()
        )

    def _request_json(
        self,
        method: str,
        endpoint: str,
        *,
        payload: dict[str, object] | None = None,
        max_bytes: int = PROVIDER_RESPONSE_MAX_BYTES,
        operation: str = "",
    ) -> object:
        result, _, _ = self._request_json_with_token(
            method,
            endpoint,
            token=self._token,
            payload=payload,
            max_bytes=max_bytes,
            operation=operation,
        )
        return result

    def _request_json_with_token(
        self,
        method: str,
        endpoint: str,
        *,
        token: str,
        payload: dict[str, object] | None,
        max_bytes: int,
        operation: str,
        probe_split: bool = False,
    ) -> tuple[object, int, str | None]:
        if not endpoint.startswith("/") or "//" in endpoint:
            raise GitHubPublicationError("invalid_github_endpoint")
        body = None
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Hermes-PR-Review-Publisher/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"Bearer {token}",
        }
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"{_API_ROOT}{endpoint}", data=body, headers=headers, method=method
        )
        for attempt in range(self._max_attempts):
            try:
                with self._opener.open(
                    request, timeout=self._request_timeout_seconds
                ) as response:
                    data = response.read(max_bytes + 1)
                    status = int(getattr(response, "status", 200))
                    response_headers = getattr(response, "headers", None)
                    link_header = (
                        response_headers.get("Link")
                        if response_headers is not None
                        else None
                    )
            except urllib.error.HTTPError as exc:
                rate_limited = is_github_rate_limit_error(exc)
                retryable = (
                    rate_limited
                    or exc.code in {408, 425, 429}
                    or 500 <= exc.code <= 599
                )
                retry_at = (
                    github_retry_at(exc, rate_limited=rate_limited)
                    if retryable
                    else None
                )
                exc.close()
                if (
                    method in _RETRYABLE_METHODS
                    and retryable
                    and retry_at is None
                    and attempt + 1 < self._max_attempts
                ):
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise GitHubPublicationError(
                    _github_failure_code(exc.code, operation),
                    status=exc.code,
                    operation=operation,
                    retryable=retryable,
                    retry_at=retry_at,
                ) from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                raise GitHubPublicationError(
                    "github_unreachable", operation=operation, retryable=True
                ) from exc
            if len(data) > max_bytes:
                if operation == "list_issue_comments":
                    raise _OversizedCommentPage(link_header, _comment_split_hint(data) if probe_split else None)
                raise GitHubPublicationError(
                    "github_response_too_large",
                    operation=operation,
                    retryable=False,
                )
            if method == "DELETE" and not data:
                return {}, status, link_header
            try:
                return json.loads(data.decode("utf-8")), status, link_header
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GitHubPublicationError(
                    "github_invalid_json", operation=operation, retryable=False
                ) from exc
        raise GitHubPublicationError(
            "github_unreachable", operation=operation, retryable=True
        )

    def list_check_runs(
        self, repository: str, *, head_sha: str, name: str, app_id: int,
        max_pages: int = PUBLICATION_DEFAULT_MAX_PAGES,
    ) -> CheckRunScan:
        if not 1 <= max_pages <= PUBLICATION_REQUEST_MAX_PAGES:
            raise GitHubPublicationError("invalid_check_scan_bound")
        found: list[CheckRun] = []
        total: int | None = None
        for page in range(1, max_pages + 1):
            query = urllib.parse.urlencode({"check_name": name, "app_id": app_id, "filter": "all", "per_page": 100, "page": page})
            root = _json_object(self._request_json(
                "GET", f"/repos/{_owner_repo(repository)}/commits/{urllib.parse.quote(head_sha, safe='')}/check-runs?{query}",
                operation="list_check_runs",
            ), "github_bad_check_runs_response")
            count = root.get("total_count")
            if type(count) is not int or count < 0:
                raise GitHubPublicationError("github_bad_check_runs_response")
            if total is not None and count != total:
                return CheckRunScan(tuple(found), False, app_id)
            total = count
            values = _json_list(root.get("check_runs"), "github_bad_check_runs_response")
            if len(values) > 100:
                raise GitHubPublicationError("github_bad_check_runs_response")
            found.extend(check_run_from_json(value) for value in values)
            if len({item.check_run_id for item in found}) != len(found):
                return CheckRunScan(tuple(found), False, app_id)
            if len(values) < 100 or len(found) >= total:
                return CheckRunScan(tuple(found), len(found) == total, app_id)
        return CheckRunScan(tuple(found), False, app_id)

    def create_check_run(self, repository: str, *, delivery: CheckRunDelivery, summary: str) -> CheckRun:
        return check_run_from_json(self._request_json(
            "POST", f"/repos/{_owner_repo(repository)}/check-runs",
            payload=self._check_payload(delivery, summary=summary, create=True), operation="create_check_run",
        ))

    def update_check_run(self, repository: str, check_run_id: int, *, delivery: CheckRunDelivery, summary: str, cancelled: bool = False) -> CheckRun:
        return check_run_from_json(self._request_json(
            "PATCH", f"/repos/{_owner_repo(repository)}/check-runs/{check_run_id}",
            payload=self._check_payload(delivery, summary=summary, create=False, cancelled=cancelled), operation="update_check_run",
        ))

    @staticmethod
    def _check_payload(delivery: CheckRunDelivery, *, summary: str, create: bool, cancelled: bool = False) -> dict[str, object]:
        if len(summary.encode("utf-8")) > CHECK_OUTPUT_MAX_BYTES:
            raise GitHubPublicationError("check_output_too_large")
        conclusion: CheckConclusion = "cancelled" if cancelled else delivery.conclusion
        payload: dict[str, object] = {
            "name": delivery.name, "external_id": delivery.external_id,
            "status": "completed", "conclusion": conclusion,
            "output": {"title": "Documentation review superseded" if cancelled else delivery.title,
                       "summary": "This review snapshot is no longer current." if cancelled else summary},
        }
        if create:
            payload["head_sha"] = delivery.head_sha
        return payload

    def get_pull_request(self, repository: str, pr_number: int) -> PullRequestState:
        root = _json_object(
            self._request_json(
                "GET",
                f"/repos/{_owner_repo(repository)}/pulls/{pr_number}",
                operation="get_pull_request",
            ),
            "github_bad_pr_response",
        )
        base = _json_object(root.get("base"), "github_bad_pr_response")
        head = _json_object(root.get("head"), "github_bad_pr_response")
        return PullRequestState(
            state=str(root.get("state", "")),
            draft=bool(root.get("draft")),
            base_sha=str(base.get("sha", "")).lower(),
            head_sha=str(head.get("sha", "")).lower(),
        )

    def list_issue_comments(
        self,
        repository: str,
        issue_number: int,
        *,
        max_pages: int = PUBLICATION_DEFAULT_MAX_PAGES,
        newest_first: bool = False,
        sizing: CommentPageSizing | None = None,
    ) -> list[IssueComment]:
        endpoint = f"/repos/{_owner_repo(repository)}/issues/{issue_number}/comments"
        if type(max_pages) is not int or not 1 <= max_pages <= PUBLICATION_REQUEST_MAX_PAGES:
            raise GitHubPublicationError("invalid_comment_scan_bound")
        remaining = max_pages
        page_size = 100
        smaller = {100: 25, 50: 25, 25: 5, 20: 10, 10: 5, 5: 1}
        quarter_size = smaller[page_size]
        chunks_per_page = page_size // quarter_size
        seen_through = 0

        # Track a complete prefix up to 25 rows, or 50 if a half fits.
        # Read all actual comments from complete responses.
        split_hints: dict[int, int] = {}
        used_hint = False
        measured_split = None

        def exhausted() -> GitHubPublicationError:
            # Only retry a budget miss if the next scan can use a different
            # schedule. Discard a stale prediction or learn from a cold probe.
            retry = used_hint or measured_split is not None
            if sizing is not None and retry:
                sizing.tail_split = None if used_hint else measured_split
            return GitHubPublicationError(
                "github_comment_scan_budget_too_small", operation="list_issue_comments",
                retryable=retry,
            )

        def fetch(
            number: int, size: int, *, hint_page: int | None = None,
        ) -> tuple[list[IssueComment] | None, int]:
            nonlocal remaining, seen_through
            if remaining == 0:
                raise exhausted()
            remaining -= 1
            if size == page_size:
                hint_page = number
            try:
                raw, _, link = self._request_json_with_token(
                    "GET",
                    f"{endpoint}?per_page={size}&page={number}",
                    token=self._token,
                    payload=None,
                    max_bytes=PROVIDER_RESPONSE_MAX_BYTES,
                    operation="list_issue_comments",
                    probe_split=newest_first and hint_page is not None,
                )
            except _OversizedCommentPage as exc:
                if not remaining and used_hint:
                    raise exhausted() from exc
                if size == 1 or not remaining:
                    raise
                # Preserve discovery even when the response body was capped.
                link = exc.link
                if hint_page is not None and exc.split_hint is not None:
                    split_hints[hint_page] = exc.split_hint
                raw = None
                oversized = True
            else:
                oversized = False
            last = number
            if number == 1 or (link and ('rel="next"' in link or 'rel="last"' in link)):
                last = _last_page_from_link_header(link or None)
            # A terminal page can lose its next/last links after a deletion.
            # Empty probes don't advance seen_through.
            if last * size < seen_through:
                raise GitHubPublicationError("github_comments_changed", retryable=True)
            if oversized:
                return None, last
            items = _json_list(raw, "github_bad_comments_response")
            # Past the end, GitHub may link backwards to the last actual page.
            if (last < number and items) or (last > number and len(items) != size):
                raise GitHubPublicationError("github_bad_comments_pagination", retryable=True)
            if len(items) > size:
                raise GitHubPublicationError("github_bad_comments_response")
            if items:
                seen_through = max(seen_through, (number - 1) * size + len(items))
            result: list[IssueComment] = []
            for item in items:
                comment = _json_object(item, "github_bad_comments_response")
                user = _json_object(comment.get("user"), "github_bad_comments_response")
                result.append(IssueComment(
                    comment_id=_positive_int(comment.get("id"), "github_bad_comments_response"),
                    body=str(comment.get("body", "")),
                    author_login=str(user.get("login", "")),
                ))
            return result, last

        def split(number: int, size: int, last: int, reserved: int) -> list[IssueComment]:
            # Each smaller size divides the original window exactly. Read the
            # newest chunk first so a deletion causes overlap instead of a gap.
            available = remaining - reserved
            hint = split_hints.get(number) if size == page_size else None
            small = 50 if hint == 50 else smaller[size]
            # On the discovery recheck, one oversized quarter would cost
            # four probes plus five reads. Save a probe by reading the newer
            # half together and splitting the known oversized half directly.
            if (number < last and hint == quarter_size
                    and available == chunks_per_page - 1 + quarter_size // smaller[quarter_size]):
                small = page_size // 2
            # A capped first quarter can take a probe plus five reads.
            # If that cannot fit, pick a divisor of 100 covered by the prefix.
            if number == last and hint is not None and 5 <= hint < 25 and available <= 5:
                small = _short_tail_width(hint)
            count = size // small
            first = (number - 1) * count + 1
            tail = first + count - 1
            chunks: list[list[IssueComment]] = []
            oversized_probe = None
            end = tail
            if number == last:
                # When every read counts, start at the last affordable chunk.
                # Otherwise probe chunk two, so short windows that need
                # further splitting don't spend an extra read past the end.
                probe_number = first + (available - 1 if 2 <= available <= count else 1)
                probe, end = fetch(probe_number, small)
                if end < first or end > tail:
                    raise GitHubPublicationError("github_comments_changed", retryable=True)
                tail = end
                if end == probe_number:
                    if probe is None:
                        probe = split(end, small, end, reserved + end - first)
                    chunks.append(probe)
                elif probe is None:
                    # Only reuse the size signal. Read the actual comments in
                    # reverse order so changes cannot hide a shifted marker.
                    oversized_probe = probe_number
            for part in range(tail - len(chunks), first - 1, -1):
                if part == first and hint is not None and hint < small:
                    # Preserve the last page reported by the newer chunk.
                    # Only an empty tail probe can lack that boundary.
                    chunk = None
                    if number == last:
                        end = tail if any(chunks) else first
                elif part == oversized_probe:
                    chunk, end = None, tail
                else:
                    # A speculative half split may find the entire tail in
                    # the lower half. Its prefix also starts the original page.
                    lower = number == last and small == 50 and part == first and not any(chunks)
                    chunk, end = fetch(part, small, hint_page=number if lower else None)
                    if lower and chunk is None and end == first and 5 <= split_hints[number] < 25:
                        # Repartition all 100 rows: twenties do not divide 50.
                        return split(number, size, last, reserved)
                if number == last and end > tail:
                    raise GitHubPublicationError("github_comments_changed", retryable=True)
                # When reading backwards the final window has already been scanned.
                if newest_first and number < last and not (last - 1) * count < end <= last * count:
                    raise GitHubPublicationError("github_comments_changed", retryable=True)
                if chunk is None:
                    chunk = split(part, small, end, reserved + part - first)
                if (number < last or (chunks and chunks[-1])) and len(chunk) != small:
                    raise GitHubPublicationError("github_comments_changed", retryable=True)
                chunks.append(chunk)
            return [item for chunk in reversed(chunks) for item in chunk]

        first_page, last_page = fetch(1, page_size)
        first_page_reads = chunks_per_page if first_page is None else 1
        first_minimum = 2 if split_hints.get(1) == 50 else first_page_reads
        if newest_first and last_page > 1 and max_pages < 2:
            raise GitHubPublicationError("github_comment_scan_budget_too_small")
        lowest = 1
        if newest_first:
            # Page one is discovery only when the scan targets a distant tail.
            if last_page > max_pages:
                lowest = last_page - max_pages + 2
            pages = range(last_page, lowest - 1, -1)
        else:
            pages = range(1, max_pages + 1)

        comments: list[IssueComment] = []
        split_tail = False
        next_split = None
        for page in pages:
            # Recheck the first boundary after reading the tail. A deletion
            # can otherwise hide the comment that moved from page two to one.
            # A split scan must fit the recheck in the original request budget.
            recheck = newest_first and last_page > 1 and (remaining > 0 or split_tail)
            tail = newest_first and page == last_page and page > 1
            # A summary can start another quarter or push the old tail back
            # one page. Only the last page can use fewer than four quarters.
            # Reserve one read per intervening page and a first-page recheck.
            available = remaining - (page - 2)
            quarter_budget = min(chunks_per_page, available - first_minimum)
            can_plan = (
                newest_first and page > 1 and page >= last_page - 1
                # Finer splits of page one cannot fit even after skipping a probe.
                and split_hints.get(1, quarter_size) >= quarter_size
                and quarter_budget >= (2 if tail else chunks_per_page)
                and available - quarter_budget <= first_page_reads
            )
            halves = tail and remaining - page in (first_minimum, first_page_reads)
            plan = sizing.tail_split if can_plan and sizing is not None else None
            if plan is not None and (plan.page != page or not (halves or plan.width == quarter_size)):
                plan = None
            if plan is not None:
                used_hint = True
                split_hints[page] = plan.width
                items, last = None, last_page
            elif halves:
                # Skip a full probe if two halves and the recheck fit exactly.
                split_hints[page] = 50
                items, last = None, last_page
            elif page == 1 and (first_page is None or not recheck):
                items, last = first_page, last_page
            elif (
                newest_first and 1 < page < last_page
                and remaining == (page - 1) * chunks_per_page + first_page_reads
            ):
                items, last = None, last_page
            else:
                items, last = fetch(page, page_size)
                if newest_first and (last < page or last > last_page or items == []):
                    raise GitHubPublicationError("github_comments_changed", retryable=True)
            if items is None:
                # A second oversized data page consumes the savings from
                # skipping a probe. The discovery page is already budgeted.
                if page > 1:
                    measured_split = None
                split_tail = True
                reserved = page - lowest if newest_first else 0
                if reserved and lowest == 1:
                    reserved += first_page_reads - 1
                if plan is not None and plan.width == quarter_size:
                    # The first half of page one may fit while the second needs
                    # splitting. Probe the measured tail, not all spare quarters.
                    reserved = remaining - min(quarter_budget, plan.reads)
                before_split = remaining
                items = split(page, page_size, last, reserved)
                # Only predict a new quarter after seeing a real split.
                # Two reads can also mean two successful halves, so require
                # a capped first half in that case.
                reads = before_split - remaining
                hint = split_hints.get(page)
                quarters = (
                    hint is not None and hint >= quarter_size
                    and (hint == quarter_size or reads >= chunks_per_page - 1)
                    and reads <= chunks_per_page + 1
                    and (quarter_budget - 1) * quarter_size <= len(items) <= quarter_budget * quarter_size
                )
                if quarters:
                    if tail and quarter_budget >= 3:
                        next_split = _TailSplit(page, quarter_size, quarter_budget)
                    if can_plan and sizing is not None and reads >= chunks_per_page:
                        measured_split = _TailSplit(page, quarter_size, quarter_budget)
                elif halves and can_plan and sizing is not None:
                    # A near-full half can overflow on the next write. Never
                    # widen a measured split based on body bytes: that ignores
                    # the JSON overhead that already exceeded the cap.
                    if (reads == 2 and 5 <= len(items) <= quarter_size
                            and (plan is None or (not plan.measured and len(items) >= 2 * plan.width))):
                        length = sum(len(item.body.encode(errors="replace")) for item in items)
                        if 0 <= PROVIDER_RESPONSE_MAX_BYTES - length < MAX_PUBLISH_MAX_BYTES:
                            next_split = _TailSplit(page, _short_tail_width(len(items)), 2)
                    elif reads == 4 and hint is not None and 5 <= hint <= quarter_size:
                        # Two failed half probes followed by two complete chunks.
                        measured_split = _TailSplit(page, _short_tail_width(hint), 2, measured=True)
                if tail and not items:
                    raise GitHubPublicationError("github_comments_changed", retryable=True)
            comments.extend(reversed(items) if newest_first else items)
            if not newest_first and (
                len(items) < page_size or (not remaining and last == page)
            ):
                break
        if any(
            (a.comment_id <= b.comment_id if newest_first else a.comment_id >= b.comment_id)
            for a, b in pairwise(comments)
        ):
            raise GitHubPublicationError("github_comments_changed", retryable=True)
        if sizing is not None and newest_first and next_split is not None:
            sizing.tail_split = next_split
        return comments

    def issue_comment_on_pull(self, repository: str, pr_number: int, comment_id: int) -> IssueComment:
        """Verify the PR for an operation whose GitHub URL contains only a comment ID."""
        code = "github_bad_comment_response"
        owner_repo = _owner_repo(repository)
        root = _json_object(self._request_json(
            "GET", f"/repos/{owner_repo}/issues/comments/{comment_id}", operation="get_issue_comment",
        ), code)
        expected_issue = f"{_API_ROOT}/repos/{owner_repo}/issues/{pr_number}"
        if (_positive_int(root.get("id"), code) != comment_id
                or _nonempty_string(root.get("issue_url"), code).casefold() != expected_issue.casefold()):
            raise GitHubPublicationError("publication_comment_not_authorized")
        user = _json_object(root.get("user"), code)
        return IssueComment(comment_id, str(root.get("body", "")), _nonempty_string(user.get("login"), code))

    def update_issue_comment(
        self, repository: str, comment_id: int, body: str
    ) -> IssueComment:
        root = _json_object(
            self._request_json(
                "PATCH",
                f"/repos/{_owner_repo(repository)}/issues/comments/{comment_id}",
                payload={"body": body},
                operation="update_issue_comment",
            ),
            "github_bad_comment_response",
        )
        user = _json_object(root.get("user"), "github_bad_comment_response")
        return IssueComment(
            comment_id=_positive_int(root.get("id"), "github_bad_comment_response"),
            body=str(root.get("body", "")),
            author_login=str(user.get("login", "")),
        )

    def create_issue_comment(
        self, repository: str, issue_number: int, body: str
    ) -> IssueComment:
        root = _json_object(
            self._request_json(
                "POST",
                f"/repos/{_owner_repo(repository)}/issues/{issue_number}/comments",
                payload={"body": body},
                operation="create_issue_comment",
            ),
            "github_bad_comment_response",
        )
        user = _json_object(root.get("user"), "github_bad_comment_response")
        return IssueComment(
            comment_id=_positive_int(root.get("id"), "github_bad_comment_response"),
            body=str(root.get("body", "")),
            author_login=str(user.get("login", "")),
        )

    def create_issue_comment_reaction(
        self,
        repository: str,
        comment_id: int,
        content: IssueCommentReaction,
    ) -> bool:
        _, status, _ = self._request_json_with_token(
            "POST",
            f"/repos/{_owner_repo(repository)}/issues/comments/{comment_id}/reactions",
            token=self._token,
            payload={"content": content},
            max_bytes=PROVIDER_RESPONSE_MAX_BYTES,
            operation="create_issue_comment_reaction",
        )
        return status == 201

    def delete_issue_comment(self, repository: str, comment_id: int) -> None:
        self._request_json(
            "DELETE",
            f"/repos/{_owner_repo(repository)}/issues/comments/{comment_id}",
            max_bytes=0,
            operation="delete_issue_comment",
        )

    def create_pull_request_review(
        self,
        repository: str,
        pr_number: int,
        *,
        commit_id: str,
        body: str,
        comments: Sequence[InlineReviewComment],
    ) -> PullRequestReview:
        if not commit_id.strip() or commit_id != commit_id.strip():
            raise GitHubPublicationError("invalid_review_commit_id")
        if not body.strip():
            raise GitHubPublicationError("invalid_review_body")
        if not comments:
            raise GitHubPublicationError("review_comments_required")
        comment_payloads = [
            _inline_review_comment_payload(comment) for comment in comments
        ]
        operation = "create_pull_request_review"
        try:
            root = _json_object(
                self._request_json(
                    "POST",
                    f"/repos/{_owner_repo(repository)}/pulls/{pr_number}/reviews",
                    payload={
                        "commit_id": commit_id,
                        "body": body,
                        "event": "COMMENT",
                        "comments": comment_payloads,
                    },
                    operation=operation,
                ),
                "github_bad_review_response",
            )
            user = _json_object(root.get("user"), "github_bad_review_response")
            response_body = _nonempty_string(
                root.get("body"), "github_bad_review_response"
            )
            response_commit_id = _nonempty_string(
                root.get("commit_id"), "github_bad_review_response"
            )
            if (
                response_body != body
                or response_commit_id.casefold() != commit_id.casefold()
            ):
                raise GitHubPublicationError("github_bad_review_response")
            return PullRequestReview(
                review_id=_positive_int(root.get("id"), "github_bad_review_response"),
                body=response_body,
                author_login=_nonempty_string(
                    user.get("login"), "github_bad_review_response"
                ),
                commit_id=response_commit_id,
                state=_nonempty_string(root.get("state"), "github_bad_review_response"),
            )
        except GitHubPublicationError as exc:
            if exc.operation:
                raise
            raise GitHubPublicationError(
                exc.code, status=exc.status, operation=operation
            ) from exc

    def list_pull_request_review_comments(
        self,
        repository: str,
        pr_number: int,
        *,
        max_pages: int = PUBLICATION_DEFAULT_MAX_PAGES,
    ) -> list[PullRequestReviewComment]:
        comments: list[PullRequestReviewComment] = []
        for page in range(1, max_pages + 1):
            page_items = _json_list(
                self._request_json(
                    "GET",
                    f"/repos/{_owner_repo(repository)}/pulls/{pr_number}/comments"
                    f"?per_page=100&page={page}&sort=created&direction=desc",
                    operation="list_pull_request_review_comments",
                ),
                "github_bad_review_comments_response",
            )
            comments.extend(_review_comment_from_json(item) for item in page_items)
            if len(page_items) < 100:
                break
        return comments
