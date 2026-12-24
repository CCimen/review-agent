from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import unittest
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import psycopg


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = ROOT / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.review import (  # noqa: E402
    findings as review_findings,
    runs as review_runs,
)
from review_agent.publication import publish as publication_publish  # noqa: E402
from review_agent.domain.finding import (  # noqa: E402
    MAX_FINDINGS_PER_REVIEW,
    FindingInput,
)
from review_agent.domain.publication import (  # noqa: E402
    CheckRunDelivery,
    IssueCommentDelivery,
    PublicationDomainError,
    PublicationFindingInput,
    PublicationFindingOutcome,
    PublicationPartInput,
    PublicationPartType,
    PublicationPlan,
    resolve_publication_plan,
)
from review_agent.domain.review import (  # noqa: E402
    DiffState,
    ReviewPhase,
    ReviewPurpose,
    ReviewStatus,
)
from review_agent.github.publication import (  # noqa: E402
    CheckRun,
    CheckRunScan,
    CommentPageSizing,
    PUBLICATION_REQUEST_MAX_PAGES,
    GitHubPublicationError,
    InlineReviewComment,
    IssueComment,
    PullRequestReview,
    PullRequestReviewComment,
    PullRequestState,
)
from review_agent.github.gateway import GitHubGatewayRejected  # noqa: E402
from review_agent.github.gateway_client import ReviewGitHubGatewayClient  # noqa: E402
from review_agent.github.publication_gateway import (  # noqa: E402
    PublicationGatewayRequest,
    ReviewPublicationGateway,
    result_mapping,
)
from review_agent.postgres import feedback, publications, quality_report, reporting  # noqa: E402
from review_agent.postgres import findings as finding_store  # noqa: E402
from review_agent.postgres import github_app  # noqa: E402
from review_agent.postgres import jobs, parts as postgres_parts  # noqa: E402
from review_agent.postgres import review_runs as postgres_review_runs  # noqa: E402
from review_agent.postgres.runtime import (  # noqa: E402
    PostgreSQLRuntime,
    PostgreSQLUnavailable,
)
from review_agent.postgres.migrations import runner  # noqa: E402
from review_agent.cli.publisher import (  # noqa: E402
    PublicationWorker,
    PublisherPolicy,
)
from review_agent.settings import PostgresDatabaseUrl  # noqa: E402
from tests import support  # noqa: E402


DSN = os.environ.get("REVIEW_AGENT_POSTGRES_DSN", "")


class ProcessDeath(BaseException):
    pass


class FakePostgresPublicationGitHub:
    def __init__(self, runtime: PostgreSQLRuntime) -> None:
        self.runtime = runtime
        self.comments: list[IssueComment] = []
        self.review_comments: list[PullRequestReviewComment] = []
        self.next_comment_id = 700
        self.next_review_id = 800
        self.kill_after_create = False
        self.fail_on_call = False
        self.base_sha = "b" * 40
        self.head_sha = "a" * 40
        self.pull_state = "open"
        self.issue_comments_newest_first = False
        self.issue_comment_page_size: int | None = None
        self.create_calls = 0
        self.fail_on_create_call: int | None = None
        self.create_error: GitHubPublicationError | None = None
        self.fail_on_review_create = False
        self.list_issue_comments_calls = 0
        self.fail_on_list_call: int | None = None
        self.before_target_read: Callable[[], None] | None = None
        self.posted_publications: list[int] = []

    def list_check_runs(self, repository: str, *, max_pages: int = 3) -> CheckRunScan:
        self._outside_transaction()
        return CheckRunScan(tuple(getattr(self, "checks", [])), not getattr(self, "incomplete_check_scan", False), 17)

    def create_check_run(self, repository: str) -> CheckRun:
        self._outside_transaction()
        with self.runtime.transaction() as connection:
            row = connection.execute("SELECT id FROM review_agent.publications WHERE purpose = 'documentation' AND status = 'posting' ORDER BY id DESC LIMIT 1").fetchone()
            publication = publications.get_publication(connection, row[0])
        delivery = next(part.delivery for part in publication.parts if part.part_type is PublicationPartType.CHECK_RUN)
        assert isinstance(delivery, CheckRunDelivery)
        checks = getattr(self, "checks", [])
        check = CheckRun(900 + len(checks), delivery.name, delivery.head_sha, delivery.external_id, 17, "completed", delivery.conclusion)
        checks.append(check)
        self.checks = checks
        if getattr(self, "move_head_after_check", False):
            self.head_sha = "f" * 40
        if getattr(self, "kill_after_check_create", False):
            raise ProcessDeath("crash after check create")
        return check

    def update_check_run(self, repository: str, check_run_id: int, *, cancelled: bool = False) -> CheckRun:
        self._outside_transaction()
        check = next(item for item in self.checks if item.check_run_id == check_run_id)
        if cancelled:
            check = replace(check, conclusion="cancelled")
            self.checks = [check if item.check_run_id == check_run_id else item for item in self.checks]
        return check

    def for_publication(
        self,
        *,
        publication_id: int,
        lease_owner: str,
        lease_generation: int,
    ) -> FakePostgresPublicationGitHub:
        return self

    def for_failure_status(
        self,
        *,
        run_id: int,
        lease_owner: str,
        lease_generation: int,
    ) -> FakePostgresPublicationGitHub:
        return self

    def for_posted_publication(
        self, *, publication_id: int, finalization_token: str
    ) -> FakePostgresPublicationGitHub:
        self.posted_publications.append(publication_id)
        return self

    def _outside_transaction(self) -> None:
        if self.fail_on_call:
            raise AssertionError("GitHub must not be called on direct-ID recovery")
        metrics = self.runtime.pool_metrics()
        if metrics.available != metrics.size:
            raise AssertionError("database connection remained checked out during GitHub")

    def current_user_login(self) -> str:
        self._outside_transaction()
        return "review-agent[bot]"

    def get_pull_request(self, repository: str, pr_number: int) -> PullRequestState:
        self._outside_transaction()
        before_target_read = self.before_target_read
        self.before_target_read = None
        if before_target_read is not None:
            before_target_read()
        return PullRequestState(
            state=self.pull_state,
            draft=False,
            base_sha=self.base_sha,
            head_sha=self.head_sha,
        )

    def list_issue_comments(
        self,
        repository: str,
        issue_number: int,
        *,
        max_pages: int = 3,
        newest_first: bool = False,
        sizing: CommentPageSizing | None = None,
    ) -> list[IssueComment]:
        self._outside_transaction()
        self.list_issue_comments_calls += 1
        if self.fail_on_list_call == self.list_issue_comments_calls:
            raise GitHubPublicationError(
                "github_unreachable",
                operation="list_issue_comments",
                retryable=True,
            )
        self.issue_comments_newest_first = (
            self.issue_comments_newest_first or newest_first
        )
        if self.issue_comment_page_size is None:
            return (
                list(reversed(self.comments))
                if newest_first
                else list(self.comments)
            )
        page_size = self.issue_comment_page_size
        page_count = (len(self.comments) + page_size - 1) // page_size
        if not newest_first:
            return list(self.comments[: max_pages * page_size])
        if page_count > 1 and max_pages < 2:
            raise GitHubPublicationError(
                "github_comment_scan_budget_too_small",
                operation="list_issue_comments",
                retryable=False,
            )
        if page_count <= max_pages:
            return list(reversed(self.comments))
        tail_capacity = (max_pages - 1) * page_size
        return list(reversed(self.comments[-tail_capacity:]))

    def verify_issue_comment(self, repository: str, pr_number: int, comment_id: int) -> IssueComment:
        self._outside_transaction()
        for item in self.comments:
            if item.comment_id == comment_id:
                return item
        raise GitHubPublicationError("github_comment_recovery_unconfirmed", retryable=True)

    def create_issue_comment(
        self, repository: str, issue_number: int, body: str
    ) -> IssueComment:
        self._outside_transaction()
        self.create_calls += 1
        if self.create_error is not None:
            raise self.create_error
        if self.fail_on_create_call == self.create_calls:
            raise GitHubPublicationError(
                "github_unreachable",
                operation="create_issue_comment",
                retryable=True,
            )
        comment = IssueComment(
            comment_id=self.next_comment_id,
            body=body,
            author_login="review-agent[bot]",
        )
        self.next_comment_id += 1
        self.comments.append(comment)
        if self.kill_after_create:
            self.kill_after_create = False
            raise ProcessDeath
        return comment

    def update_issue_comment(
        self, repository: str, comment_id: int, body: str
    ) -> IssueComment:
        self._outside_transaction()
        for index, comment in enumerate(self.comments):
            if comment.comment_id != comment_id:
                continue
            updated = IssueComment(
                comment_id=comment_id,
                body=body,
                author_login=comment.author_login,
            )
            self.comments[index] = updated
            return updated
        raise GitHubPublicationError(
            "comment_not_found",
            operation="update_issue_comment",
            retryable=False,
        )

    def delete_issue_comment(self, repository: str, comment_id: int) -> None:
        self._outside_transaction()
        self.comments = [
            comment for comment in self.comments if comment.comment_id != comment_id
        ]

    def create_pull_request_review(
        self,
        repository: str,
        pr_number: int,
        *,
        commit_id: str,
        body: str,
        comments: Sequence[InlineReviewComment],
    ) -> PullRequestReview:
        self._outside_transaction()
        if self.fail_on_review_create:
            raise GitHubPublicationError(
                "github_unreachable",
                operation="create_pull_request_review",
                retryable=True,
            )
        review_id = self.next_review_id
        self.next_review_id += 1
        for index, comment in enumerate(comments, start=1):
            self.review_comments.append(
                PullRequestReviewComment(
                    comment_id=review_id * 10 + index,
                    review_id=review_id,
                    body=comment.body,
                    author_login="review-agent[bot]",
                    path=comment.path,
                    commit_id=commit_id,
                    line=comment.line,
                    side=comment.side,
                    start_line=comment.start_line,
                    start_side=comment.start_side,
                )
            )
        return PullRequestReview(
            review_id=review_id,
            body=body,
            author_login="review-agent[bot]",
            commit_id=commit_id,
            state="COMMENTED",
        )

    def list_pull_request_review_comments(
        self, repository: str, pr_number: int, *, max_pages: int = 3
    ) -> list[PullRequestReviewComment]:
        self._outside_transaction()
        return list(self.review_comments)


class PublicationDomainTests(unittest.TestCase):
    def test_quality_sections_publish_and_survive_history_with_v1_blocks(self) -> None:
        from review_agent.publication.partition import (
            historical_bodies, publication_content_budget, split_publication_body,
        )
        from review_agent.publication.renderer import (
            render_review,
            review_blocks_to_json,
        )

        findings = [
            {
                "local_reference": f"F{index}", "fingerprint": f"{index:064x}",
                "observation_id": index, "context_hash": "b" * 64,
                "rule_id": f"maintainability.example-{index}",
                "category": "maintainability", "path": "example.py", "line": index,
                "title": f"Clarify role {index}", "severity": "Low",
                "publication_score": 8, "evidence": "Å" * 150,
                "disproof_checks": "Nearby usage checked.", "impact": "Role is unclear.",
                "smallest_fix": "Use the existing domain term.", "suggestion_available": False,
            }
            for index in range(1, 46)
        ]
        maximum = 11_000
        budget = publication_content_budget(
            "## AI code & security review", max_comment_bytes=maximum
        ) - 2
        rendered = render_review(
            repository="example/service", pr_number=41, head_sha="a" * 40,
            findings=findings, closed=[], still_present=[], partially_resolved=[],
            new_refs=[], not_checked_refs=[], max_block_bytes=budget,
        )
        grouped = [
            block for block in rendered.blocks
            if "<strong>Code quality and readability" in block.markdown
        ]
        self.assertGreater(len(grouped), 1)
        for block in grouped:
            self.assertEqual(block.kind, "finding")
            self.assertLessEqual(len(block.markdown.encode()), budget)
        key = "sha256:" + "b" * 64
        blocks_json = review_blocks_to_json(rendered.blocks)
        parts = split_publication_body(
            rendered.markdown, publication_key=key,
            max_comment_bytes=maximum, rendered_blocks_json=blocks_json,
        )
        resolve_publication_plan(
            publication_key=key, rendered_markdown=rendered.markdown,
            rendered_blocks_schema_version=1, rendered_blocks=json.loads(blocks_json),
            parts=tuple(
                PublicationPartInput(
                    part_type=PublicationPartType.SUMMARY if part.part_number == 1 else PublicationPartType.CONTINUATION,
                    part_number=part.part_number, payload_schema_version=1,
                    payload={"body": part.body},
                ) for part in parts
            ),
            findings=tuple(
                PublicationFindingInput(
                    finding_id=index, source_finding_occurrence_id=index,
                    source_review_run_id=1, local_reference=f"F{index}",
                    outcome=PublicationFindingOutcome.CURRENT,
                ) for index in range(1, 46)
            ),
        )
        joined = "\n".join(part.body for part in parts)
        for index in range(1, 46):
            self.assertEqual(joined.count(f"### F{index} ·"), 1)
        for part in parts:
            self.assertLessEqual(len(part.body.encode()), maximum)
            self.assertEqual(part.body.count("<details>"), part.body.count("</details>"))
            self.assertNotRegex(part.body, r"</details>\n[^\n]")
        history = historical_bodies(
            {
                "review_number": 1, "repository": "example/service", "pr_number": 41,
                "head_sha": "a" * 40, "publication_key": key,
                "rendered_markdown": rendered.markdown, "rendered_blocks_json": blocks_json,
                "current_findings_count": 45, "superseded_by_review_number": 2,
                "superseded_by_comment_id": 700,
            }, max_comment_bytes=maximum, target_parts=len(parts),
        )
        for part in history:
            self.assertLessEqual(len(part.body.encode()), maximum)
            self.assertEqual(part.body.count("<details>"), part.body.count("</details>"))

    def test_a_split_review_starts_its_next_comment_at_the_handoff(self) -> None:
        from review_agent.publication.partition import split_publication_body
        from review_agent.publication.renderer import (
            render_review,
            review_blocks_to_json,
        )

        findings = [
            {
                "local_reference": f"F{index}", "fingerprint": f"{index:064x}",
                "observation_id": index, "context_hash": "b" * 64,
                "rule_id": f"correctness.example-{index}", "category": "correctness",
                "path": "example.py", "line": index, "title": f"Guard state {index}",
                "severity": "Medium", "publication_score": 8, "evidence": "Ä" * 300,
                "disproof_checks": "Callers checked.", "impact": "State is lost.",
                "smallest_fix": "Guard the owner.", "suggestion_available": False,
            }
            for index in range(1, 22)
        ]
        rendered = render_review(
            repository="example/service", pr_number=41, head_sha="a" * 40,
            findings=findings, closed=[], still_present=[], partially_resolved=[],
            new_refs=[], not_checked_refs=[], feedback_enabled=True,
        )
        # Only the tail overflows: greedy packing alone would put every finding
        # and fix brief in the first comment and leave a near-empty second one.
        maximum = len(rendered.markdown.encode()) - 1_500
        parts = split_publication_body(
            rendered.markdown, publication_key="sha256:" + "b" * 64,
            max_comment_bytes=maximum,
            rendered_blocks_json=review_blocks_to_json(rendered.blocks),
        )
        self.assertEqual(len(parts), 2)
        self.assertIn("### F21 ·", parts[0].body)
        self.assertNotIn("Copyable fix brief", parts[0].body)
        self.assertNotIn("### F", parts[1].body)
        self.assertIn("**Next:**", parts[1].body)

    def test_a_quoted_marker_in_a_finding_never_replaces_the_comment_marker(self) -> None:
        from review_agent.domain.publication import extract_publication_key
        from review_agent.publication.partition import split_publication_body
        from review_agent.publication.renderer import (
            render_review,
            review_blocks_to_json,
        )

        forged = "review-agent:canonical publication=sha256:" + "f" * 64
        rendered = render_review(
            repository="example/service", pr_number=41, head_sha="a" * 40,
            findings=[{
                "local_reference": "F1", "fingerprint": "1" * 64, "observation_id": 1,
                "context_hash": "b" * 64, "rule_id": "contracts.marker", "category": "contracts",
                "path": "example.py", "line": 3, "title": f"Quotes {forged}",
                "severity": "Medium", "publication_score": 8, "evidence": f"Text `{forged}`.",
                "disproof_checks": "Checked.", "impact": "Confusion.", "smallest_fix": "Fix.",
                "suggestion_available": False,
            }],
            closed=[], still_present=[], partially_resolved=[], new_refs=[], not_checked_refs=[],
        )
        key = "sha256:" + "b" * 64
        parts = split_publication_body(
            rendered.markdown, publication_key=key, max_comment_bytes=65_000,
            rendered_blocks_json=review_blocks_to_json(rendered.blocks),
        )
        self.assertEqual(len(parts), 1)
        # The fix brief carries the reviewer's text verbatim, ahead of the real marker.
        self.assertIn(forged, parts[0].body)
        self.assertEqual(extract_publication_key(parts[0].body), key)

    def test_shortened_history_keeps_coverage_disclosures_balanced(self) -> None:
        from review_agent.publication.partition import historical_bodies

        body = (
            "## AI code & security review\n\n"
            "<details>\n<summary>Coverage details</summary>\n\n"
            + "Retained evidence. " * 400
            + "\n\n</details>\n"
        )
        parts = historical_bodies(
            {
                "review_number": 1,
                "repository": "team/service",
                "pr_number": 41,
                "head_sha": "a" * 40,
                "publication_key": "sha256:" + "b" * 64,
                "rendered_markdown": body,
                "rendered_blocks_json": json.dumps(
                    [{"kind": "header", "markdown": body}]
                ),
                "current_findings_count": 0,
                "superseded_by_review_number": 2,
                "superseded_by_comment_id": 700,
            },
            max_comment_bytes=1_300,
            target_parts=2,
        )
        self.assertEqual(len(parts), 2)
        self.assertIn("Retained evidence", parts[0].body)
        for part in parts:
            self.assertLessEqual(len(part.body.encode()), 1_300)
            self.assertEqual(
                part.body.count("<details>"), part.body.count("</details>")
            )

    def test_plan_freezes_exact_bytes_and_canonical_payload_hashes(self) -> None:
        plan = resolve_publication_plan(
            publication_key="sha256:" + ("a" * 64),
            rendered_markdown="## Review\n\nExact bytes.\n",
            rendered_blocks_schema_version=1,
            rendered_blocks=(
                {"kind": "header", "markdown": "## Review"},
                {"kind": "finding", "markdown": "Exact bytes."},
            ),
            parts=(
                PublicationPartInput(
                    part_type=PublicationPartType.SUMMARY,
                    part_number=1,
                    payload_schema_version=1,
                    payload={
                        "body": (
                            "Exact bytes.\n\n<!-- review-agent:canonical publication="
                            + ("sha256:" + ("a" * 64))
                            + " part=1/1 -->"
                        ),
                        "labels": ["review", "safe"],
                    },
                ),
            ),
            findings=(
                PublicationFindingInput(
                    finding_id=11,
                    source_finding_occurrence_id=21,
                    source_review_run_id=31,
                    local_reference="F1",
                    outcome=PublicationFindingOutcome.CURRENT,
                ),
            ),
        )

        self.assertEqual(
            plan.rendered_hash,
            hashlib.sha256(plan.rendered_markdown.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            plan.parts[0].payload.canonical_json,
            (
                '{"body":"Exact bytes.\\n\\n<!-- review-agent:canonical '
                'publication=sha256:'
                + ("a" * 64)
                + ' part=1/1 -->","labels":["review","safe"]}'
            ),
        )
        self.assertEqual(
            plan.parts[0].payload.sha256,
            hashlib.sha256(
                plan.parts[0].payload.canonical_json.encode("utf-8")
            ).hexdigest(),
        )

    def test_plan_rejects_blocks_outside_the_version_one_renderer_contract(self) -> None:
        with self.assertRaisesRegex(PublicationDomainError, "kind is unsupported"):
            resolve_publication_plan(
                publication_key="sha256:" + ("1" * 64),
                rendered_markdown="review\n",
                rendered_blocks_schema_version=1,
                rendered_blocks=({"kind": "summary", "markdown": "review"},),
                parts=(
                    PublicationPartInput(
                        part_type=PublicationPartType.SUMMARY,
                        part_number=1,
                        payload_schema_version=1,
                        payload={
                            "body": (
                                "review\n\n<!-- review-agent:canonical publication="
                                + ("sha256:" + ("1" * 64))
                                + " part=1/1 -->"
                            )
                        },
                    ),
                ),
                findings=(),
            )

    def test_current_finding_rejects_cross_run_evidence(self) -> None:
        with self.assertRaisesRegex(
            PublicationDomainError, "current finding must not have outcome evidence"
        ):
            resolve_publication_plan(
                publication_key="sha256:" + ("a" * 64),
                rendered_markdown="review\n",
                rendered_blocks_schema_version=1,
                rendered_blocks=({"kind": "header", "markdown": "review"},),
                parts=(
                    PublicationPartInput(
                        part_type=PublicationPartType.SUMMARY,
                        part_number=1,
                        payload_schema_version=1,
                        payload={
                            "body": (
                                "review\n\n<!-- review-agent:canonical publication="
                                + ("sha256:" + ("a" * 64))
                                + " part=1/1 -->"
                            )
                        },
                    ),
                ),
                findings=(
                    PublicationFindingInput(
                        finding_id=11,
                        source_finding_occurrence_id=21,
                        source_review_run_id=31,
                        local_reference="F1",
                        outcome=PublicationFindingOutcome.CURRENT,
                        outcome_evidence="not allowed",
                    ),
                ),
            )

    def test_issue_comment_payload_requires_its_publication_part_marker(self) -> None:
        with self.assertRaisesRegex(
            PublicationDomainError, "exact publication-part marker"
        ):
            resolve_publication_plan(
                publication_key="sha256:" + ("7" * 64),
                rendered_markdown="review\n",
                rendered_blocks_schema_version=1,
                rendered_blocks=({"kind": "header", "markdown": "review"},),
                parts=(
                    PublicationPartInput(
                        part_type=PublicationPartType.SUMMARY,
                        part_number=1,
                        payload_schema_version=1,
                        payload={"body": "marker missing"},
                    ),
                ),
                findings=(),
            )


@unittest.skipUnless(DSN, "run through scripts/check_postgres_schema.sh")
class PostgreSQLPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        with psycopg.connect(DSN, autocommit=True) as connection:
            connection.execute("DROP SCHEMA IF EXISTS review_agent CASCADE")
        with psycopg.connect(DSN) as connection:
            runner.apply_migrations(connection)
        self.runtime = PostgreSQLRuntime(PostgresDatabaseUrl(DSN))
        self.runtime.open()
        self.addCleanup(self.runtime.close)

    @staticmethod
    def finding(**overrides: object) -> FindingInput:
        item = FindingInput(
            rule_id="correctness.boolean-default",
            category="correctness",
            path="backend/changed.py",
            line=7,
            symbol="handler",
            anchor="feature default",
            title="Boolean default remains disabled",
            severity="High",
            publication_score=9,
            confidence=0.9,
            evidence="Concrete evidence.",
            disproof_checks="Checked the guard.",
            impact="The feature remains unavailable.",
            smallest_fix="Restore the enabled default.",
            introduced_by_diff=True,
        )
        return replace(item, **overrides)

    def start_recorded_run(
        self,
        *,
        request_key: str = "github:issue-comment:publication-1",
        findings: tuple[FindingInput, ...] | None = None,
        changed_files: tuple[review_runs.RunChangedFile, ...]
        | None = None,
        pr_number: int = 41,
        purpose: ReviewPurpose = ReviewPurpose.CODE,
    ) -> tuple[
        postgres_review_runs.ReviewRunId, review_findings.FindingBatch
    ]:
        inputs = findings if findings is not None else (self.finding(),)
        if changed_files is None:
            changed_files = tuple(
                review_runs.RunChangedFile(
                    path=path, change_status="modified"
                )
                for path in sorted(
                    {item.path for item in inputs} or {"backend/changed.py"}
                )
            )
        paths = [item.path for item in changed_files]
        result = support.start_review(
            self.runtime,
            review_runs.RunRequest(
                provider="github",
                provider_repository_id=981,
                repository="team/service",
                pr_number=pr_number,
                base_sha="b" * 40,
                head_sha="a" * 40,
                policy_revision="profile@1",
                resolved_config_schema_version=1,
                resolved_config={"profile": "default-standard"},
                request_key=request_key,
                purpose=purpose,
            ),
        )
        assert isinstance(result, postgres_review_runs.StartedRun)
        support.register_changed_files(
            self.runtime,
            run_id=result.run.id,
            files=changed_files,
            changed_files_reported=len(paths),
            registration_complete=True,
        )
        if purpose is ReviewPurpose.DOCUMENTATION:
            from review_agent.domain.finding import resolve_finding_content, finding_definition_hash
            from review_agent.domain.documentation_review import (
                DocumentationAssessment,
                FindingEvidence,
                EvidenceCitation,
                EvidenceRole,
            )
            from review_agent.postgres import documentation_reviews, findings as finding_store
            definitions = tuple(resolve_finding_content(item, context_hash="c" * 40) for item in inputs)
            # Publication tests start after the documentation validator's boundary.
            receipt = DocumentationAssessment(tuple(FindingEvidence(item.fingerprint, finding_definition_hash(item), item.path,
                "fixture", item.path, "Validated publication fixture", (EvidenceCitation(EvidenceRole.HEAD, item.path, item.line, item.line),), ()) for item in definitions), ())
            with self.runtime.transaction() as connection:
                documentation_reviews.initialize(connection, run_id=result.run.id, comparison_sha="c" * 40)
                documentation_reviews.store_assessment(connection, run_id=result.run.id, assessment=receipt)
                batch = finding_store.record_findings(connection, run_id=result.run.id, expected_head_sha="a" * 40, definitions=definitions)
        else:
            batch = review_findings.record_run_findings(
                self.runtime,
                run_id=result.run.id,
                head_sha="a" * 40,
                findings=inputs,
                changed_files=tuple(
                    review_findings.ChangedFileContext(
                        path=path,
                        context_hash="c" * 40,
                        context_hash_source="blob",
                    )
                    for path in paths
                ),
            )
        with self.runtime.transaction() as connection:
            for phase in (
                ReviewPhase.FETCHING_PR,
                ReviewPhase.COLLECTING_DIFF,
                ReviewPhase.REVIEWING,
                ReviewPhase.RENDERING,
            ):
                postgres_review_runs.advance_phase(connection, result.run.id, phase)
        return result.run.id, batch

    def test_reconciles_observed_duplicates_and_preserves_independent_findings(
        self,
    ) -> None:
        from review_agent.postgres import feedback
        from review_agent.review import (
            feedback as review_feedback,
        )
        from review_agent.domain.feedback_commands import ReviewQualityFeedbackCommand
        from review_agent.domain.publication import PublicationId
        from review_agent.publication.planner import (
            PublicationPlanningError,
        )

        corpus = json.loads(
            (ROOT / "tests/fixtures/finding-reconciliation.json").read_text()
        )
        # Only presentation fields were observable; these stable identity fields
        # are synthetic and do not claim to reproduce the live recording order.
        inputs = {
            item["reference"]: self.finding(
                rule_id="performance.synthetic-" + item["reference"].lower(),
                symbol="synthetic_symbol",
                anchor="synthetic anchor " + item["reference"],
                **{
                    key: item[key]
                    for key in (
                        "path",
                        "line",
                        "title",
                        "category",
                        "evidence",
                        "impact",
                        "smallest_fix",
                    )
                },
                severity=item["severity"].split()[0],
            )
            for item in corpus["records"]
        }
        nearby = self.finding(
            path=inputs["F18"].path,
            symbol=inputs["F18"].symbol,
            evidence="A separate lease-expiry condition accepts already expired work.",
            impact="Expired work is dispatched even with capacity available.",
            smallest_fix="Reject expired leases in the dispatch predicate.",
        )
        first_run, first = self.start_recorded_run(
            request_key="github:issue-comment:reconcile-prior",
            findings=(inputs["F18"], inputs["F20"], nearby),
        )
        first_plan = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(first_run),
            previous_verdicts=[],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        github = FakePostgresPublicationGitHub(self.runtime)
        publication_publish.publish_publication(
            self.runtime,
            publication_id=first_plan.publication_id,
            github=github,
            max_comment_bytes=60_000,
        )
        run_id, current = self.start_recorded_run(
            request_key="github:issue-comment:reconcile-current",
            findings=(
                inputs["F18"],
                inputs["F21"],
                inputs["F22"],
                inputs["F20"],
                nearby,
            ),
        )
        with self.assertRaisesRegex(PublicationPlanningError, "same claim"):
            publication_publish.prepare_review_publication(
                self.runtime,
                run_id=int(run_id),
                previous_verdicts=[],
                feedback_enabled=True,
                max_comment_bytes=60_000,
            )
        canonical = first.items[0]
        aliases = current.items[1:3]
        prepared = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=[],
            finding_relationships=[
                {
                    "local_references": [
                        canonical.local_reference,
                        *(item.local_reference for item in aliases),
                    ],
                    "relationship": "same_root_cause",
                    "evidence": "All three identify the missing tenant admission default and the same finite-limit fix.",
                }
            ],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        self.assertEqual(prepared.findings_count, 3)
        with self.runtime.transaction() as connection:
            stored = publications.get_publication(
                connection, PublicationId(prepared.publication_id)
            )
            self.assertEqual(
                {
                    item.finding_id
                    for item in stored.plan.findings
                    if item.outcome.value == "current"
                },
                {int(item.finding_id) for item in first.items},
            )
            self.assertEqual(
                {
                    item.local_reference
                    for item in stored.plan.findings
                    if item.outcome.value == "reconciled"
                },
                {item.local_reference for item in aliases},
            )
            self.assertIn("reconciled", stored.plan.rendered_markdown)
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.pull_request_finding_groups"
                ).fetchone(),
                (0,),
            )
        publication_publish.publish_publication(
            self.runtime,
            publication_id=prepared.publication_id,
            github=github,
            max_comment_bytes=60_000,
        )
        with self.runtime.transaction() as connection:
            for alias in aliases:
                target = feedback.current_finding(
                    connection,
                    publication_id=PublicationId(prepared.publication_id),
                    local_reference=alias.local_reference,
                )
                assert target is not None
                self.assertEqual(
                    (target.finding_id, target.local_reference),
                    (canonical.finding_id, canonical.local_reference),
                )
        quality = review_feedback.record_feedback(
            self.runtime.transaction(),
            event_id="reconciled-quality-feedback",
            repository="team/service",
            pr_number=41,
            command=ReviewQualityFeedbackCommand(
                kind="review_quality",
                category="scope_confusion",
                reason="The duplicate reference now describes the canonical scope.",
                local_reference=aliases[0].local_reference,
            ),
            actor_user_id=123,
            authorization_version="sha256:" + "1" * 64,
            source_comment_id=998,
        )
        self.assertEqual(quality.status.value, "recorded")
        with self.runtime.transaction() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT local_reference FROM review_agent.review_quality_feedback WHERE id = %s",
                    (quality.feedback_id,),
                ).fetchone(),
                (canonical.local_reference,),
            )
        next_run, repeated = self.start_recorded_run(
            request_key="github:issue-comment:reconcile-repeat",
            findings=(inputs["F18"],),
        )
        self.assertEqual(repeated.items[0].finding_id, canonical.finding_id)
        self.assertEqual(repeated.items[0].fingerprint, canonical.fingerprint)
        self.assertEqual(repeated.items[0].local_reference, canonical.local_reference)
        with self.runtime.transaction() as connection:
            history = finding_store.repeat_history(
                connection, run_id=next_run, limit=MAX_FINDINGS_PER_REVIEW
            )
        self.assertEqual(
            {item.local_reference for item in history},
            {item.local_reference for item in first.items},
        )
        repeated_plan = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(next_run),
            previous_verdicts=[
                {
                    "local_reference": item.local_reference,
                    "verdict": "resolved",
                    "evidence": "The changed admission path now rejects this independent case.",
                }
                for item in first.items[1:]
            ],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        self.assertEqual(repeated_plan.findings_count, 1)
        publication_publish.publish_publication(
            self.runtime,
            publication_id=repeated_plan.publication_id,
            github=github,
            max_comment_bytes=60_000,
        )
        resolved_run, _ = self.start_recorded_run(
            request_key="github:issue-comment:reconcile-resolved",
            findings=(),
        )
        resolved_plan = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(resolved_run),
            previous_verdicts=[
                {
                    "local_reference": canonical.local_reference,
                    "verdict": "resolved",
                    "evidence": "The finite tenant admission default now covers the dispatch path.",
                }
            ],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        self.assertEqual(resolved_plan.findings_count, 0)
        publication_publish.publish_publication(
            self.runtime,
            publication_id=resolved_plan.publication_id,
            github=github,
            max_comment_bytes=60_000,
        )
        reappeared_run, reappeared = self.start_recorded_run(
            request_key="github:issue-comment:reconcile-reappeared",
            findings=(inputs["F18"], inputs["F21"], inputs["F22"]),
        )
        self.assertEqual(reappeared.items[0].finding_id, canonical.finding_id)
        reappeared_plan = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(reappeared_run),
            previous_verdicts=[],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        self.assertEqual(reappeared_plan.findings_count, 1)
        with self.runtime.transaction() as connection:
            stored = publications.get_publication(
                connection, PublicationId(reappeared_plan.publication_id)
            )
            self.assertEqual(
                [
                    item.local_reference
                    for item in stored.plan.findings
                    if item.outcome.value == "current"
                ],
                [canonical.local_reference],
            )

    def test_group_preserves_human_suppression_and_requires_reopen_before_split(
        self,
    ) -> None:
        from review_agent.domain.finding import (
            FindingDecision,
            FindingId,
            resolve_decision,
        )
        from review_agent.postgres import decisions
        from review_agent.publication.planner import (
            PublicationPlanningError,
        )

        def active_suppression(
            *, finding_id: FindingId, run_id: postgres_review_runs.ReviewRunId, context_hash: str
        ) -> FindingDecision | None:
            """Apply the live suppression policy to the latest stored decision."""
            with self.runtime.transaction() as connection:
                stored = decisions.latest_suppression_decisions(
                    connection, finding_ids=(finding_id,), current_run_id=run_id
                ).get(finding_id)
            if stored is None or not stored.is_active(current_context_hash=context_hash, now=datetime.now(timezone.utc)):
                return None
            return stored.latest

        inputs = (
            self.finding(anchor="a", evidence="The first guard admits expired work."),
            self.finding(
                anchor="b", evidence="Expired work passes the admission guard."
            ),
        )
        github = FakePostgresPublicationGitHub(self.runtime)

        def publish(
            run_id: postgres_review_runs.ReviewRunId, relationships: object = None
        ) -> int:
            prepared = publication_publish.prepare_review_publication(
                self.runtime,
                run_id=int(run_id),
                previous_verdicts=[],
                finding_relationships=relationships,
                feedback_enabled=True,
                max_comment_bytes=60_000,
            )
            result = publication_publish.publish_publication(
                self.runtime,
                publication_id=prepared.publication_id,
                github=github,
                max_comment_bytes=60_000,
            )
            self.assertEqual(result.status, "posted")
            return prepared.findings_count

        first_run, first = self.start_recorded_run(
            request_key="github:issue-comment:group-feedback-1",
            findings=inputs,
        )
        self.assertEqual(publish(first_run), 2)
        canonical, alias = sorted(
            first.items, key=lambda item: int(item.local_reference[1:])
        )
        with self.runtime.transaction() as connection:
            original = decisions.append_decision(
                connection,
                finding_id=alias.finding_id,
                occurrence_id=alias.occurrence_id,
                definition=resolve_decision(
                    decision="false_positive",
                    reason="The admission policy permits this case.",
                    actor="github:maintainer",
                    now=datetime.now(timezone.utc),
                ),
            )
        expanded_inputs = (
            *inputs,
            self.finding(
                anchor="c", evidence="The same admission guard lacks its expiry check."
            ),
        )
        second_run, second = self.start_recorded_run(
            request_key="github:issue-comment:group-feedback-2",
            findings=expanded_inputs,
        )
        self.assertEqual(
            publish(
                second_run,
                [
                    {
                        "local_references": [
                            item.local_reference for item in second.items
                        ],
                        "relationship": "same_root_cause",
                        "evidence": "All three observations identify the same admission guard.",
                    }
                ],
            ),
            0,
        )
        active = active_suppression(
            finding_id=canonical.finding_id,
            run_id=second_run,
            context_hash="c" * 40,
        )
        self.assertEqual(active, original)
        self.assertEqual(
            active_suppression(
                finding_id=second.items[2].finding_id,
                run_id=second_run,
                context_hash="c" * 40,
            ),
            original,
        )
        self.assertIsNone(
            active_suppression(
                finding_id=canonical.finding_id,
                run_id=second_run,
                context_hash="d" * 40,
            )
        )
        third_run, current = self.start_recorded_run(
            request_key="github:issue-comment:group-feedback-3",
            findings=expanded_inputs,
        )
        split = [
            {
                "local_references": [alias.local_reference],
                "relationship": "distinct",
                "evidence": "The two guards apply to separate admission paths and need independent fixes.",
            }
        ]
        with self.assertRaisesRegex(PublicationPlanningError, "reopened by a human"):
            publish(third_run, split)
        with self.runtime.transaction() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.finding_group_changes WHERE review_run_id = %s",
                    (third_run,),
                ).fetchone(),
                (0,),
            )
            current_alias = next(
                item for item in current.items if item.finding_id == alias.finding_id
            )
            decisions.append_decision(
                connection,
                finding_id=alias.finding_id,
                occurrence_id=current_alias.occurrence_id,
                definition=resolve_decision(
                    decision="reopen",
                    reason="Recheck the two distinct admission paths.",
                    actor="github:maintainer",
                    now=datetime.now(timezone.utc),
                ),
            )
        self.assertEqual(publish(third_run, split), 2)
        with self.runtime.transaction() as connection:
            history = decisions.decision_history(
                connection, finding_id=alias.finding_id
            )
            self.assertEqual(history[0], original)
            self.assertEqual(len(history), 2)
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.finding_group_changes"
                ).fetchone(),
                (6,),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT finding_id, canonical_finding_id FROM review_agent.pull_request_finding_groups "
                    "WHERE finding_id <> canonical_finding_id"
                ).fetchall(),
                [(second.items[2].finding_id, canonical.finding_id)],
            )

    def test_failed_publication_does_not_activate_a_finding_group(self) -> None:
        from review_agent.publication.planner import (
            PublicationPlanningError,
        )

        inputs = (
            self.finding(anchor="a", evidence="The first guard admits expired work."),
            self.finding(
                anchor="b", evidence="Expired work passes the admission guard."
            ),
        )
        run_id, batch = self.start_recorded_run(findings=inputs)
        relationships = [
            {
                "local_references": [item.local_reference for item in batch.items],
                "relationship": "same_root_cause",
                "evidence": "Both observations identify the same admission guard.",
            }
        ]
        with self.assertRaisesRegex(
            PublicationPlanningError, "does not belong to this PR"
        ):
            publication_publish.prepare_review_publication(
                self.runtime,
                run_id=int(run_id),
                previous_verdicts=[],
                finding_relationships=[
                    {
                        **relationships[0],
                        "local_references": [batch.items[0].local_reference, "F99"],
                    }
                ],
                feedback_enabled=True,
                max_comment_bytes=60_000,
            )
        prepared = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=[],
            finding_relationships=relationships,
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.create_error = GitHubPublicationError(
            "repository_not_authorized",
            operation="create_issue_comment",
            retryable=False,
        )
        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=prepared.publication_id,
            github=github,
            max_comment_bytes=60_000,
        )
        self.assertEqual(result.status, "failed")
        with self.runtime.transaction() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.pull_request_finding_groups"
                ).fetchone(),
                (0,),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.finding_group_changes"
                ).fetchone(),
                (2,),
            )
        next_run, _ = self.start_recorded_run(
            request_key="github:issue-comment:group-failure-retry",
            findings=inputs,
        )
        with self.runtime.transaction() as connection:
            history = finding_store.repeat_history(
                connection, run_id=next_run, limit=MAX_FINDINGS_PER_REVIEW
            )
        self.assertEqual(
            {item.local_reference for item in history},
            {item.local_reference for item in batch.items},
        )

    def test_alias_only_rereview_can_record_its_canonical_and_retry(self) -> None:
        from review_agent.publication.planner import (
            PublicationPlanningError,
        )

        inputs = (
            self.finding(anchor="a", evidence="The first guard admits expired work."),
            self.finding(
                anchor="b", evidence="Expired work passes the admission guard."
            ),
        )
        first_run, first = self.start_recorded_run(findings=inputs)
        prepared = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(first_run),
            previous_verdicts=[],
            finding_relationships=[
                {
                    "local_references": [item.local_reference for item in first.items],
                    "relationship": "same_root_cause",
                    "evidence": "Both observations identify the same guard.",
                }
            ],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        github = FakePostgresPublicationGitHub(self.runtime)
        publication_publish.publish_publication(
            self.runtime,
            publication_id=prepared.publication_id,
            github=github,
            max_comment_bytes=60_000,
        )
        canonical_index = min(
            range(len(first.items)),
            key=lambda index: int(first.items[index].local_reference[1:]),
        )
        run_id, _ = self.start_recorded_run(
            request_key="github:issue-comment:alias-only",
            findings=(inputs[1 - canonical_index],),
        )
        with self.assertRaisesRegex(
            PublicationPlanningError, "record the rechecked canonical finding F1"
        ):
            publication_publish.prepare_review_publication(
                self.runtime,
                run_id=int(run_id),
                previous_verdicts=[],
                feedback_enabled=True,
                max_comment_bytes=60_000,
            )
        with self.runtime.transaction() as connection:
            history = finding_store.repeat_history(
                connection, run_id=run_id, limit=MAX_FINDINGS_PER_REVIEW
            )
        canonical = next(
            item
            for item in history
            if item.local_reference == first.items[canonical_index].local_reference
        )
        subject = review_runs.RunSubject(
            repository="team/service", pr_number=41, run_id=int(run_id)
        )
        review_runs.reopen_live_finding_collection(
            self.runtime,
            subject,
            expected_head_sha="a" * 40,
        )
        recorded = review_findings.record_run_findings(
            self.runtime,
            run_id=run_id,
            head_sha="a" * 40,
            findings=(
                replace(
                    inputs[canonical_index],
                    rule_id=canonical.rule_id,
                    symbol=canonical.symbol,
                    anchor=canonical.anchor,
                    path=canonical.path,
                ),
            ),
            changed_files=(
                review_findings.ChangedFileContext(
                    path=canonical.path,
                    context_hash="c" * 40,
                    context_hash_source="blob",
                ),
            ),
        )
        self.assertEqual(
            recorded.items[0].finding_id, first.items[canonical_index].finding_id
        )
        review_runs.advance_live_phase(self.runtime, subject, "rendering")
        retry = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=[],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        self.assertEqual(retry.findings_count, 1)
        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=retry.publication_id,
            github=github,
            max_comment_bytes=60_000,
        )
        self.assertEqual(result.status, "posted")

    def test_newer_group_publication_survives_an_older_inflight_write(self) -> None:
        inputs = (
            self.finding(anchor="a", evidence="The first guard admits expired work."),
            self.finding(
                anchor="b", evidence="Expired work passes the admission guard."
            ),
        )
        run_id, batch = self.start_recorded_run(findings=inputs)
        relationships = [
            {
                "local_references": [item.local_reference for item in batch.items],
                "relationship": "same_root_cause",
                "evidence": "Both observations identify the same guard.",
            }
        ]
        prepared = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=[],
            finding_relationships=relationships,
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        github = FakePostgresPublicationGitHub(self.runtime)
        create_comment = github.create_issue_comment
        newer_publications: list[int] = []

        def publish_newer_during_write(
            repository: str, issue_number: int, body: str
        ) -> IssueComment:
            comment = create_comment(repository, issue_number, body)
            if github.create_calls == 1:
                with self.runtime.transaction() as connection:
                    run = postgres_review_runs.mark_superseded(connection, run_id)
                    jobs.reconcile_run_jobs(
                        connection, run_ids=(run.id,), status=run.status
                    )
                newer_run, _ = self.start_recorded_run(
                    request_key="github:issue-comment:newer-group",
                    findings=inputs,
                )
                newer = publication_publish.prepare_review_publication(
                    self.runtime,
                    run_id=int(newer_run),
                    previous_verdicts=[],
                    finding_relationships=relationships,
                    feedback_enabled=True,
                    max_comment_bytes=60_000,
                )
                result = publication_publish.publish_publication(
                    self.runtime,
                    publication_id=newer.publication_id,
                    github=github,
                    max_comment_bytes=60_000,
                )
                self.assertEqual(result.status, "posted")
                newer_publications.append(newer.publication_id)
            return comment

        with patch.object(
            github, "create_issue_comment", side_effect=publish_newer_during_write
        ):
            result = publication_publish.publish_publication(
                self.runtime,
                publication_id=prepared.publication_id,
                github=github,
                max_comment_bytes=60_000,
            )
        self.assertEqual(result.status, "stale")
        with self.runtime.transaction() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT id FROM review_agent.publications WHERE status = 'posted' AND superseded_at IS NULL"
                ).fetchall(),
                [(newer_publications[0],)],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT failure_code FROM review_agent.publications WHERE id = %s",
                    (prepared.publication_id,),
                ).fetchone(),
                ("finding_groups_changed",),
            )

    def test_conflicting_human_decisions_block_a_proposed_group(self) -> None:
        from review_agent.domain.finding import resolve_decision
        from review_agent.postgres import decisions
        from review_agent.publication.planner import (
            PublicationPlanningError,
        )

        run_id, batch = self.start_recorded_run(
            findings=(
                self.finding(
                    anchor="a", evidence="The first guard admits expired work."
                ),
                self.finding(
                    anchor="b", evidence="Expired work passes the admission guard."
                ),
            )
        )
        with self.runtime.transaction() as connection:
            for finding, disposition in zip(
                batch.items, ("false_positive", "reopen"), strict=True
            ):
                decisions.append_decision(
                    connection,
                    finding_id=finding.finding_id,
                    occurrence_id=finding.occurrence_id,
                    definition=resolve_decision(
                        decision=disposition,
                        reason="Explicit disposition of this finding.",
                        actor="github:maintainer",
                        now=datetime.now(timezone.utc),
                    ),
                )
        with self.assertRaisesRegex(
            PublicationPlanningError, "conflicting human decisions"
        ):
            publication_publish.prepare_review_publication(
                self.runtime,
                run_id=int(run_id),
                previous_verdicts=[],
                finding_relationships=[
                    {
                        "local_references": [
                            item.local_reference for item in batch.items
                        ],
                        "relationship": "same_root_cause",
                        "evidence": "Both observations identify the same guard.",
                    }
                ],
                feedback_enabled=True,
                max_comment_bytes=60_000,
            )
        with self.runtime.transaction() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.finding_group_changes"
                ).fetchone(),
                (0,),
            )

    def test_human_decision_after_preparation_invalidates_group_publication(
        self,
    ) -> None:
        from review_agent.domain.finding import resolve_decision
        from review_agent.postgres import decisions

        run_id, batch = self.start_recorded_run(
            findings=(
                self.finding(
                    anchor="a", evidence="The first guard admits expired work."
                ),
                self.finding(
                    anchor="b", evidence="Expired work passes the admission guard."
                ),
            )
        )
        prepared = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=[],
            finding_relationships=[
                {
                    "local_references": [item.local_reference for item in batch.items],
                    "relationship": "same_root_cause",
                    "evidence": "Both observations identify the same guard.",
                }
            ],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        with self.runtime.transaction() as connection:
            decisions.append_decision(
                connection,
                finding_id=batch.items[0].finding_id,
                occurrence_id=batch.items[0].occurrence_id,
                definition=resolve_decision(
                    decision="false_positive",
                    reason="A new human decision changes this group.",
                    actor="github:maintainer",
                    now=datetime.now(timezone.utc),
                ),
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=prepared.publication_id,
            github=github,
            max_comment_bytes=60_000,
        )
        self.assertEqual(result.status, "stale")
        self.assertEqual(github.create_calls, 0)
        with self.runtime.transaction() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.pull_request_finding_groups"
                ).fetchone(),
                (0,),
            )

    def test_human_decision_during_github_write_prevents_group_activation(self) -> None:
        from review_agent.domain.finding import resolve_decision
        from review_agent.postgres import decisions

        run_id, batch = self.start_recorded_run(
            findings=(
                self.finding(
                    anchor="a", evidence="The first guard admits expired work."
                ),
                self.finding(
                    anchor="b", evidence="Expired work passes the admission guard."
                ),
            )
        )
        prepared = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=[],
            finding_relationships=[
                {
                    "local_references": [item.local_reference for item in batch.items],
                    "relationship": "same_root_cause",
                    "evidence": "Both observations identify the same guard.",
                }
            ],
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        github = FakePostgresPublicationGitHub(self.runtime)
        create_comment = github.create_issue_comment

        def decide_during_write(
            repository: str, issue_number: int, body: str
        ) -> IssueComment:
            comment = create_comment(repository, issue_number, body)
            with self.runtime.transaction() as connection:
                decisions.append_decision(
                    connection,
                    finding_id=batch.items[0].finding_id,
                    occurrence_id=batch.items[0].occurrence_id,
                    definition=resolve_decision(
                        decision="false_positive",
                        reason="Human feedback arrived during the remote write.",
                        actor="github:maintainer",
                        now=datetime.now(timezone.utc),
                    ),
                )
            return comment

        with patch.object(
            github, "create_issue_comment", side_effect=decide_during_write
        ):
            result = publication_publish.publish_publication(
                self.runtime,
                publication_id=prepared.publication_id,
                github=github,
                max_comment_bytes=60_000,
            )
        self.assertEqual(result.status, "stale")
        self.assertEqual(github.create_calls, 1)
        with self.runtime.transaction() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT count(*) FROM review_agent.pull_request_finding_groups"
                ).fetchone(),
                (0,),
            )

    @staticmethod
    def plan(
        batch: review_findings.FindingBatch,
        *,
        key_character: str = "d",
        detailed_history: bool = False,
    ) -> PublicationPlan:
        finding = batch.items[0]
        publication_key = "sha256:" + (key_character * 64)
        blocks = (
            {"kind": "header", "markdown": "## Review"},
            {"kind": "finding", "markdown": "Exact persisted review."},
            {"kind": "feedback_help", "markdown": "React to give feedback."},
            {"kind": "metadata", "markdown": "<!-- review-agent: exact -->"},
        )
        if detailed_history:
            blocks = (
                {"kind": "header", "markdown": "## Review"},
                {
                    "kind": "finding",
                    "markdown": "First historical evidence.\n\n" + ("A" * 450),
                },
                {
                    "kind": "finding",
                    "markdown": "Second historical evidence.\n\n" + ("B" * 450),
                },
                {"kind": "feedback_help", "markdown": "Stale feedback instructions."},
                {"kind": "metadata", "markdown": "<!-- stale metadata -->"},
            )
        rendered_markdown = "\n\n".join(
            str(block["markdown"]).rstrip() for block in blocks
        ).rstrip() + "\n"
        return resolve_publication_plan(
            publication_key=publication_key,
            rendered_markdown=rendered_markdown,
            rendered_blocks_schema_version=1,
            rendered_blocks=blocks,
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
                            + " part=1/2 -->"
                        )
                    },
                ),
                PublicationPartInput(
                    part_type=PublicationPartType.CONTINUATION,
                    part_number=2,
                    payload_schema_version=1,
                    payload={
                        "body": (
                            "Exact continuation.\n\n"
                            "<!-- review-agent:canonical publication="
                            + publication_key
                            + " part=2/2 -->"
                        )
                    },
                ),
            ),
            findings=(
                PublicationFindingInput(
                    finding_id=int(finding.finding_id),
                    source_finding_occurrence_id=int(finding.occurrence_id),
                    source_review_run_id=int(batch.run_id),
                    local_reference=finding.local_reference,
                    outcome=PublicationFindingOutcome.CURRENT,
                ),
            ),
        )

    @staticmethod
    def suggestion_plan(
        batch: review_findings.FindingBatch,
        *,
        two_comments: bool = False,
    ) -> PublicationPlan:
        finding = batch.items[0]
        key = "sha256:" + ("8" * 64)
        comments: list[dict[str, object]] = [
            {
                "path": "backend/changed.py",
                "body": (
                    "```suggestion\nTrue\n```\n\n"
                    f"review-agent:canonical publication={key}"
                ),
                "line": 7,
                "side": "RIGHT",
            }
        ]
        if two_comments:
            comments.append(
                {
                    "path": "backend/changed.py",
                    "body": (
                        "```suggestion\nFalse\n```\n\n"
                        f"review-agent:canonical publication={key}"
                    ),
                    "line": 8,
                    "side": "RIGHT",
                }
            )
        return resolve_publication_plan(
            publication_key=key,
            rendered_markdown="review with suggestion\n",
            rendered_blocks_schema_version=1,
            rendered_blocks=(
                {"kind": "header", "markdown": "review with suggestion"},
            ),
            parts=(
                PublicationPartInput(
                    part_type=PublicationPartType.SUMMARY,
                    part_number=1,
                    payload_schema_version=1,
                    payload={
                        "body": (
                            "review with suggestion\n\n"
                            f"<!-- review-agent:canonical publication={key} "
                            "part=1/1 -->"
                        )
                    },
                ),
                PublicationPartInput(
                    part_type=PublicationPartType.SUGGESTION_REVIEW,
                    part_number=1,
                    payload_schema_version=1,
                    payload={
                        "body": "Optional atomic patch",
                        "comments": comments,
                    },
                ),
            ),
            findings=(
                PublicationFindingInput(
                    finding_id=int(finding.finding_id),
                    source_finding_occurrence_id=int(finding.occurrence_id),
                    source_review_run_id=int(batch.run_id),
                    local_reference=finding.local_reference,
                    outcome=PublicationFindingOutcome.CURRENT,
                ),
            ),
        )

    def test_prepare_atomically_persists_exact_plan_and_provenance(self) -> None:
        run_id, batch = self.start_recorded_run()
        plan = self.plan(batch)

        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=plan
            )
        with self.runtime.transaction() as connection:
            loaded = publications.get_publication(connection, prepared.id)

        self.assertEqual(loaded.plan, plan)
        self.assertEqual(loaded.status, publications.PublicationStatus.GENERATED)
        self.assertEqual(loaded.review_number, 1)
        self.assertEqual(
            loaded.plan.findings[0].source_review_run_id, int(run_id)
        )

        with self.runtime.transaction() as connection:
            same = publications.prepare_publication(
                connection, run_id=run_id, plan=plan
            )
        self.assertEqual(same.id, prepared.id)

    def test_application_prepares_and_reuses_the_frozen_postgres_plan(self) -> None:
        run_id, _ = self.start_recorded_run(
            request_key="github:issue-comment:application-preparation"
        )

        first = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=None,
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        repeated = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=None,
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )

        self.assertEqual(first, repeated)
        self.assertEqual(first.findings_count, 1)
        self.assertEqual(first.suggestions_count, 0)
        with self.runtime.transaction() as connection:
            stored = publications.get_publication(
                connection, publications.PublicationId(first.publication_id)
            )
        self.assertEqual(stored.status, publications.PublicationStatus.GENERATED)
        self.assertIn(
            f"review-agent:canonical publication={stored.plan.publication_key}",
            stored.parts[0].delivery.body,
        )

    def test_prepared_coverage_totals_are_independent_of_bounded_examples(self) -> None:
        paths = tuple(f"src/file{index:02}.py" for index in range(29))
        run_id, _ = self.start_recorded_run(
            findings=(),
            changed_files=tuple(
                review_runs.RunChangedFile(
                    path=path,
                    change_status="removed" if path == paths[-1] else "modified",
                )
                for path in paths
            ),
        )
        with self.runtime.transaction() as connection:
            postgres_parts.assign(
                connection, run_id=run_id, parts=(paths[:13], paths[13:26])
            )
        for selected, state in (
            (paths[:25], DiffState.UNAVAILABLE),
            (paths[25:26], DiffState.COMPLETE),
            (paths[26:28], DiffState.TRUNCATED),
        ):
            support.record_postgres_diff_observation(
                self.runtime,
                run_id=run_id,
                paths=selected,
                state=state,
                unavailable_reason=(
                    "patch_unavailable" if state is DiffState.UNAVAILABLE else ""
                ),
            )

        prepared = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=None,
            feedback_enabled=True,
            max_comment_bytes=60_000,
        )
        with self.runtime.transaction() as connection:
            stored = publications.get_publication(
                connection, publications.PublicationId(prepared.publication_id)
            )
        body = stored.plan.rendered_markdown
        before, _ = body.split("No current findings confirmed.")
        self.assertIn("complete diffs for 1 of 29 changed files", before)
        self.assertIn("26 of 29 registered files", before)
        self.assertIn("1 not fetched", before)
        self.assertIn("2 partially fetched", before)
        self.assertIn("25 unavailable", before)
        self.assertIn("coverage_state=incomplete\n", body)
        self.assertIn("changed_paths=29\n", body)
        self.assertIn("diff_exposed=1\n", body)
        self.assertIn("unavailable=25\n", body)
        self.assertIn("diff_truncated=2\n", body)
        self.assertIn("diff_unseen=1\n", body)
        self.assertEqual(sum(path in body for path in paths), 20)
        self.assertIn("Showing 20 of 28 registered files with incomplete diffs", body)
        self.assertIn("| `src` | 1 of 29 | 1 | 2 | 25 |", body)
        self.assertIn("GitHub did not provide a text patch", body)
        self.assertIn(
            "https://github.com/team/service/blob/" + "b" * 40 + "/src/file28.py",
            body,
        )

    def test_coverage_examples_fit_the_configured_comment_budget(self) -> None:
        paths = tuple(f"src/feature_{index:02}.py" for index in range(20))
        run_id, _ = self.start_recorded_run(
            findings=(),
            changed_files=tuple(
                review_runs.RunChangedFile(
                    path=path, change_status="modified"
                )
                for path in paths
            ),
        )
        support.record_postgres_diff_observation(
            self.runtime,
            run_id=run_id,
            paths=paths,
            state=DiffState.UNAVAILABLE,
            unavailable_reason="patch_unavailable",
        )
        prepared = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=None,
            feedback_enabled=True,
            max_comment_bytes=2_000,
        )
        with self.runtime.transaction() as connection:
            stored = publications.get_publication(
                connection, publications.PublicationId(prepared.publication_id)
            )
        body = stored.plan.rendered_markdown
        self.assertIn("0 of 20 changed files", body)
        self.assertIn("unavailable=20\n", body)
        self.assertIn("Findings may be missing.", body)
        self.assertGreater(sum(path in body for path in paths), 0)
        self.assertLess(sum(path in body for path in paths), len(paths))
        self.assertIn(
            "https://github.com/team/service/blob/" + "a" * 40, body
        )
        for part in stored.parts:
            assert isinstance(part.delivery, IssueCommentDelivery)
            self.assertLessEqual(len(part.delivery.body.encode("utf-8")), 2_000)
            self.assertEqual(
                part.delivery.body.count("<details>"),
                part.delivery.body.count("</details>"),
            )

    def test_claim_acknowledge_and_complete_use_short_exact_transitions(self) -> None:
        run_id, batch = self.start_recorded_run()
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
        with self.runtime.transaction() as connection:
            claim = publications.claim_publication(connection, prepared.id)
        self.assertTrue(claim.acquired)
        assert claim.publication.posting_started_at is not None

        with self.assertRaises(publications.InvalidPublicationTransition):
            with self.runtime.transaction() as connection:
                publications.complete_publication(
                    connection,
                    publication_id=prepared.id,
                    posting_started_at=claim.publication.posting_started_at,
                )

        for part, external_id in zip(
            claim.publication.parts, (501, 502), strict=True
        ):
            with self.runtime.transaction() as connection:
                acknowledged = publications.acknowledge_part(
                    connection,
                    publication_id=prepared.id,
                    part_type=part.part_type,
                    part_number=part.part_number,
                    external_id=external_id,
                    posting_started_at=claim.publication.posting_started_at,
                )
            self.assertEqual(acknowledged.external_id, external_id)

        with self.runtime.transaction() as connection:
            posted = publications.complete_publication(
                connection,
                publication_id=prepared.id,
                posting_started_at=claim.publication.posting_started_at,
            )
        self.assertEqual(posted.status, publications.PublicationStatus.POSTED)

    def test_only_one_concurrent_claim_acquires_generated_delivery(self) -> None:
        run_id, batch = self.start_recorded_run()
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )

        def claim() -> bool:
            with self.runtime.transaction() as connection:
                return publications.claim_publication(
                    connection, prepared.id
                ).acquired

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=2) as executor:
            acquired = list(executor.map(lambda _: claim(), range(2)))
        self.assertEqual(sorted(acquired), [False, True])

    def test_concurrent_publishers_claim_distinct_ready_reviews(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        first_run, first_batch = self.start_recorded_run(
            request_key="github:issue-comment:parallel-publication-one",
            pr_number=41,
        )
        second_run, second_batch = self.start_recorded_run(
            request_key="github:issue-comment:parallel-publication-two",
            pr_number=42,
        )
        with self.runtime.transaction() as connection:
            prepared = {
                publications.prepare_publication(
                    connection,
                    run_id=first_run,
                    plan=self.plan(first_batch, key_character="d"),
                ).id,
                publications.prepare_publication(
                    connection,
                    run_id=second_run,
                    plan=self.plan(second_batch, key_character="e"),
                ).id,
            }

        barrier = threading.Barrier(2)

        def claim(sequence: int) -> publications.PublicationId:
            with self.runtime.transaction() as connection:
                barrier.wait()
                result = publications.claim_next_publication(
                    connection,
                    lease_owner=f"publisher-{sequence}",
                    lease_duration=timedelta(minutes=2),
                )
            assert result is not None
            self.assertTrue(result.acquired)
            return result.publication.id

        with ThreadPoolExecutor(max_workers=2) as executor:
            claimed = set(executor.map(claim, range(2)))
        self.assertEqual(claimed, prepared)

    def test_expired_delivery_reclaims_with_a_new_fenced_generation(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:delivery-reclaim"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
        with self.runtime.transaction() as connection:
            first = publications.claim_next_publication(
                connection,
                lease_owner="publisher-one",
                lease_duration=timedelta(seconds=30),
            )
        assert first is not None
        self.assertEqual(first.publication.id, prepared.id)
        self.assertEqual(first.publication.delivery_lease_generation, 1)

        with self.runtime.transaction() as connection:
            connection.execute(
                """
                UPDATE review_agent.publications
                SET delivery_lease_expires_at = statement_timestamp()
                    - INTERVAL '1 second'
                WHERE id = %s
                """,
                (prepared.id,),
            )
        with self.runtime.transaction() as connection:
            reclaimed = publications.claim_next_publication(
                connection,
                lease_owner="publisher-two",
                lease_duration=timedelta(seconds=30),
            )
        assert reclaimed is not None
        self.assertEqual(reclaimed.publication.delivery_lease_generation, 2)
        self.assertEqual(reclaimed.publication.delivery_recovery_count, 1)

        with self.assertRaises(publications.PublicationLeaseLost):
            with self.runtime.transaction() as connection:
                publications.heartbeat_publication(
                    connection,
                    publication_id=prepared.id,
                    lease_owner="publisher-one",
                    lease_generation=1,
                    lease_duration=timedelta(seconds=30),
                )

    def test_generation_takeover_before_create_blocks_the_old_publisher(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:lease-takeover-before-write"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
            first = publications.claim_publication(
                connection,
                prepared.id,
                lease_owner="publisher-one",
                lease_duration=timedelta(seconds=30),
            )

        def take_over() -> None:
            with self.runtime.transaction() as connection:
                connection.execute(
                    "UPDATE review_agent.publications "
                    "SET delivery_lease_expires_at = statement_timestamp() "
                    "- INTERVAL '1 second' WHERE id = %s",
                    (prepared.id,),
                )
                publications.claim_publication(
                    connection,
                    prepared.id,
                    lease_owner="publisher-two",
                    lease_duration=timedelta(seconds=30),
                    recover_expired=True,
                )

        github = FakePostgresPublicationGitHub(self.runtime)
        github.before_target_read = take_over
        with self.assertRaises(publications.PublicationLeaseLost):
            publication_publish.publish_publication(
                self.runtime,
                publication_id=int(prepared.id),
                github=github,
                max_comment_bytes=60_000,
                lease_owner="publisher-one",
                lease_generation=first.publication.delivery_lease_generation,
                posted_github=github,
            )

        self.assertEqual(github.create_calls, 0)

    def test_publication_heartbeat_survives_only_transient_database_failure(
        self,
    ) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:publication-heartbeat"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
            claim = publications.claim_publication(
                connection,
                prepared.id,
                lease_owner="publisher-one",
                lease_duration=timedelta(seconds=1),
            )
        worker = PublicationWorker(
            self.runtime,
            FakePostgresPublicationGitHub(self.runtime),
            PublisherPolicy(
                lease_duration=timedelta(seconds=1),
                heartbeat_interval=timedelta(milliseconds=1),
                retry_delay=timedelta(seconds=1),
                poll_interval=timedelta(milliseconds=1),
                max_comment_bytes=60_000,
            ),
            lease_owner="publisher-one",
            stop_event=threading.Event(),
        )
        lease_lost = threading.Event()

        with (
            patch.object(
                publications,
                "heartbeat_publication",
                side_effect=(
                    PostgreSQLUnavailable("temporary outage"),
                    publications.PublicationLeaseLost("lease replaced"),
                ),
            ) as heartbeat,
            self.assertLogs("review_agent.cli.publisher", level="WARNING"),
        ):
            worker._heartbeat(claim.publication, threading.Event(), lease_lost)

        self.assertTrue(lease_lost.is_set())
        self.assertEqual(heartbeat.call_count, 2)

    def test_posted_finalization_has_narrow_authority_after_lease_release(
        self,
    ) -> None:
        first_run, first_batch = self.start_recorded_run(
            request_key="github:issue-comment:posted-finalization-first"
        )
        with self.runtime.transaction() as connection:
            first = publications.prepare_publication(
                connection, run_id=first_run, plan=self.plan(first_batch)
            )
        direct_github = FakePostgresPublicationGitHub(self.runtime)
        publication_publish.publish_publication(
            self.runtime,
            publication_id=int(first.id),
            github=direct_github,
            max_comment_bytes=60_000,
        )

        second_run, second_batch = self.start_recorded_run(
            request_key="github:issue-comment:posted-finalization-second"
        )
        with self.runtime.transaction() as connection:
            second = publications.prepare_publication(
                connection,
                run_id=second_run,
                plan=self.plan(second_batch, key_character="e"),
            )
            claim = publications.claim_publication(
                connection,
                second.id,
                lease_owner="publisher-one",
                lease_duration=timedelta(seconds=30),
            )
        with patch.object(
            publication_publish,
            "_render_supersession",
            return_value=None,
        ):
            publication_publish.publish_publication(
                self.runtime,
                publication_id=int(second.id),
                github=direct_github,
                max_comment_bytes=60_000,
                lease_owner="publisher-one",
                lease_generation=claim.publication.delivery_lease_generation,
                posted_github=direct_github,
            )

        with self.runtime.transaction() as connection:
            history = publications.publication_for_supersession(
                connection, superseding_publication_id=second.id, claim_max_comment_bytes=60_000,
            )
        assert history is not None and history.finalization_token is not None
        canonical = publication_publish.supersession_bodies(history)[0]
        tokens = Mock()
        tokens.app_bot_login.return_value = "review-agent[bot]"
        tokens.token_for.return_value = Mock(value="installation-token")
        provider = Mock()
        provider.list_issue_comments.return_value = list(direct_github.comments)
        provider.issue_comment_on_pull.return_value = direct_github.comments[0]
        provider.update_issue_comment.return_value = IssueComment(
            direct_github.comments[0].comment_id,
            canonical,
            "review-agent[bot]",
        )
        gateway = ReviewPublicationGateway(
            postgres=self.runtime,
            tokens=tokens,
            profile="default-standard",
            github_factory=Mock(return_value=provider),
        )
        active = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "publication",
                "scope_id": int(second.id),
                "lease_owner": "publisher-one",
                "lease_generation": claim.publication.delivery_lease_generation,
                "operation": "current_user",
            }
        )
        posted = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "posted_publication",
                "finalization_token": history.finalization_token,
                "scope_id": int(second.id),
                "operation": "list_issue_comments",
                "max_pages": 1,
                "newest_first": False,
            }
        )
        arbitrary_update = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "posted_publication",
                "finalization_token": history.finalization_token,
                "scope_id": int(second.id),
                "operation": "update_issue_comment",
                "comment_id": 999_999,
                "body": "not authorized",
            }
        )
        authorized_update = PublicationGatewayRequest.from_mapping(
            {
                "scope_kind": "posted_publication",
                "finalization_token": history.finalization_token,
                "scope_id": int(second.id),
                "operation": "update_issue_comment",
                "comment_id": direct_github.comments[0].comment_id,
                "body": canonical,
            }
        )

        with patch.object(
            github_app, "authorize_review_publication", return_value=Mock()
        ):
            with self.assertRaises(GitHubGatewayRejected) as rejected:
                gateway.execute(active)
            with self.assertRaises(GitHubGatewayRejected):
                gateway.execute(replace(posted, finalization_token="00000000-0000-4000-8000-000000000001"))
            with self.assertRaises(GitHubGatewayRejected):
                gateway.execute(replace(authorized_update, body="unplanned historical summary"))
            self.assertEqual(gateway.execute(posted), [
                item for item in direct_github.comments if item.comment_id in history.comment_ids
            ])
            with self.assertRaises(GitHubGatewayRejected) as arbitrary:
                gateway.execute(arbitrary_update)
            result = gateway.execute(authorized_update)

            with self.runtime.transaction() as connection:
                publications.record_supersession_result(
                    connection,
                    publication_id=first.id,
                    failure_code=None,
                )
                late = publications.record_supersession_result(
                    connection, publication_id=first.id, failure_code="earlier_attempt_failed",
                )
                self.assertIsNone(late.failure_code)
            with self.assertRaises(GitHubGatewayRejected) as completed:
                gateway.execute(posted)

        self.assertEqual(rejected.exception.reason, "publication_lease_lost")
        self.assertEqual(
            arbitrary.exception.reason, "publication_comment_not_authorized"
        )
        self.assertEqual(
            completed.exception.reason, "publication_finalization_complete"
        )
        self.assertEqual(result, provider.update_issue_comment.return_value)

    def test_unavailable_database_before_create_blocks_the_provider_write(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:database-fails-before-write"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
            claim = publications.claim_publication(
                connection,
                prepared.id,
                lease_owner="publisher-one",
                lease_duration=timedelta(seconds=30),
            )

        github = FakePostgresPublicationGitHub(self.runtime)
        held_connections = ExitStack()

        def exhaust_pool() -> None:
            for _ in range(self.runtime.pool_metrics().maximum_size):
                held_connections.enter_context(self.runtime.transaction())

        github.before_target_read = exhaust_pool
        with held_connections:
            with self.assertRaises(PostgreSQLUnavailable):
                publication_publish.publish_publication(
                    self.runtime,
                    publication_id=int(prepared.id),
                    github=github,
                    max_comment_bytes=60_000,
                    lease_owner="publisher-one",
                    lease_generation=claim.publication.delivery_lease_generation,
                    posted_github=github,
                )

        self.assertEqual(github.create_calls, 0)

    def test_terminal_run_publication_is_retired_without_github_delivery(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:terminal-publication"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
            connection.execute(
                "UPDATE review_agent.publications SET delivery_available_at = statement_timestamp() "
                "+ INTERVAL '30 days' WHERE id = %s", (prepared.id,),
            )
            run = postgres_review_runs.mark_superseded(connection, run_id)
            jobs.reconcile_run_jobs(connection, run_ids=(run.id,), status=run.status)

        github = FakePostgresPublicationGitHub(self.runtime)
        worker = PublicationWorker(
            self.runtime,
            github,
            PublisherPolicy(
                lease_duration=timedelta(seconds=30),
                heartbeat_interval=timedelta(seconds=5),
                retry_delay=timedelta(seconds=1),
                poll_interval=timedelta(milliseconds=10),
                max_comment_bytes=60_000,
            ),
            lease_owner="terminal-run-test",
            stop_event=threading.Event(),
        )
        worker.run(once=True)

        with self.runtime.transaction() as connection:
            retired = publications.get_publication(connection, prepared.id)
        self.assertEqual(retired.status, publications.PublicationStatus.STALE)
        self.assertEqual(github.comments, [])

    def test_expired_final_attempt_fails_publication_and_run(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:exhausted-publication"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection,
                run_id=run_id,
                plan=self.plan(batch),
                delivery_max_attempts=1,
            )
            claimed = publications.claim_publication(
                connection,
                prepared.id,
                lease_owner="dead-publisher",
                lease_duration=timedelta(seconds=30),
            )
            connection.execute(
                """
                UPDATE review_agent.publications
                SET delivery_lease_expires_at = statement_timestamp()
                    - INTERVAL '1 second'
                WHERE id = %s
                """,
                (prepared.id,),
            )
        self.assertTrue(claimed.acquired)

        worker = PublicationWorker(
            self.runtime,
            FakePostgresPublicationGitHub(self.runtime),
            PublisherPolicy(
                lease_duration=timedelta(seconds=30),
                heartbeat_interval=timedelta(seconds=5),
                retry_delay=timedelta(seconds=1),
                poll_interval=timedelta(milliseconds=10),
                max_comment_bytes=60_000,
            ),
            lease_owner="recovery-publisher",
            stop_event=threading.Event(),
        )
        worker.run(once=True)

        with self.runtime.transaction() as connection:
            failed = publications.get_publication(connection, prepared.id)
            failed_run = postgres_review_runs.get_run(connection, run_id)
        self.assertEqual(failed.status, publications.PublicationStatus.FAILED)
        self.assertEqual(failed_run.status, ReviewStatus.FAILED)
        self.assertEqual(
            failed_run.failure_code, "publication_attempts_exhausted"
        )

    def test_stale_sweep_leaves_publication_recovery_to_the_publisher(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:stale-publication-lease"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
            claimed = publications.claim_publication(
                connection,
                prepared.id,
                lease_owner="stale-publisher",
                lease_duration=timedelta(minutes=5),
            )
            self.assertTrue(claimed.acquired)
            stale_at = datetime(2026, 8, 20, tzinfo=timezone.utc)
            connection.execute(
                """
                UPDATE review_agent.review_runs
                SET started_at = %s, last_heartbeat_at = %s
                WHERE id = %s
                """,
                (stale_at, stale_at, run_id),
            )
            connection.execute(
                """
                UPDATE review_agent.publications
                SET delivery_lease_expires_at = statement_timestamp()
                    - INTERVAL '1 second'
                WHERE id = %s
                """,
                (prepared.id,),
            )
            recovered = review_runs.mark_stale_runs_failed_in_transaction(
                connection,
                cutoff=datetime(2026, 8, 24, tzinfo=timezone.utc),
                repository=None,
                pr_number=None,
            )
            expired = publications.get_publication(connection, prepared.id)
            reclaimed = publications.claim_next_publication(
                connection,
                lease_owner="recovery-publisher",
                lease_duration=timedelta(minutes=5),
            )
            retained = publications.get_publication(connection, prepared.id)

        self.assertEqual(recovered, ())
        self.assertEqual(expired.status, publications.PublicationStatus.POSTING)
        self.assertEqual(expired.delivery_lease_owner, "stale-publisher")
        self.assertIsNotNone(reclaimed)
        self.assertTrue(reclaimed.acquired)
        self.assertEqual(retained.status, publications.PublicationStatus.POSTING)
        self.assertEqual(retained.delivery_lease_owner, "recovery-publisher")

    def test_publication_intent_and_review_job_handoff_are_atomic(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:publication-handoff"
        )
        with self.runtime.transaction() as connection:
            enqueued = jobs.enqueue_run(
                connection,
                review_run_id=run_id,
                priority=0,
                max_attempts=3,
                active_job_limit=10,
            )
        with self.runtime.transaction() as connection:
            claimed = jobs.claim_next_job(
                connection,
                lease_owner="review-worker",
                lease_duration=timedelta(seconds=30),
                priority_aging_interval=timedelta(minutes=15),
            )
        assert claimed is not None
        self.assertEqual(claimed.id, enqueued.job.id)

        with self.assertRaises(jobs.ReviewJobLeaseLost):
            with self.runtime.transaction() as connection:
                publications.prepare_publication(
                    connection,
                    run_id=run_id,
                    plan=self.plan(batch),
                    review_job_id=claimed.id,
                    review_lease_generation=claimed.lease_generation + 1,
                )
        with self.runtime.transaction() as connection:
            publication_count = connection.execute(
                "SELECT count(*) FROM review_agent.publications WHERE review_run_id = %s",
                (run_id,),
            ).fetchone()
        self.assertEqual(publication_count, (0,))

        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection,
                run_id=run_id,
                plan=self.plan(batch),
                review_job_id=claimed.id,
                review_lease_generation=claimed.lease_generation,
            )
            handed_off = jobs.get_job(connection, claimed.id)
        self.assertEqual(prepared.status, publications.PublicationStatus.GENERATED)
        self.assertEqual(
            handed_off.status, jobs.ReviewJobStatus.AWAITING_PUBLICATION
        )
        with self.runtime.transaction() as connection:
            stale_at = datetime(2026, 8, 20, tzinfo=timezone.utc)
            connection.execute(
                "UPDATE review_agent.review_runs "
                "SET started_at = %s, last_heartbeat_at = %s WHERE id = %s",
                (stale_at, stale_at, run_id),
            )
            generated_sweep = (
                review_runs.mark_stale_runs_failed_in_transaction(
                    connection,
                    cutoff=datetime(2026, 8, 24, tzinfo=timezone.utc),
                    repository=None,
                    pr_number=None,
                )
            )
            posting = publications.claim_publication(connection, prepared.id)
            assert posting.publication.posting_started_at is not None
            retry = publications.fail_publication(
                connection,
                publication_id=prepared.id,
                posting_started_at=posting.publication.posting_started_at,
                failure_code="retryable_provider_error",
            )
            retry_sweep = (
                review_runs.mark_stale_runs_failed_in_transaction(
                    connection,
                    cutoff=datetime(2026, 8, 24, tzinfo=timezone.utc),
                    repository=None,
                    pr_number=None,
                )
            )
            retained_job = jobs.get_job(connection, claimed.id)

        self.assertEqual(generated_sweep, ())
        self.assertEqual(retry.status, publications.PublicationStatus.PUBLISH_FAILED)
        self.assertEqual(retry_sweep, ())
        self.assertEqual(
            retained_job.status, jobs.ReviewJobStatus.AWAITING_PUBLICATION
        )

    def test_final_attempt_recovers_comment_created_before_http_500(self) -> None:
        run_id, batch = self.start_recorded_run()
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch), delivery_max_attempts=1
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        create = github.create_issue_comment

        def create_then_fail(repository: str, number: int, body: str) -> IssueComment:
            created = create(repository, number, body)
            if github.create_calls == 1:
                raise GitHubPublicationError(
                    "github_http_500_create_issue_comment", status=500,
                    operation="create_issue_comment", retryable=True,
                )
            return created

        with (
            patch.object(github, "create_issue_comment", side_effect=create_then_fail),
            patch.object(github, "verify_issue_comment", wraps=github.verify_issue_comment) as verify,
        ):
            result = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id), github=github,
                max_comment_bytes=60_000,
            )
        verify.assert_called_once_with("team/service", 41, github.comments[0].comment_id)
        self.assertEqual(result.status, "posted")
        self.assertEqual(result.recovered_parts, 1)
        self.assertEqual(github.create_calls, 2)
        self.assertEqual(len(github.comments), 2)
        with self.runtime.transaction() as connection:
            self.assertEqual(connection.execute(
                "SELECT status FROM review_agent.review_runs WHERE id = %s", (run_id,)
            ).fetchone(), ("completed",))
            self.assertIsNone(postgres_review_runs.claim_next_failure_status(
                connection, lease_owner="test-publisher", lease_duration=timedelta(seconds=30)
            ))

    def test_deleted_exact_marker_is_neither_acknowledged_nor_reposted_in_the_same_attempt(self) -> None:
        run_id, batch = self.start_recorded_run()
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(connection, run_id=run_id, plan=self.plan(batch))
        github = FakePostgresPublicationGitHub(self.runtime)
        deleted = IssueComment(127, prepared.parts[0].delivery.body, github.current_user_login())
        with patch.object(github, "list_issue_comments", return_value=[deleted]):
            result = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id), github=github, max_comment_bytes=60_000,
                retry_delay=timedelta(0),
            )
        self.assertEqual(result.status, "publish_failed")
        self.assertEqual(result.recovered_parts, 0)
        self.assertEqual(github.create_calls, 0)
        with self.runtime.transaction() as connection:
            stored = publications.get_publication(connection, prepared.id)
            self.assertIsNone(stored.parts[0].external_id)

        # A match can also disappear during the gateway's pre-write scan.
        # No POST occurred, so the publisher must not start lost-POST recovery.
        github.create_error = GitHubPublicationError("github_comment_recovery_unconfirmed", retryable=True)
        retried = publication_publish.publish_publication(
            self.runtime, publication_id=int(prepared.id), github=github, max_comment_bytes=60_000
        )
        self.assertEqual(retried.status, "publish_failed")
        self.assertEqual(retried.published_parts, ())
        self.assertEqual(github.list_issue_comments_calls, 1)

    def test_ambiguous_create_does_not_adopt_another_authors_comment(self) -> None:
        run_id, batch = self.start_recorded_run()
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch), delivery_max_attempts=1
            )
        github = FakePostgresPublicationGitHub(self.runtime)

        def fail_with_spoof(repository: str, number: int, body: str) -> IssueComment:
            github.comments.append(IssueComment(comment_id=700, body=body, author_login="another-user"))
            raise GitHubPublicationError("github_http_500_create_issue_comment", status=500, retryable=True)

        with patch.object(github, "create_issue_comment", side_effect=fail_with_spoof):
            result = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id), github=github,
                max_comment_bytes=60_000,
            )
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.recovered_parts, 0)

    def test_confirmed_last_comment_is_acknowledged_if_head_moves_after_write(self) -> None:
        run_id, batch = self.start_recorded_run()
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch), delivery_max_attempts=1
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        create = github.create_issue_comment

        def create_then_move_head(repository: str, number: int, body: str) -> IssueComment:
            created = create(repository, number, body)
            if github.create_calls == 2:
                github.head_sha = "f" * 40
                raise GitHubPublicationError("github_http_500_create_issue_comment", status=500, retryable=True)
            return created

        with patch.object(github, "create_issue_comment", side_effect=create_then_move_head):
            result = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id), github=github,
                max_comment_bytes=60_000,
            )
        self.assertEqual(result.status, "posted")
        self.assertEqual(result.recovered_parts, 1)
        self.assertEqual(github.create_calls, 2)
        with self.runtime.transaction() as connection:
            retained = publications.get_publication(connection, prepared.id)
            self.assertTrue(all(part.external_id is not None for part in retained.parts))

    def test_process_death_after_github_success_recovers_marker_without_duplicate(
        self,
    ) -> None:
        run_id, batch = self.start_recorded_run()
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.kill_after_create = True

        with self.assertRaises(ProcessDeath):
            publication_publish.publish_publication(
                self.runtime,
                publication_id=int(prepared.id),
                github=github,
                max_comment_bytes=60_000,
            )
        self.assertEqual(len(github.comments), 1)
        exact_body = prepared.parts[0].delivery.body
        marker = exact_body[exact_body.index("<!--") :]
        github.comments[0] = replace(
            github.comments[0],
            body=f"outdated body part=99/99\n\n{marker}",
        )

        with self.runtime.transaction() as connection:
            connection.execute(
                """
                UPDATE review_agent.publications
                SET delivery_lease_expires_at = statement_timestamp()
                    - INTERVAL '1 second'
                WHERE id = %s
                """,
                (prepared.id,),
            )

        recovered = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            recover_posting=True,
            max_comment_bytes=60_000,
        )

        self.assertEqual(recovered.status, "posted")
        self.assertEqual(recovered.recovered_parts, 1)
        self.assertEqual(len(github.comments), 2)
        self.assertEqual(
            tuple(part.external_id for part in recovered.published_parts),
            (700, 701),
        )
        self.assertTrue(github.issue_comments_newest_first)
        self.assertEqual(github.comments[0].body, exact_body)

        github.fail_on_call = True
        direct = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )
        self.assertEqual(
            tuple(part.external_id for part in direct.published_parts),
            (700, 701),
        )

    def test_posting_reentry_requires_an_explicit_recovery_call(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:serialized-posting"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
            publications.claim_publication(connection, prepared.id)
        github = FakePostgresPublicationGitHub(self.runtime)
        github.fail_on_call = True

        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )

        self.assertEqual(result.status, "posting")
        self.assertEqual(github.comments, [])

    def test_publication_cooldown_blocks_queue_and_explicit_claims_until_ready(self) -> None:
        run_id, batch = self.start_recorded_run(request_key="provider-cooldown")
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch),
            )
        retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        github = FakePostgresPublicationGitHub(self.runtime)
        github.create_error = GitHubPublicationError(
            "github_http_429", retryable=True, retry_at=retry_at,
        )
        result = publication_publish.publish_publication(
            self.runtime, publication_id=int(prepared.id), github=github, max_comment_bytes=60_000,
        )
        self.assertEqual(result.status, "publish_failed")
        self.assertEqual(github.list_issue_comments_calls, 1)
        restarted_github = FakePostgresPublicationGitHub(self.runtime)
        parked = publication_publish.publish_publication(
            self.runtime, publication_id=int(prepared.id), github=restarted_github,
            max_comment_bytes=60_000,
        )
        self.assertEqual(parked.status, "publish_failed")
        self.assertEqual(restarted_github.create_calls, 0)
        with self.runtime.transaction() as connection:
            stored = publications.get_publication(connection, prepared.id)
            self.assertEqual(stored.delivery_attempt_count, 1)
            timing = connection.execute(
                "SELECT delivery_available_at FROM review_agent.publications WHERE id = %s",
                (prepared.id,),
            ).fetchone()
            self.assertEqual(timing, (retry_at,))
            self.assertIsNone(publications.claim_next_publication(
                connection, lease_owner="restarted", lease_duration=timedelta(minutes=1),
            ))
            connection.execute(
                "UPDATE review_agent.publications SET delivery_available_at = statement_timestamp() "
                "WHERE id = %s", (prepared.id,),
            )
        recovered = publication_publish.publish_publication(
            self.runtime, publication_id=int(prepared.id), github=restarted_github,
            max_comment_bytes=60_000,
        )
        self.assertEqual(recovered.status, "posted")

    def test_failure_status_cooldown_preserves_the_provider_deadline(self) -> None:
        run_id, _ = self.start_recorded_run(request_key="failure-status-cooldown")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(connection, run_id, failure_code="review_deliver_error")
        retry_at = datetime.now(timezone.utc) + timedelta(minutes=5)
        github = FakePostgresPublicationGitHub(self.runtime)
        github.create_error = GitHubPublicationError(
            "github_http_429", retryable=True, retry_at=retry_at,
        )
        worker = PublicationWorker(
            self.runtime, github,
            PublisherPolicy(
                lease_duration=timedelta(seconds=30), heartbeat_interval=timedelta(seconds=5),
                retry_delay=timedelta(seconds=30), poll_interval=timedelta(milliseconds=10),
                max_comment_bytes=60_000,
            ), lease_owner="publisher", stop_event=threading.Event(),
        )
        with self.assertLogs("review_agent.cli.publisher", level="WARNING") as logs:
            worker.run(once=True)
        self.assertIn("github_http_429", logs.output[0])
        with self.runtime.transaction() as connection:
            timing = connection.execute(
                "SELECT failure_status_delivery_available_at FROM review_agent.review_runs WHERE id = %s",
                (run_id,),
            ).fetchone()
            self.assertEqual(timing, (retry_at,))
            self.assertIsNone(postgres_review_runs.claim_next_failure_status(
                connection, lease_owner="restarted", lease_duration=timedelta(minutes=1),
            ))
            target = postgres_review_runs.failure_status_target(connection, run_id)
            self.assertEqual(target.delivery_attempt_count, 1)
            self.assertEqual(target.delivery_status, "publish_failed")

    def test_partial_github_failure_reclaims_only_unfinished_parts(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:retry-failed-publication"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.fail_on_create_call = 2

        failed = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
            retry_delay=timedelta(0),
        )
        with self.runtime.transaction() as connection:
            failed_run = postgres_review_runs.get_run(connection, run_id)
        retried = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )
        with self.runtime.transaction() as connection:
            completed_run = postgres_review_runs.get_run(connection, run_id)

        self.assertEqual(failed.status, "publish_failed")
        self.assertEqual(failed_run.status, ReviewStatus.RUNNING)
        self.assertEqual(failed_run.phase, ReviewPhase.PUBLISHING)
        self.assertEqual(retried.status, "posted")
        self.assertEqual(completed_run.status, ReviewStatus.COMPLETED)
        self.assertEqual(completed_run.phase, ReviewPhase.POSTED)
        self.assertEqual(
            tuple(part.external_id for part in retried.published_parts),
            (700, 701),
        )
        self.assertEqual(len(github.comments), 2)

    def test_permanent_gateway_rejection_does_not_consume_retry_budget(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:permanent-rejection"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.create_error = GitHubPublicationError(
            "repository_not_authorized",
            operation="create_issue_comment",
            retryable=False,
        )

        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )

        with self.runtime.transaction() as connection:
            stored = connection.execute(
                """
                SELECT status, failure_code, delivery_attempt_count
                FROM review_agent.publications
                WHERE id = %s
                """,
                (prepared.id,),
            ).fetchone()
            run = postgres_review_runs.get_run(connection, run_id)
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(result.status, "failed")
        self.assertEqual(stored, ("failed", "repository_not_authorized", 1))
        self.assertEqual(run.failure_code, "repository_not_authorized")

    @staticmethod
    def documentation_plan(plan: PublicationPlan, *, overflow: bool = False) -> PublicationPlan:
        parts = [PublicationPartInput(part.part_type, part.part_number, 1, json.loads(part.payload.canonical_json)) for part in plan.parts] if overflow else []
        parts.append(PublicationPartInput(PublicationPartType.CHECK_RUN, 1, 1, {
            "name": "Documentation review", "head_sha": "a" * 40,
            "external_id": "review-agent:canonical publication=" + plan.publication_key,
            "status": "completed", "conclusion": "neutral", "title": "Docs result",
            "summary": plan.rendered_markdown,
            "report_part_numbers": [1, 2] if overflow else [],
        }))
        return resolve_publication_plan(publication_key=plan.publication_key,
            rendered_markdown=plan.rendered_markdown, rendered_blocks_schema_version=1,
            rendered_blocks=json.loads(plan.rendered_blocks_json), parts=parts,
            findings=tuple(PublicationFindingInput(f.finding_id, f.source_finding_occurrence_id,
                f.source_review_run_id, f.local_reference, f.outcome, f.outcome_evidence) for f in plan.findings))

    def test_documentation_rerun_preserves_unchecked_and_resolved_occurrences(self) -> None:
        from review_agent.domain.documentation_review import (
            DocumentationAssessment,
            DocumentationOutcome,
            PreviousDocumentationAssessment,
        )
        from review_agent.postgres import documentation_reviews
        from review_agent.publication.planner import (
            build_documentation_publication,
        )
        run_id, batch = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION)
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(connection, run_id=run_id, plan=self.documentation_plan(self.plan(batch)))
        github = FakePostgresPublicationGitHub(self.runtime)
        publication_publish.publish_publication(self.runtime, publication_id=int(prepared.id), github=github, max_comment_bytes=60_000)
        second, _ = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION, request_key="docs-followup", findings=())
        with self.runtime.transaction() as connection:
            previous = documentation_reviews.previous_findings(connection, run_id=second)
            self.assertEqual(len(previous), 1)
            self.assertEqual(previous[0].local_reference, self.plan(batch).findings[0].local_reference)
            from tests.test_postgres_documentation_reviews import scope
            documentation_reviews.freeze_scope(connection, run_id=second, scope=scope())
            result = documentation_reviews.finalize(connection, run_id=second, outcome=DocumentationOutcome.INCOMPLETE, semantic_inference_used=False, incomplete_reasons=("Document excluded from the current scope.",))
            context = publications.preparation_context(connection, run_id=second)
        unchecked = build_documentation_publication(context, result, max_comment_bytes=60_000)
        self.assertEqual(unchecked.plan.findings[0].outcome, PublicationFindingOutcome.NOT_CHECKED)
        self.assertEqual(unchecked.plan.findings[0].source_review_run_id, run_id)
        self.assertIn("Not checked", unchecked.plan.rendered_markdown)
        suppressed_context = replace(context, previous=tuple(replace(item, suppressed=True) for item in context.previous))
        suppressed = build_documentation_publication(suppressed_context, result, max_comment_bytes=60_000)
        self.assertEqual(suppressed.plan.findings[0].outcome, PublicationFindingOutcome.SUPPRESSED)
        prior = previous[0]
        rationale = "The corrected guide matches the implementation. " * 8 + "Final rationale sentence survives."
        receipt = DocumentationAssessment((), (), (PreviousDocumentationAssessment(prior.local_reference, prior.fingerprint, prior.occurrence_id, "resolved", rationale, ()),))
        resolved = build_documentation_publication(context, replace(result, assessment=receipt), max_comment_bytes=60_000)
        self.assertEqual(resolved.resolved_count, 1)
        self.assertEqual(resolved.plan.findings[0].outcome, PublicationFindingOutcome.RESOLVED)
        self.assertIn("Resolved", resolved.plan.rendered_markdown)
        with self.runtime.transaction() as connection:
            saved = publications.prepare_publication(connection, run_id=second, plan=resolved.plan)
        self.assertEqual(saved.plan.findings[0].source_finding_occurrence_id, prior.occurrence_id)
        publication_publish.publish_publication(self.runtime, publication_id=int(saved.id), github=github, max_comment_bytes=60_000)
        # The first round reached only the check, so its closure stays in the check too.
        self.assertEqual(github.comments, [])
        self.assertIn("Final rationale sentence survives.", resolved.plan.rendered_markdown)
        third, _ = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION, request_key="docs-after-resolution", findings=())
        with self.runtime.transaction() as connection:
            self.assertEqual(documentation_reviews.previous_findings(connection, run_id=third), ())

    def test_documentation_zero_model_result_prepares_without_code_diff_coverage(self) -> None:
        from review_agent.domain.documentation_review import DocumentationOutcome
        from review_agent.postgres import documentation_reviews
        from tests.test_postgres_documentation_reviews import scope
        run_id, _ = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION, findings=())
        with self.runtime.transaction() as connection:
            documentation_reviews.initialize(connection, run_id=run_id, comparison_sha="c" * 40)
            documentation_reviews.freeze_scope(connection, run_id=run_id, scope=scope())
            documentation_reviews.finalize(connection, run_id=run_id,
                outcome=DocumentationOutcome.INCOMPLETE, semantic_inference_used=False,
                incomplete_reasons=("Provider timeout prevented the remaining document reads.",))
        prepared = publication_publish.prepare_documentation_publication(
            self.runtime, run_id=int(run_id), max_comment_bytes=60_000)
        with self.runtime.transaction() as connection:
            stored = publications.get_publication(connection, prepared.publication_id)
        self.assertEqual([part.part_type for part in stored.parts], [PublicationPartType.CHECK_RUN])
        self.assertEqual(stored.parts[0].delivery.conclusion, "neutral")
        self.assertIn("Provider timeout", stored.parts[0].delivery.summary)
        self.assertIn("Semantic assessment: not used", stored.plan.rendered_markdown)
        github = FakePostgresPublicationGitHub(self.runtime)
        result = publication_publish.publish_publication(self.runtime,
            publication_id=prepared.publication_id, github=github, max_comment_bytes=60_000)
        self.assertEqual(result.status, "posted")
        self.assertEqual(github.comments, [])

    def documentation_findings_result(self, *, evidence: str = "Concrete evidence.",
                                      reasons: tuple[str, ...] = ("Documentation impact remains unresolved for src/new.py.",)):
        from review_agent.domain.documentation_scope import ChangedPath
        from review_agent.domain.documentation_review import DocumentationOutcome
        from review_agent.postgres import documentation_reviews
        from tests.test_postgres_documentation_reviews import scope
        run_id, _ = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION,
            findings=(self.finding(evidence=evidence, path="docs/api_v2.md"),))
        proposed = replace(scope(), proposal_status="valid",
            unmapped_paths=("src/new.py", ".review-agent/documentation.toml"),
            changed_files=(*scope().changed_files, ChangedPath("A", "src/new.py"),
                           ChangedPath("M", ".review-agent/documentation.toml")))
        with self.runtime.transaction() as connection:
            documentation_reviews.initialize(connection, run_id=run_id, comparison_sha="c" * 40)
            documentation_reviews.freeze_scope(connection, run_id=run_id, scope=proposed)
            result = documentation_reviews.finalize(connection, run_id=run_id,
                outcome=DocumentationOutcome.INCOMPLETE, semantic_inference_used=True,
                incomplete_reasons=reasons)
            context = publications.preparation_context(connection, run_id=run_id)
        return run_id, context, replace(result, outcome=DocumentationOutcome.FINDINGS)

    def test_documentation_findings_are_posted_in_conversation_and_check(self) -> None:
        from review_agent.publication.planner import (
            build_documentation_publication,
        )
        run_id, context, result = self.documentation_findings_result(
            evidence="Ping @example-org/security ![pixel](https://tracker.example/p.png)")
        planned = build_documentation_publication(context, result, max_comment_bytes=60_000)

        comment, check = planned.plan.parts
        self.assertEqual(comment.part_type, PublicationPartType.SUMMARY)
        assert isinstance(comment.delivery, IssueCommentDelivery)
        body = comment.delivery.body
        self.assertTrue(body.startswith("## Documentation review\n\n**Documentation changes recommended**"))
        self.assertIn(context.current[0].local_reference, body)
        self.assertIn("`docs/api_v2.md:7`", body)
        # Model-written text cannot mention teams or embed remote images.
        self.assertNotIn("@example-org", body)
        self.assertNotIn("![pixel](https://", body)
        self.assertIn("This review used the accepted rules from the target branch. "
            "The proposed rules apply to reviews after this pull request merges.", body)
        self.assertIn("map unmapped paths to their documents", body)
        assert isinstance(check.delivery, CheckRunDelivery)
        self.assertEqual(check.delivery.report_part_numbers, (1,))
        self.assertNotIn("## Documentation review", check.delivery.summary)
        self.assertIn(context.current[0].local_reference, check.delivery.summary)
        self.assertTrue(check.delivery.summary.rstrip().endswith(
            "This report is also posted in the pull request conversation:"))

        with self.runtime.transaction() as connection:
            stored = publications.prepare_publication(connection, run_id=run_id, plan=planned.plan)
        github = FakePostgresPublicationGitHub(self.runtime)
        posted = publication_publish.publish_publication(
            self.runtime, publication_id=int(stored.id), github=github, max_comment_bytes=60_000)
        self.assertEqual(posted.status, "posted")
        self.assertEqual(len(github.comments), 1)

    def documentation_round(self, github: FakePostgresPublicationGitHub, request_key: str, *,
                            findings: tuple[FindingInput, ...], resolve: bool = False,
                            rationale: str = "The guide now matches the implementation.",
                            max_comment_bytes: int = 60_000) -> list[PublicationPartType]:
        from review_agent.domain.documentation_review import (
            DocumentationAssessment, DocumentationOutcome, PreviousDocumentationAssessment)
        from review_agent.postgres import documentation_reviews
        from review_agent.publication.planner import (
            build_documentation_publication,
        )
        from tests.test_postgres_documentation_reviews import scope
        run_id, _ = self.start_recorded_run(
            purpose=ReviewPurpose.DOCUMENTATION, request_key=request_key, findings=findings)
        with self.runtime.transaction() as connection:
            previous = documentation_reviews.previous_findings(connection, run_id=run_id)
            documentation_reviews.initialize(connection, run_id=run_id, comparison_sha="c" * 40)
            documentation_reviews.freeze_scope(connection, run_id=run_id, scope=scope())
            result = documentation_reviews.finalize(connection, run_id=run_id,
                outcome=DocumentationOutcome.INCOMPLETE, semantic_inference_used=True,
                incomplete_reasons=("Evidence is summarized by the test.",))
            context = publications.preparation_context(connection, run_id=run_id)
        outcome = DocumentationOutcome.FINDINGS if findings else DocumentationOutcome.NO_MISMATCH_FOUND
        assessment = DocumentationAssessment((), (), tuple(
            PreviousDocumentationAssessment(item.local_reference, item.fingerprint, item.occurrence_id,
                "resolved", rationale, ())
            for item in previous)) if resolve else None
        planned = build_documentation_publication(
            context, replace(result, outcome=outcome, assessment=assessment),
            max_comment_bytes=max_comment_bytes)
        with self.runtime.transaction() as connection:
            stored = publications.prepare_publication(connection, run_id=run_id, plan=planned.plan)
        posted = publication_publish.publish_publication(
            self.runtime, publication_id=int(stored.id), github=github, max_comment_bytes=max_comment_bytes)
        self.assertEqual(posted.status, "posted")
        return [part.part_type for part in planned.plan.parts]

    def test_documentation_conversation_posts_only_when_open_findings_change(self) -> None:
        github = FakePostgresPublicationGitHub(self.runtime)
        finding = (self.finding(),)
        self.assertIn(PublicationPartType.SUMMARY, self.documentation_round(github, "docs-1", findings=finding))
        self.assertEqual(len(github.comments), 1)
        # The same open finding on a later push updates only the check.
        self.assertEqual(self.documentation_round(github, "docs-2", findings=finding), [PublicationPartType.CHECK_RUN])
        self.assertEqual(len(github.comments), 1)
        # Resolving it changes the open findings, so the conversation hears once.
        self.assertIn(PublicationPartType.SUMMARY,
                      self.documentation_round(github, "docs-3", findings=(), resolve=True))
        self.assertEqual(len(github.comments), 2)
        self.assertIn("· Resolved ·", github.comments[-1].body)
        # A later clean review has nothing new to say.
        self.assertEqual(self.documentation_round(github, "docs-4", findings=()), [PublicationPartType.CHECK_RUN])
        self.assertEqual(len(github.comments), 2)

    def test_documentation_closure_delivered_only_in_a_check_reaches_the_conversation(self) -> None:
        github = FakePostgresPublicationGitHub(self.runtime)
        self.documentation_round(github, "docs-announce", findings=(self.finding(),))
        self.assertEqual(len(github.comments), 1)
        # One oversized closure block cannot fit a small comment, so that round is check-only.
        rationale = "The corrected guide now matches the loader. " * 18 + "Closure explained later."
        self.assertEqual(
            self.documentation_round(github, "docs-oversized-closure", findings=(), resolve=True,
                                     rationale=rationale, max_comment_bytes=1_000),
            [PublicationPartType.CHECK_RUN])
        self.assertEqual(len(github.comments), 1)
        # The next clean review carries that closure into the conversation once.
        self.assertIn(PublicationPartType.SUMMARY, self.documentation_round(github, "docs-clean", findings=()))
        self.assertEqual(len(github.comments), 2)
        self.assertIn("· Resolved ·", github.comments[-1].body)
        self.assertIn("Closure explained later.", github.comments[-1].body)
        self.assertEqual(self.documentation_round(github, "docs-quiet", findings=()), [PublicationPartType.CHECK_RUN])

    def test_documentation_baseline_follows_posting_order(self) -> None:
        github = FakePostgresPublicationGitHub(self.runtime)
        first = self.finding()
        second = self.finding(rule_id="documentation.accuracy", symbol="other", anchor="other anchor",
                              title="A second documented default is stale")
        self.documentation_round(github, "docs-first", findings=(first,))
        self.documentation_round(github, "docs-second", findings=(first, second))
        self.assertEqual(len(github.comments), 2)
        with self.runtime.transaction() as connection:
            # Record the lower-id publication as the one posted last.
            connection.execute(
                """
                UPDATE review_agent.publications
                SET posted_at = posted_at + interval '2 hours',
                    delivery_completed_at = delivery_completed_at + interval '2 hours',
                    superseded_at = superseded_at + interval '2 hours',
                    supersession_rendered_at = supersession_rendered_at + interval '2 hours'
                WHERE id = (SELECT min(id) FROM review_agent.publications WHERE purpose = 'documentation')
                """)
        run_id, _ = self.start_recorded_run(
            purpose=ReviewPurpose.DOCUMENTATION, request_key="docs-third", findings=(first,))
        with self.runtime.transaction() as connection:
            context = publications.preparation_context(connection, run_id=run_id)
        assert context.conversation_baseline is not None
        self.assertEqual({fingerprint for fingerprint, _, _ in context.conversation_baseline},
                         {context.current[0].fingerprint})

    def test_documentation_findings_comment_survives_long_limitations(self) -> None:
        from review_agent.publication.planner import (
            build_documentation_publication,
        )
        reasons = tuple(f"Limitation {index}: " + "unresolved evidence " * 24 for index in range(121))
        _, context, result = self.documentation_findings_result(reasons=reasons)
        planned = build_documentation_publication(context, result, max_comment_bytes=60_000)
        comments = [part for part in planned.plan.parts if isinstance(part.delivery, IssueCommentDelivery)]
        self.assertGreaterEqual(len(comments), 2)
        delivered = "\n".join(part.delivery.body for part in comments)
        self.assertIn(context.current[0].local_reference, delivered)
        self.assertIn("Limitation 120:", delivered)

    def test_documentation_policy_notes_follow_the_target_policy_state(self) -> None:
        from review_agent.publication.planner import (
            build_documentation_publication,
        )
        _, context, result = self.documentation_findings_result()
        assert result.scope is not None
        invalid_base = replace(result, scope=replace(result.scope, status="invalid_configuration",
            active_policy=False, unmapped_paths=(".review-agent/documentation.toml",)))
        markdown = build_documentation_publication(context, invalid_base, max_comment_bytes=60_000).plan.rendered_markdown
        self.assertIn("This review used no rules, because the target branch's file is invalid.", markdown)
        # The policy file cannot be mapped or excluded, so no mapping advice is given for it.
        self.assertNotIn("map unmapped paths", markdown)

    def test_documentation_report_partitions_without_dropping_blocks(self) -> None:
        from review_agent.domain.documentation_review import DocumentationOutcome
        from review_agent.postgres import documentation_reviews
        from review_agent.publication.planner import (
            build_documentation_publication,
        )
        from review_agent.publication.renderer import ReviewBlock
        from tests.test_postgres_documentation_reviews import scope
        run_id, _ = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION, findings=())
        with self.runtime.transaction() as connection:
            documentation_reviews.initialize(connection, run_id=run_id, comparison_sha="c" * 40)
            documentation_reviews.freeze_scope(connection, run_id=run_id, scope=scope())
            result = documentation_reviews.finalize(connection, run_id=run_id,
                outcome=DocumentationOutcome.INCOMPLETE, semantic_inference_used=False,
                incomplete_reasons=("One source read was unavailable.",))
            context = publications.preparation_context(connection, run_id=run_id)
        blocks = tuple(ReviewBlock("finding", f"Report section {i}\n\n" + "Detailed evidence. " * 900) for i in range(5))
        planned = build_documentation_publication(context, result, report_blocks=blocks, max_comment_bytes=30_000)
        check = next(part.delivery for part in planned.plan.parts if part.part_type is PublicationPartType.CHECK_RUN)
        self.assertEqual(len(check.report_part_numbers), 5)
        delivered = "\n".join(part.delivery.body for part in planned.plan.parts if isinstance(part.delivery, IssueCommentDelivery))
        for block in blocks:
            self.assertTrue(block.markdown.rstrip() in delivered, "overflow must preserve every rendered block")
        limited = build_documentation_publication(context, result,
            report_blocks=(ReviewBlock("finding", "Oversized evidence " * 5000),), max_comment_bytes=30_000)
        self.assertEqual(len(limited.plan.parts), 1)
        self.assertIn("Delivery limitation", limited.plan.parts[0].delivery.summary)
        self.assertIn("Oversized evidence", limited.plan.rendered_markdown)

    def test_documentation_check_recovers_create_and_preserves_overflow_acknowledgements(self) -> None:
        run_id, batch = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION)
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(connection, run_id=run_id,
                plan=self.documentation_plan(self.plan(batch), overflow=True))
        github = FakePostgresPublicationGitHub(self.runtime)
        github.kill_after_check_create = True
        with self.assertRaises(ProcessDeath):
            publication_publish.publish_publication(self.runtime,
                publication_id=int(prepared.id), github=github, max_comment_bytes=60_000)
        self.assertEqual(len(github.checks), 1)
        self.assertEqual(github.create_calls, 2)
        github.kill_after_check_create = False
        with self.runtime.transaction() as connection:
            connection.execute("UPDATE review_agent.publications SET delivery_lease_expires_at = statement_timestamp() - interval '1 second' WHERE id = %s", (prepared.id,))
        # The gateway detects a newer head just before the recovered check update.
        with patch.object(github, "update_check_run", side_effect=[
            GitHubPublicationError("head_sha_changed"),
            GitHubPublicationError("github_http_502_update_check_run", retryable=True),
        ]) as update:
            failed = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id), github=github,
                max_comment_bytes=60_000, recover_posting=True, retry_delay=timedelta(0),
            )
        self.assertEqual(failed.status, "publish_failed")
        update.assert_called_with("team/service", github.checks[0].check_run_id, cancelled=True)
        result = publication_publish.publish_publication(self.runtime,
            publication_id=int(prepared.id), github=github, max_comment_bytes=60_000)
        self.assertEqual(result.status, "posted")
        self.assertEqual(len(github.checks), 1)
        self.assertEqual(github.create_calls, 2)
        self.assertEqual(result.recovered_parts, 1)

    def test_documentation_incomplete_check_scan_prevents_create(self) -> None:
        run_id, batch = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION)
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(connection, run_id=run_id,
                plan=self.documentation_plan(self.plan(batch)))
        github = FakePostgresPublicationGitHub(self.runtime)
        github.incomplete_check_scan = True
        result = publication_publish.publish_publication(self.runtime,
            publication_id=int(prepared.id), github=github, max_comment_bytes=60_000)
        self.assertEqual(result.status, "publish_failed")
        self.assertFalse(getattr(github, "checks", []))
        self.assertEqual(github.create_calls, 0)

    def test_documentation_late_check_is_cancelled_on_its_original_head(self) -> None:
        run_id, batch = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION)
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(connection, run_id=run_id,
                plan=self.documentation_plan(self.plan(batch)))
        github = FakePostgresPublicationGitHub(self.runtime)
        github.move_head_after_check = True
        # If the head moves back before cancellation, the gateway refuses the write.
        with patch.object(github, "update_check_run", side_effect=GitHubPublicationError("publication_check_not_stale")):
            failed = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id), github=github,
                max_comment_bytes=60_000, retry_delay=timedelta(0),
            )
        self.assertEqual(failed.status, "publish_failed")
        result = publication_publish.publish_publication(self.runtime,
            publication_id=int(prepared.id), github=github, max_comment_bytes=60_000)
        self.assertEqual(result.status, "stale")
        self.assertEqual(github.checks[0].conclusion, "cancelled")
        self.assertEqual(github.checks[0].head_sha, "a" * 40)

    def test_base_change_during_notice_scan_keeps_prior_documentation_failure(self) -> None:
        github = FakePostgresPublicationGitHub(self.runtime)
        prior, _ = self.start_recorded_run(request_key="failed-docs", purpose=ReviewPurpose.DOCUMENTATION)
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(connection, prior, failure_code="review_deliver_error")
        receipt = publication_publish.publish_failure_status(self.runtime, run_id=int(prior), github=github)

        run_id, batch = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION)
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(connection, run_id=run_id,
                plan=self.documentation_plan(self.plan(batch)))

        def scan(*args: object, **kwargs: object) -> list[IssueComment]:
            github.base_sha = "c" * 40
            return list(github.comments)

        with patch.object(github, "list_issue_comments", side_effect=scan):
            result = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id), github=github, max_comment_bytes=60_000,
            )
        self.assertEqual(result.status, "stale")
        self.assertEqual(github.checks[0].conclusion, "cancelled")
        self.assertEqual([comment.comment_id for comment in github.comments], [receipt.comment_id])
        with self.runtime.transaction() as connection:
            self.assertEqual(postgres_review_runs.failure_status_target(connection, prior).comment_id, receipt.comment_id)

    def test_reopened_documentation_review_restores_check_after_lost_cancellation_response(self) -> None:
        class ReopenedPullRequest(FakePostgresPublicationGitHub):
            def create_check_run(self, repository: str) -> CheckRun:
                check = super().create_check_run(repository)
                self.pull_state = "closed"
                return check

            def update_check_run(self, repository: str, check_run_id: int, *, cancelled: bool = False) -> CheckRun:
                check = super().update_check_run(repository, check_run_id, cancelled=cancelled)
                if cancelled:
                    self.pull_state = "open"
                    raise GitHubPublicationError("github_http_502_update_check_run", retryable=True)
                self.checks = [replace(check, conclusion="neutral")]
                return self.checks[0]

        run_id, batch = self.start_recorded_run(purpose=ReviewPurpose.DOCUMENTATION)
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(connection, run_id=run_id,
                plan=self.documentation_plan(self.plan(batch)))
        github = ReopenedPullRequest(self.runtime)
        failed = publication_publish.publish_publication(
            self.runtime, publication_id=int(prepared.id), github=github,
            max_comment_bytes=60_000, retry_delay=timedelta(0),
        )
        self.assertEqual(failed.status, "publish_failed")
        cancelled, = github.checks
        self.assertEqual(cancelled.conclusion, "cancelled")
        result = publication_publish.publish_publication(
            self.runtime, publication_id=int(prepared.id), github=github, max_comment_bytes=60_000,
        )
        self.assertEqual(result.status, "posted")
        self.assertEqual(github.checks, [replace(cancelled, conclusion="neutral")])

    def test_publications_findings_and_feedback_are_isolated_by_purpose(self) -> None:
        github = FakePostgresPublicationGitHub(self.runtime)
        published = []
        for index, purpose in enumerate((ReviewPurpose.CODE, ReviewPurpose.DOCUMENTATION, ReviewPurpose.DOCUMENTATION)):
            run_id, batch = self.start_recorded_run(
                request_key=f"purpose:{index}", purpose=purpose,
            )
            plan = self.plan(batch, key_character="def"[index])
            if purpose is ReviewPurpose.DOCUMENTATION:
                plan = self.documentation_plan(plan)
            with self.runtime.transaction() as connection:
                prepared = publications.prepare_publication(connection, run_id=run_id, plan=plan)
            result = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id), github=github,
                max_comment_bytes=60_000,
            )
            self.assertEqual(result.status, "posted")
            published.append(prepared)
        with self.runtime.transaction() as connection:
            current = connection.execute(
                "SELECT id, purpose FROM review_agent.publications "
                "WHERE status = 'posted' AND superseded_by_publication_id IS NULL ORDER BY id"
            ).fetchall()
            identities = connection.execute(
                "SELECT purpose, fingerprint FROM review_agent.finding_identities ORDER BY id"
            ).fetchall()
            references = connection.execute(
                "SELECT local_reference FROM review_agent.pull_request_finding_references ORDER BY local_reference"
            ).fetchall()
            code = feedback.current_publication(connection, repository="team/service", pr_number=41)
            docs = feedback.current_publication(
                connection, repository="team/service", pr_number=41, purpose=ReviewPurpose.DOCUMENTATION,
            )
            code_findings = reporting.list_findings(
                connection, repository="team/service", limit=10, include_suppressed=True,
                now=datetime.now(timezone.utc),
            )
            docs_findings = reporting.list_findings(
                connection, repository="team/service", purpose=ReviewPurpose.DOCUMENTATION,
                limit=10, include_suppressed=True, now=datetime.now(timezone.utc),
            )
            now = datetime.now(timezone.utc)
            quality = quality_report.build_report(
                connection, repository="team/service", window_started_at=now-timedelta(days=1),
                window_ended_at=now, window_days=1,
            )
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                with connection.transaction():
                    connection.execute(
                        "UPDATE review_agent.finding_occurrences SET purpose = 'documentation' "
                        "WHERE review_run_id = %s", (published[0].review_run_id,),
                    )
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                with connection.transaction():
                    connection.execute(
                        "UPDATE review_agent.publication_findings SET purpose = 'documentation' "
                        "WHERE publication_id = %s", (published[0].id,),
                    )
        self.assertEqual(current, [(published[0].id, "code"), (published[2].id, "documentation")])
        self.assertEqual([item[0] for item in identities], ["code", "documentation"])
        self.assertEqual(identities[0][1], identities[1][1])
        self.assertEqual(references, [("F1",), ("F2",)])
        assert code is not None and docs is not None
        self.assertEqual(code.publication_id, published[0].id)
        self.assertEqual(docs.publication_id, published[2].id)
        self.assertEqual(len(code_findings), 1)
        self.assertEqual(len(docs_findings), 1)
        self.assertEqual(quality.completed_reviews, 1)
        self.assertEqual(quality.published_findings, 1)
        from review_agent.review.feedback import (
            record_feedback,
        )
        from review_agent.domain.feedback_commands import FindingFeedbackCommand
        from review_agent.domain.feedback import FeedbackStatus
        for reference, expected in (("F1", FeedbackStatus.NOT_CURRENT), ("F2", FeedbackStatus.RECORDED)):
            decision = record_feedback(
                self.runtime.transaction(), event_id=f"docs-feedback:{reference}", repository="team/service", pr_number=41,
                command=FindingFeedbackCommand(kind="finding", local_reference=reference, decision="false_positive", reason="The documented behavior remains correct."),
                actor_user_id=77, authorization_version="sha256:" + "a" * 64,
                source_comment_id=90 if reference == "F1" else 91, purpose=ReviewPurpose.DOCUMENTATION,
            )
            self.assertEqual(decision.status, expected)
        with self.runtime.transaction() as connection:
            decided = connection.execute(
                "SELECT identity.purpose FROM review_agent.finding_decisions AS decision "
                "JOIN review_agent.finding_identities AS identity ON identity.id = decision.finding_id"
            ).fetchall()
            self.assertEqual(decided, [("documentation",)])

    def test_second_posted_review_supersedes_the_first_in_one_transaction(self) -> None:
        first_run, first_batch = self.start_recorded_run(
            request_key="github:issue-comment:supersession-1"
        )
        with self.runtime.transaction() as connection:
            first = publications.prepare_publication(
                connection,
                run_id=first_run,
                plan=self.plan(first_batch, detailed_history=True),
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        first_result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(first.id),
            github=github,
            max_comment_bytes=1_200,
        )
        self.assertEqual(first_result.status, "posted")

        second_run, second_batch = self.start_recorded_run(
            request_key="github:issue-comment:supersession-2"
        )
        with self.runtime.transaction() as connection:
            second = publications.prepare_publication(
                connection,
                run_id=second_run,
                plan=self.plan(second_batch, key_character="e"),
            )
        second_result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(second.id),
            github=github,
            max_comment_bytes=1_200,
        )
        self.assertEqual(second_result.status, "posted")

        with self.runtime.transaction() as connection:
            recorded = connection.execute(
                """
                SELECT supersession_rendered_at, supersession_failure_code
                FROM review_agent.publications
                WHERE id = %s
                """,
                (first.id,),
            ).fetchone()
            supersession = connection.execute(
                """
                SELECT superseded_by_publication_id, superseded_at IS NOT NULL
                FROM review_agent.publications
                WHERE id = %s
                """,
                (first.id,),
            ).fetchone()
        self.assertEqual(supersession, (int(second.id), True))
        self.assertEqual(second_result.superseded_publication_id, int(first.id))
        self.assertTrue(second_result.supersession_rendered)
        self.assertIsNone(second_result.supersession_failure_code)
        self.assertIsNotNone(recorded)
        assert recorded is not None
        self.assertIsNotNone(recorded[0])
        self.assertIsNone(recorded[1])
        self.assertIn("Superseded by [Review 2]", github.comments[0].body)
        self.assertIn("Superseded by [Review 2]", github.comments[1].body)
        self.assertIn("First historical evidence", github.comments[0].body)
        self.assertIn("Second historical evidence", github.comments[1].body)
        self.assertNotIn("Stale feedback instructions", github.comments[0].body)
        self.assertNotIn("stale metadata", github.comments[0].body)
        self.assertNotIn("[truncated]", github.comments[0].body)

    def test_missing_historical_comment_records_supersession_failure(self) -> None:
        first_run, first_batch = self.start_recorded_run(
            request_key="github:issue-comment:supersession-failure-1"
        )
        with self.runtime.transaction() as connection:
            first = publications.prepare_publication(
                connection, run_id=first_run, plan=self.plan(first_batch)
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        publication_publish.publish_publication(
            self.runtime,
            publication_id=int(first.id),
            github=github,
            max_comment_bytes=60_000,
        )
        missing = github.comments.pop(0)
        second_run, second_batch = self.start_recorded_run(
            request_key="github:issue-comment:supersession-failure-2"
        )
        with self.runtime.transaction() as connection:
            second = publications.prepare_publication(
                connection,
                run_id=second_run,
                plan=self.plan(second_batch, key_character="f"),
            )
        publication_publish.publish_publication(
            self.runtime,
            publication_id=int(second.id),
            github=github,
            max_comment_bytes=60_000,
        )

        with self.runtime.transaction() as connection:
            result = connection.execute(
                """
                SELECT supersession_rendered_at, supersession_failure_code
                FROM review_agent.publications
                WHERE id = %s
                """,
                (first.id,),
            ).fetchone()

        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsNotNone(result[0])
        self.assertEqual(result[1], "superseded_comment_missing")

        github.comments.append(missing)
        third_run, third_batch = self.start_recorded_run(
            request_key="github:issue-comment:supersession-failure-3"
        )
        with self.runtime.transaction() as connection:
            third = publications.prepare_publication(
                connection,
                run_id=third_run,
                plan=self.plan(third_batch, key_character="7"),
            )
        third_result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(third.id),
            github=github,
            max_comment_bytes=60_000,
        )
        self.assertTrue(third_result.supersession_rendered)
        self.assertEqual(third_result.superseded_publication_id, int(second.id))
        drained = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(third.id),
            github=github,
            max_comment_bytes=60_000,
        )
        self.assertTrue(drained.supersession_rendered)
        self.assertEqual(drained.superseded_publication_id, int(first.id))
        with self.runtime.transaction() as connection:
            retried = connection.execute(
                """
                SELECT supersession_rendered_at, supersession_failure_code
                FROM review_agent.publications
                WHERE id = %s
                """,
                (first.id,),
            ).fetchone()
        self.assertIsNotNone(retried)
        assert retried is not None
        self.assertIsNotNone(retried[0])
        self.assertIsNone(retried[1])

    def test_supersession_list_failure_is_recorded_after_posting(self) -> None:
        first_run, first_batch = self.start_recorded_run(
            request_key="github:issue-comment:supersession-list-1"
        )
        with self.runtime.transaction() as connection:
            first = publications.prepare_publication(
                connection, run_id=first_run, plan=self.plan(first_batch)
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        publication_publish.publish_publication(
            self.runtime,
            publication_id=int(first.id),
            github=github,
            max_comment_bytes=60_000,
        )
        second_run, second_batch = self.start_recorded_run(
            request_key="github:issue-comment:supersession-list-2"
        )
        with self.runtime.transaction() as connection:
            second = publications.prepare_publication(
                connection,
                run_id=second_run,
                plan=self.plan(second_batch, key_character="6"),
            )
        supersession_github = FakePostgresPublicationGitHub(self.runtime)
        supersession_github.fail_on_list_call = 1

        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(second.id),
            github=github,
            max_comment_bytes=60_000,
            posted_github=supersession_github,
        )

        self.assertEqual(result.status, "posted")
        self.assertFalse(result.supersession_rendered)
        self.assertEqual(result.supersession_failure_code, "github_unreachable")

    def test_stale_head_is_checked_immediately_before_first_external_write(self) -> None:
        run_id, batch = self.start_recorded_run()
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=self.plan(batch)
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.head_sha = "e" * 40

        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )

        self.assertEqual(result.status, "stale")
        self.assertEqual(github.comments, [])

    def test_failure_status_is_idempotent_and_cleared_by_a_posted_review(self) -> None:
        failed_run, _ = self.start_recorded_run(
            request_key="github:issue-comment:failed-status"
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection,
                failed_run,
                failure_code="review_deliver_error",
            )
        github = FakePostgresPublicationGitHub(self.runtime)

        first = publication_publish.publish_failure_status(
            self.runtime,
            run_id=int(failed_run),
            github=github,
        )
        repeated = publication_publish.publish_failure_status(
            self.runtime,
            run_id=int(failed_run),
            github=github,
        )

        self.assertEqual(repeated.comment_id, first.comment_id)
        self.assertEqual(len(github.comments), 1)
        self.assertIn(
            "**Requested commit:** `" + github.head_sha + "`",
            github.comments[0].body.split("<!--", 1)[0],
        )
        with self.runtime.transaction() as connection:
            stored = postgres_review_runs.failure_status_target(connection, failed_run)
        self.assertEqual(stored.comment_id, first.comment_id)

        posted_run, posted_batch = self.start_recorded_run(
            request_key="github:issue-comment:posted-after-failure"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection,
                run_id=posted_run,
                plan=self.plan(posted_batch, key_character="9"),
            )
        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )

        self.assertEqual(result.status, "posted")
        self.assertNotIn(first.comment_id, [item.comment_id for item in github.comments])
        with self.runtime.transaction() as connection:
            cleared = postgres_review_runs.failure_status_target(connection, failed_run)
        self.assertIsNone(cleared.comment_id)
        self.assertEqual(cleared.delivery_status, "suppressed")

        retry_run, _ = self.start_recorded_run(
            request_key="github:issue-comment:failed-status-retry"
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection,
                retry_run,
                failure_code="review_deliver_error",
            )
        retry_status = publication_publish.publish_failure_status(
            self.runtime,
            run_id=int(retry_run),
            github=github,
        )
        direct = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )

        self.assertEqual(direct.status, "posted")
        self.assertNotIn(
            retry_status.comment_id,
            [item.comment_id for item in github.comments],
        )
        with self.runtime.transaction() as connection:
            retried_cleanup = postgres_review_runs.failure_status_target(connection, retry_run)
        self.assertIsNone(retried_cleanup.comment_id)

    def test_failure_status_is_not_posted_on_a_closed_pull_request(self) -> None:
        github = FakePostgresPublicationGitHub(self.runtime)
        github.pull_state = "closed"
        run_id, _ = self.start_recorded_run(request_key="failure-status-closed")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(connection, run_id, failure_code="job_retry_exhausted")

        result = publication_publish.publish_failure_status(
            self.runtime, run_id=int(run_id), github=github,
        )

        self.assertEqual(
            (result.delivery_status, result.comment_id, result.posted_at),
            ("suppressed", None, None),
        )
        self.assertEqual(github.comments, [])
        with self.runtime.transaction() as connection:
            stored = postgres_review_runs.failure_status_target(connection, run_id)
        self.assertEqual((stored.delivery_status, stored.comment_id), ("suppressed", None))

    def test_failure_status_created_before_a_close_is_recorded_unchanged(self) -> None:
        github = FakePostgresPublicationGitHub(self.runtime)
        run_id, _ = self.start_recorded_run(request_key="failure-status-close-after-create")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(connection, run_id, failure_code="review_deliver_error")
            claim = postgres_review_runs.claim_failure_status(
                connection, run_id=run_id, lease_owner="dead-worker",
                lease_duration=timedelta(seconds=30),
            )
        github.kill_after_create = True
        with self.assertRaises(ProcessDeath):
            publication_publish.publish_failure_status(
                self.runtime, run_id=int(run_id), github=github,
                lease_owner="dead-worker",
                lease_generation=claim.target.delivery_lease_generation,
            )
        created = github.comments[-1]
        github.pull_state = "closed"
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_runs SET "
                "failure_status_delivery_lease_expires_at = statement_timestamp() "
                "WHERE id = %s", (run_id,),
            )

        worker = PublicationWorker(
            self.runtime, github,
            PublisherPolicy(
                lease_duration=timedelta(seconds=30), heartbeat_interval=timedelta(seconds=5),
                retry_delay=timedelta(seconds=1), poll_interval=timedelta(milliseconds=10),
                max_comment_bytes=60_000,
            ), lease_owner="recovery-worker", stop_event=threading.Event(),
        )

        worker.run(once=True)

        with self.runtime.transaction() as connection:
            stored = postgres_review_runs.failure_status_target(connection, run_id)
        self.assertEqual((stored.delivery_status, stored.comment_id), ("posted", created.comment_id))
        self.assertEqual(github.comments, [created])

    def test_failure_status_reclaims_after_create_without_duplicate(self) -> None:
        github = FakePostgresPublicationGitHub(self.runtime)
        for expected_count, purpose in enumerate((ReviewPurpose.CODE, ReviewPurpose.DOCUMENTATION), start=1):
            run_id, _ = self.start_recorded_run(
                request_key=f"failure-status-reclaim:{purpose.value}", purpose=purpose,
            )
            with self.runtime.transaction() as connection:
                postgres_review_runs.fail_run(connection, run_id, failure_code="review_deliver_error")
                claim = postgres_review_runs.claim_failure_status(
                    connection, run_id=run_id, lease_owner="dead-worker",
                    lease_duration=timedelta(seconds=30),
                )
            github.kill_after_create = True
            with self.assertRaises(ProcessDeath):
                publication_publish.publish_failure_status(
                    self.runtime, run_id=int(run_id), github=github,
                    lease_owner="dead-worker",
                    lease_generation=claim.target.delivery_lease_generation,
                )
            original_id = github.comments[-1].comment_id
            with self.runtime.transaction() as connection:
                connection.execute(
                    "UPDATE review_agent.review_runs SET "
                    "failure_status_delivery_lease_expires_at = statement_timestamp() "
                    "WHERE id = %s", (run_id,),
                )
            worker = PublicationWorker(
                self.runtime, github,
                PublisherPolicy(
                    lease_duration=timedelta(seconds=30), heartbeat_interval=timedelta(seconds=5),
                    retry_delay=timedelta(seconds=1), poll_interval=timedelta(milliseconds=10),
                    max_comment_bytes=60_000,
                ), lease_owner="recovery-worker", stop_event=threading.Event(),
            )

            worker.run(once=True)

            self.assertEqual(len(github.comments), expected_count)
            self.assertEqual(github.comments[-1].comment_id, original_id)
            with self.runtime.transaction() as connection:
                stored = postgres_review_runs.failure_status_target(connection, run_id)
            self.assertEqual(stored.delivery_status, "posted")

        docs_comment_id = github.comments[-1].comment_id
        code_run, code_batch = self.start_recorded_run(request_key="code-after-docs-failure")
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=code_run, plan=self.plan(code_batch, key_character="8"),
            )
        result = publication_publish.publish_publication(
            self.runtime, publication_id=int(prepared.id), github=github, max_comment_bytes=60_000,
        )
        self.assertEqual(result.status, "posted")
        self.assertIn(docs_comment_id, [item.comment_id for item in github.comments])

    def test_recent_failure_status_marker_is_recovered_without_duplicate(self) -> None:
        run_id, _ = self.start_recorded_run(
            request_key="failure-status-recent-marker"
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, run_id, failure_code="review_deliver_error"
            )
            claim = postgres_review_runs.claim_failure_status(
                connection,
                run_id=run_id,
                lease_owner="interrupted-publisher",
                lease_duration=timedelta(seconds=30),
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.issue_comment_page_size = 1
        github.comments = [
            IssueComment(
                comment_id=comment_id,
                body="Older unrelated pull-request comment.",
                author_login="developer",
            )
            for comment_id in range(
                100,
                101 + PUBLICATION_REQUEST_MAX_PAGES,
            )
        ]
        github.kill_after_create = True

        with self.assertRaises(ProcessDeath):
            publication_publish.publish_failure_status(
                self.runtime,
                run_id=int(run_id),
                github=github,
                lease_owner="interrupted-publisher",
                lease_generation=claim.target.delivery_lease_generation,
            )
        original_marker_id = github.comments[-1].comment_id
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_runs SET "
                "failure_status_delivery_lease_expires_at = statement_timestamp() "
                "WHERE id = %s",
                (run_id,),
            )
        worker = PublicationWorker(
            self.runtime,
            github,
            PublisherPolicy(
                lease_duration=timedelta(seconds=30),
                heartbeat_interval=timedelta(seconds=5),
                retry_delay=timedelta(seconds=1),
                poll_interval=timedelta(milliseconds=10),
                max_comment_bytes=60_000,
            ),
            lease_owner="recovery-worker",
            stop_event=threading.Event(),
        )

        worker.run(once=True)

        markers = [
            comment
            for comment in github.comments
            if "review-agent:failure-status" in comment.body
        ]
        self.assertEqual(
            [comment.comment_id for comment in markers],
            [original_marker_id],
        )
        self.assertEqual(github.create_calls, 1)

    def test_failure_status_recovery_retries_when_marker_listing_fails(self) -> None:
        run_id, _ = self.start_recorded_run(
            request_key="failure-status-list-retry"
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, run_id, failure_code="review_deliver_error"
            )
            claim = postgres_review_runs.claim_failure_status(
                connection,
                run_id=run_id,
                lease_owner="interrupted-publisher",
                lease_duration=timedelta(minutes=5),
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.kill_after_create = True
        with self.assertRaises(ProcessDeath):
            publication_publish.publish_failure_status(
                self.runtime,
                run_id=int(run_id),
                github=github,
                lease_owner="interrupted-publisher",
                lease_generation=claim.target.delivery_lease_generation,
            )
        with self.runtime.transaction() as connection:
            connection.execute(
                "UPDATE review_agent.review_runs SET "
                "failure_status_delivery_lease_expires_at = statement_timestamp() "
                "WHERE id = %s",
                (run_id,),
            )
            recovered = postgres_review_runs.claim_next_failure_status(
                connection,
                lease_owner="recovery-publisher",
                lease_duration=timedelta(minutes=5),
            )
        assert recovered is not None
        github.fail_on_list_call = github.list_issue_comments_calls + 1

        with self.assertRaises(GitHubPublicationError):
            publication_publish.publish_failure_status(
                self.runtime,
                run_id=int(run_id),
                github=github,
                lease_owner="recovery-publisher",
                lease_generation=recovered.target.delivery_lease_generation,
            )

        self.assertEqual(len(github.comments), 1)
        with self.runtime.transaction() as connection:
            stored = postgres_review_runs.failure_status_target(connection, run_id)
        self.assertEqual(stored.delivery_status, "publish_failed")

    def test_exhausted_failure_status_recovery_skips_a_locked_run(self) -> None:
        run_ids: list[postgres_review_runs.ReviewRunId] = []
        for pr_number in (51, 52):
            run_id, _ = self.start_recorded_run(
                request_key=f"failure-status-exhausted-{pr_number}",
                pr_number=pr_number,
            )
            with self.runtime.transaction() as connection:
                postgres_review_runs.fail_run(
                    connection, run_id, failure_code="review_deliver_error"
                )
                postgres_review_runs.claim_failure_status(
                    connection,
                    run_id=run_id,
                    lease_owner="dead-publisher",
                    lease_duration=timedelta(minutes=5),
                )
                connection.execute(
                    "UPDATE review_agent.review_runs SET "
                    "failure_status_delivery_lease_expires_at = statement_timestamp(), "
                    "failure_status_delivery_attempt_count = "
                    "failure_status_delivery_max_attempts WHERE id = %s",
                    (run_id,),
                )
            run_ids.append(run_id)
        held, free = run_ids

        with psycopg.connect(DSN) as holder:
            holder.execute(
                "SELECT id FROM review_agent.review_runs WHERE id = %s FOR UPDATE",
                (held,),
            )
            with self.runtime.transaction() as connection:
                claim = postgres_review_runs.claim_next_failure_status(
                    connection,
                    lease_owner="recovery-publisher",
                    lease_duration=timedelta(minutes=5),
                )
            holder.rollback()

        self.assertIsNone(claim)
        with self.runtime.transaction() as connection:
            statuses = {
                run_id: postgres_review_runs.failure_status_target(
                    connection, run_id
                ).delivery_status
                for run_id in run_ids
            }
        self.assertEqual(statuses, {held: "posting", free: "failed"})

    def test_newer_review_removes_an_unacknowledged_failure_status(self) -> None:
        failed_run, _ = self.start_recorded_run(
            request_key="failure-status-superseded-after-create"
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, failed_run, failure_code="review_deliver_error"
            )
            claim = postgres_review_runs.claim_failure_status(
                connection,
                run_id=failed_run,
                lease_owner="interrupted-publisher",
                lease_duration=timedelta(minutes=5),
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.kill_after_create = True
        with self.assertRaises(ProcessDeath):
            publication_publish.publish_failure_status(
                self.runtime,
                run_id=int(failed_run),
                github=github,
                lease_owner="interrupted-publisher",
                lease_generation=claim.target.delivery_lease_generation,
            )
        orphan_id = github.comments[0].comment_id

        newer_run, batch = self.start_recorded_run(
            request_key="review-after-unacknowledged-failure"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=newer_run, plan=self.plan(batch)
            )
        github.kill_after_create = False
        publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )

        self.assertNotIn(orphan_id, [item.comment_id for item in github.comments])
        with self.runtime.transaction() as connection:
            stored = postgres_review_runs.failure_status_target(connection, failed_run)
        self.assertEqual(stored.delivery_status, "suppressed")
        self.assertIsNone(stored.comment_id)

    def test_publisher_alternates_ready_review_and_failure_status_work(self) -> None:
        active_run, batch = self.start_recorded_run(
            request_key="fairness-publication", pr_number=41
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=active_run, plan=self.plan(batch)
            )
        failed_run, _ = self.start_recorded_run(
            request_key="fairness-failure", pr_number=42
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, failed_run, failure_code="review_deliver_error"
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        worker = PublicationWorker(
            self.runtime, github,
            PublisherPolicy(
                lease_duration=timedelta(seconds=30), heartbeat_interval=timedelta(seconds=5),
                retry_delay=timedelta(seconds=1), poll_interval=timedelta(milliseconds=10),
                max_comment_bytes=60_000,
            ), lease_owner="fairness-worker", stop_event=threading.Event(),
        )

        with self.assertLogs("review_agent.cli.publisher", level="INFO") as logs:
            worker.run(once=True)
            worker.run(once=True)

        messages = [record.getMessage() for record in logs.records]
        for expected in (
            f"Delivering publication {prepared.id} for review run {active_run}",
            f"Publication {prepared.id} for review run {active_run} finished with status posted",
            f"Delivering failure status for review run {failed_run}",
            f"Failure status for review run {failed_run} posted",
        ):
            self.assertIn(expected, messages)
        with self.runtime.transaction() as connection:
            publication = publications.get_publication(connection, prepared.id)
            failure = postgres_review_runs.failure_status_target(connection, failed_run)
        self.assertEqual(publication.status.value, "posted")
        self.assertEqual(failure.delivery_status, "posted")
        self.assertEqual(github.posted_publications, [])

    def test_newer_success_suppresses_older_pending_failure_status(self) -> None:
        failed_run, _ = self.start_recorded_run(request_key="older-pending-failure")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(connection, failed_run, failure_code="review_deliver_error")
            connection.execute(
                "UPDATE review_agent.review_runs SET failure_status_delivery_available_at = "
                "statement_timestamp() + INTERVAL '30 days' WHERE id = %s", (failed_run,),
            )
        newer_run, batch = self.start_recorded_run(request_key="newer-success")
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=newer_run, plan=self.plan(batch)
            )
        github = FakePostgresPublicationGitHub(self.runtime)

        publication_publish.publish_publication(
            self.runtime, publication_id=int(prepared.id), github=github,
            max_comment_bytes=60_000,
        )

        with self.runtime.transaction() as connection:
            stored = postgres_review_runs.failure_status_target(connection, failed_run)
        self.assertEqual(stored.delivery_status, "suppressed")
        self.assertIsNone(stored.comment_id)

    def test_manual_failure_recovery_excludes_an_older_pull_request_run(self) -> None:
        older_run, _ = self.start_recorded_run(request_key="older-failure-recovery")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, older_run, failure_code="review_deliver_error"
            )
        self.start_recorded_run(request_key="newer-review-recovery")

        with self.runtime.transaction() as connection:
            ordinary_claim = postgres_review_runs.claim_next_failure_status(
                connection,
                lease_owner="failure-worker",
                lease_duration=timedelta(minutes=5),
            )
            with self.assertRaises(postgres_review_runs.FailureStatusLeaseLost):
                postgres_review_runs.claim_failure_status(
                    connection,
                    run_id=older_run,
                    lease_owner="operator",
                    lease_duration=timedelta(minutes=5),
                )

        self.assertIsNone(ordinary_claim)

    def test_failure_status_retry_requires_a_nonblank_failure_code(self) -> None:
        run_id, _ = self.start_recorded_run(request_key="blank-delivery-failure")
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection, run_id, failure_code="review_deliver_error"
            )
            claim = postgres_review_runs.claim_failure_status(
                connection,
                run_id=run_id,
                lease_owner="failure-worker",
                lease_duration=timedelta(minutes=5),
            )

        with self.assertRaises(postgres_review_runs.ReviewRunError):
            with self.runtime.transaction() as connection:
                postgres_review_runs.retry_failure_status(
                    connection,
                    run_id=run_id,
                    lease_owner="failure-worker",
                    lease_generation=claim.target.delivery_lease_generation,
                    failure_code="   ",
                    retry_delay=timedelta(seconds=1),
                )

    def test_structured_suggestion_part_posts_from_the_exact_persisted_payload(
        self,
    ) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:suggestion-publication"
        )
        key = "sha256:" + ("8" * 64)
        plan = self.suggestion_plan(batch)
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=plan
            )
        repeated = publication_publish.prepare_review_publication(
            self.runtime,
            run_id=int(run_id),
            previous_verdicts=None,
            feedback_enabled=False,
            max_comment_bytes=60_000,
        )
        github = FakePostgresPublicationGitHub(self.runtime)
        with self.runtime.transaction() as connection:
            claim = publications.claim_publication(connection, prepared.id, lease_owner="publisher")
        generation = claim.publication.delivery_lease_generation
        tokens = Mock()
        tokens.app_bot_login.return_value = "review-agent[bot]"
        gateway = ReviewPublicationGateway(postgres=self.runtime, tokens=tokens, profile="default-standard",
                                           github_factory=Mock(return_value=github))
        client = ReviewGitHubGatewayClient("http://gateway.invalid")
        with (
            patch.object(github_app, "authorize_review_publication", return_value=Mock()),
            patch.object(client, "execute_publication_operation",
                         side_effect=lambda payload: result_mapping(gateway.execute(PublicationGatewayRequest.from_mapping(payload)))),
        ):
            result = publication_publish.publish_publication(
                self.runtime, publication_id=int(prepared.id),
                github=client.for_publication(publication_id=int(prepared.id), lease_owner="publisher",
                                              lease_generation=generation),
                lease_owner="publisher", lease_generation=generation, posted_github=client,
                max_comment_bytes=60_000,
            )

        self.assertEqual(repeated.suggestions_count, 1)
        self.assertEqual(
            tuple(
                (part.part_type, part.external_id)
                for part in result.published_parts
            ),
            (
                (PublicationPartType.SUGGESTION_REVIEW, 800),
                (PublicationPartType.SUMMARY, 700),
            ),
        )
        self.assertEqual(
            github.review_comments[0].body,
            "```suggestion\nTrue\n```\n\n"
            + f"review-agent:canonical publication={key}",
        )

    def test_suggestion_recovery_requires_one_exact_review_comment_multiset(
        self,
    ) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:exact-suggestion-recovery"
        )
        plan = self.suggestion_plan(batch, two_comments=True)
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=run_id, plan=plan
            )
        key = plan.publication_key
        first_body = (
            "```suggestion\nTrue\n```\n\n"
            f"review-agent:canonical publication={key}"
        )
        second_body = (
            "```suggestion\nFalse\n```\n\n"
            f"review-agent:canonical publication={key}"
        )

        def review_comment(
            *, comment_id: int, review_id: int, body: str, line: int
        ) -> PullRequestReviewComment:
            return PullRequestReviewComment(
                comment_id=comment_id,
                review_id=review_id,
                body=body,
                author_login="review-agent[bot]",
                path="backend/changed.py",
                commit_id="a" * 40,
                line=line,
                side="RIGHT",
                start_line=None,
                start_side=None,
            )

        github = FakePostgresPublicationGitHub(self.runtime)
        github.review_comments = [
            review_comment(comment_id=770, review_id=77, body=first_body, line=7),
            review_comment(comment_id=771, review_id=77, body=first_body, line=7),
            review_comment(comment_id=780, review_id=78, body=first_body, line=7),
            review_comment(comment_id=781, review_id=78, body=second_body, line=8),
        ]

        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )

        suggestion = next(
            part
            for part in result.published_parts
            if part.part_type is PublicationPartType.SUGGESTION_REVIEW
        )
        self.assertEqual(suggestion.external_id, 78)
        self.assertEqual(result.recovered_parts, 1)

    def test_suggestion_failure_does_not_publish_a_misleading_summary(self) -> None:
        run_id, batch = self.start_recorded_run(
            request_key="github:issue-comment:suggestion-failure"
        )
        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection,
                run_id=run_id,
                plan=self.suggestion_plan(batch),
            )
        github = FakePostgresPublicationGitHub(self.runtime)
        github.fail_on_review_create = True

        result = publication_publish.publish_publication(
            self.runtime,
            publication_id=int(prepared.id),
            github=github,
            max_comment_bytes=60_000,
        )

        self.assertEqual(result.status, "publish_failed")
        self.assertEqual(github.comments, [])

    def test_invalid_cross_run_finding_rolls_back_the_whole_plan(self) -> None:
        run_id, batch = self.start_recorded_run()
        plan = self.plan(batch)
        invalid = replace(
            plan,
            findings=(
                replace(
                    plan.findings[0],
                    source_review_run_id=int(run_id) + 1000,
                ),
            ),
        )

        with self.assertRaises(publications.PublicationConflict):
            with self.runtime.transaction() as connection:
                publications.prepare_publication(
                    connection, run_id=run_id, plan=invalid
                )

        with self.runtime.transaction() as connection:
            count = connection.execute(
                "SELECT count(*) FROM review_agent.publications"
            ).fetchone()
        assert count is not None
        self.assertEqual(count[0], 0)

    def test_prepare_persists_current_and_prior_lifecycle_outcomes(self) -> None:
        prior_inputs = tuple(
            self.finding(
                rule_id=f"correctness.prior-outcome-{index}",
                anchor=f"prior outcome {index}",
                line=10 + index,
            )
            for index in range(4)
        )
        first_run, first_batch = self.start_recorded_run(
            request_key="github:issue-comment:outcomes-1",
            findings=prior_inputs,
        )
        with self.runtime.transaction() as connection:
            postgres_review_runs.fail_run(
                connection,
                first_run,
                failure_code="fixture_completed",
                findings_count=4,
            )

        result = support.start_review(
            self.runtime,
            review_runs.RunRequest(
                provider="github",
                provider_repository_id=981,
                repository="team/service",
                pr_number=41,
                base_sha="b" * 40,
                head_sha="e" * 40,
                policy_revision="profile@1",
                resolved_config_schema_version=1,
                resolved_config={"profile": "default-standard"},
                request_key="github:issue-comment:outcomes-2",
            ),
        )
        assert isinstance(result, postgres_review_runs.StartedRun)
        support.register_changed_files(
            self.runtime,
            run_id=result.run.id,
            files=(
                review_runs.RunChangedFile(
                    path="backend/changed.py", change_status="modified"
                ),
            ),
            changed_files_reported=1,
            registration_complete=True,
        )
        current_batch = review_findings.record_run_findings(
            self.runtime,
            run_id=result.run.id,
            head_sha="e" * 40,
            findings=(
                self.finding(
                    rule_id="correctness.current-outcome",
                    anchor="current outcome",
                    line=30,
                ),
            ),
            changed_files=(
                review_findings.ChangedFileContext(
                    path="backend/changed.py",
                    context_hash="f" * 40,
                    context_hash_source="blob",
                ),
            ),
        )
        with self.runtime.transaction() as connection:
            for phase in (
                ReviewPhase.FETCHING_PR,
                ReviewPhase.COLLECTING_DIFF,
                ReviewPhase.REVIEWING,
                ReviewPhase.RENDERING,
            ):
                postgres_review_runs.advance_phase(connection, result.run.id, phase)

        current = current_batch.items[0]
        outcome_inputs = [
            PublicationFindingInput(
                finding_id=int(current.finding_id),
                source_finding_occurrence_id=int(current.occurrence_id),
                source_review_run_id=int(result.run.id),
                local_reference=current.local_reference,
                outcome=PublicationFindingOutcome.CURRENT,
            )
        ]
        for item, outcome in zip(
            first_batch.items,
            (
                PublicationFindingOutcome.RESOLVED,
                PublicationFindingOutcome.INVALIDATED,
                PublicationFindingOutcome.SUPPRESSED,
                PublicationFindingOutcome.NOT_CHECKED,
            ),
            strict=True,
        ):
            outcome_inputs.append(
                PublicationFindingInput(
                    finding_id=int(item.finding_id),
                    source_finding_occurrence_id=int(item.occurrence_id),
                    source_review_run_id=int(first_run),
                    local_reference=item.local_reference,
                    outcome=outcome,
                    outcome_evidence=f"Evidence for {outcome.value}.",
                )
            )
        plan = resolve_publication_plan(
            publication_key="sha256:" + ("9" * 64),
            rendered_markdown="all outcomes\n",
            rendered_blocks_schema_version=1,
            rendered_blocks=({"kind": "header", "markdown": "all outcomes"},),
            parts=(
                PublicationPartInput(
                    part_type=PublicationPartType.SUMMARY,
                    part_number=1,
                    payload_schema_version=1,
                    payload={
                        "body": (
                            "all outcomes\n\n<!-- review-agent:canonical publication="
                            + ("sha256:" + ("9" * 64))
                            + " part=1/1 -->"
                        )
                    },
                ),
            ),
            findings=tuple(outcome_inputs),
        )

        with self.runtime.transaction() as connection:
            prepared = publications.prepare_publication(
                connection, run_id=result.run.id, plan=plan
            )

        self.assertEqual(
            {finding.outcome for finding in prepared.plan.findings},
            {PublicationFindingOutcome.CURRENT, PublicationFindingOutcome.RESOLVED,
             PublicationFindingOutcome.INVALIDATED, PublicationFindingOutcome.SUPPRESSED,
             PublicationFindingOutcome.NOT_CHECKED},
        )


if __name__ == "__main__":
    unittest.main()
