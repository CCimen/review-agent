from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone
from functools import partial
from typing import Any
from unittest.mock import Mock, patch

from tests.review_scenario import ReportingTestCase

from review_agent import capacity
from review_agent.domain.finding import TEXT_LIMITS
from review_agent.github.gateway import GitHubGatewayRejected
from review_agent.github.source import ReviewPullSource
from review_agent.operations import inspection
from review_agent.review import decisions as review_decisions, findings as review_findings
from review_agent.tools import findings as tools


class FindingHistoryTests(ReportingTestCase):
    def test_unpublished_occurrences_cannot_replace_or_crowd_out_posted_evidence(self) -> None:
        prior = self.reviews.start(pr_number=60, request_suffix="prior")
        batch = self.reviews.record_finding(
            prior, findings=(self.reviews.finding(), self.reviews.finding(anchor="other default")),
        )
        self.reviews.publish_run(prior, batch, key_character="a")

        paths = ("src/flags.py", *(f"src/unrelated_{i}.py" for i in range(199)))
        abandoned = self.reviews.start(
            pr_number=60, request_suffix="abandoned", head_sha="d" * 40, paths=paths,
        )
        self.reviews.record_finding(
            abandoned, head_sha="d" * 40,
            findings=tuple(self.reviews.finding(path=p, evidence="Unpublished change.") for p in paths),
        )
        retry = self.reviews.start(pr_number=60, request_suffix="retry", head_sha="e" * 40)
        query = review_findings.FindingContextQuery(
            repository=self.reviews.repository, paths=("src/other.py",), pr_number=60,
        )
        repeats = review_findings.load_live_context(self.runtime, query)["repeat_review_findings"]
        self.assertEqual(
            {item["local_reference"]: item["previous_run_id"] for item in repeats},
            {item.local_reference: prior.run.id for item in batch.items},
        )

        # A posted review with no open items must not revive older observations.
        empty = self.reviews.record_finding(retry, findings=(), head_sha="e" * 40)
        self.reviews.publish_run(retry, empty, key_character="b")
        self.reviews.start(pr_number=60, request_suffix="after-empty", head_sha="f" * 40)
        self.assertEqual(review_findings.load_live_context(self.runtime, query)["repeat_review_findings"], [])

    def history_source(self, run_id: int, pr_number: int) -> Mock:
        self.enterContext(patch.object(tools, "postgres_runtime", return_value=self.runtime))
        source = self.enterContext(patch.object(tools, "gateway_source_session")).return_value
        source.run_id = run_id
        source.client.get_review_pull.return_value = ReviewPullSource(self.reviews.repository, pr_number, {})
        identity = source.client.get_review_identity.return_value
        identity.repository = self.reviews.repository
        identity.pr_number = pr_number
        self.enterContext(capacity.execution(capacity.CapacityLimits(7_000, 1_000, 7_000)))
        return source

    def read_history(self, *, part: int = 0, **args: object) -> dict[str, Any]:
        # Exercise the tool without the worker lease, which sets its own capacity.
        raw = inspect.unwrap(tools.finding_history)(args, review_part=part)
        self.assertLessEqual(len(raw), capacity.current().result_max_chars)
        return json.loads(raw)

    def test_review_parts_keep_local_history_and_final_pages_each_prior_finding_once(self) -> None:
        paths = tuple(f"src/rate_{i}.py" for i in range(20))
        prior = self.reviews.start(pr_number=60, request_suffix="prior", paths=paths)
        batch = self.reviews.record_finding(prior, findings=tuple(self.reviews.finding(path=p) for p in paths))
        self.reviews.publish_run(prior, batch, key_character="a")
        current = self.reviews.start(pr_number=60, request_suffix="next", head_sha="d" * 40, paths=paths)

        source = self.history_source(current.run.id, pr_number=60)
        client = source.client
        read = partial(self.read_history, run_id=current.run.id)
        local = read(part=1, paths=[paths[0]])
        self.assertEqual(local["repeat_review_findings"], [])
        self.assertEqual([x["path"] for x in local["recent_findings"]], [paths[0]])
        self.assertIn("error", read(part=1, paths=[], scope="prior"))
        self.assertIn("error", read(paths=[], scope="paths"))
        self.assertIn("error", read(part=1, paths=[], scope="paths"))

        self.assertIn("error", read(part=1, paths=[]))
        client.reset_mock()
        page = read(paths=[], scope="prior")
        self.assertEqual(page["recent_findings"], [])
        cursor = page["next_cursor"]
        self.assertTrue(cursor)
        self.assertIn("error", read(paths=[paths[0]], scope="paths", cursor=cursor))
        # A copied cursor with a different position must never skip a record.
        forged = cursor.rpartition(":")[0] + ":1"
        self.assertIn("error", read(paths=[], scope="prior", cursor=forged))
        first_cursor = cursor
        received = list(page["repeat_review_findings"])
        while cursor:
            self.assertLess(len(received), len(paths))
            page = read(paths=[], scope="prior", cursor=cursor)
            self.assertTrue(page["repeat_review_findings"])
            received.extend(page["repeat_review_findings"])
            cursor = page["next_cursor"]
        self.assertCountEqual(
            [item["local_reference"] for item in received],
            [item.local_reference for item in batch.items],
        )

        client.get_review_pull.assert_called_once()
        self.assertTrue(client.get_review_identity.called)
        with capacity.execution(capacity.CapacityLimits(100_000, 10_000, 100_000)):
            combined = read(paths=[paths[0]])
            self.assertEqual(combined["repeat_review_findings"], received)
            self.assertEqual(combined["recent_findings"], local["recent_findings"])
            self.assertEqual(read(paths=[paths[0]], scope="paths"), local)
            self.assertEqual(len(read(paths=[])["recent_findings"]), len(paths))

        source.run_id += 1
        self.assertIn("error", read(paths=[], scope="prior", cursor=first_cursor))
        source.run_id = current.run.id
        client.get_review_identity.side_effect = GitHubGatewayRejected("repository_not_authorized")
        self.assertIn("no longer enabled", read(paths=[], scope="prior", cursor=first_cursor)["error"])
        client.get_review_identity.side_effect = None
        review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.reviews.repository,
                fingerprint=batch.items[0].fingerprint,
                decision="false_positive",
                reason="Reassessed while the reviewer was paging.",
                actor="operator@example.org",
                occurrence_id=int(batch.items[0].occurrence_id),
                expires_days=45,
            ),
            now=datetime.now(timezone.utc),
        )
        self.assertIn("error", read(paths=[], scope="prior", cursor=first_cursor))

    def test_oversized_history_entry_does_not_hide_later_findings_or_path_history(self) -> None:
        paths = ("a.py", "b.py", "c.py")
        prior = self.reviews.start(pr_number=60, request_suffix="escaped", paths=paths)
        # Valid field lengths can still exceed the minimum window after JSON escaping.
        escaped = {key: '"' * length for key, length in TEXT_LIMITS.items()}
        batch = self.reviews.record_finding(prior, findings=(
            self.reviews.finding(path=paths[0]),
            self.reviews.finding(path=paths[1], symbol="x" * 200, anchor="a" * 240, **escaped),
            self.reviews.finding(path=paths[2]),
        ))
        self.reviews.publish_run(prior, batch, key_character="a")
        current = self.reviews.start(pr_number=60, request_suffix="recheck", head_sha="d" * 40, paths=paths)
        history = review_findings.load_live_context(
            self.runtime, review_findings.FindingContextQuery(self.reviews.repository, paths, 60),
        )
        self.history_source(current.run.id, pr_number=60)
        read = partial(self.read_history, run_id=current.run.id, paths=list(paths))
        cursor = None
        pages: list[dict[str, Any]] = []
        while True:
            page = read(cursor=cursor)
            pages.append(page)
            cursor = page.get("next_cursor")
            if not cursor:
                break
            self.assertLess(len(pages), 6)

        for section in ("repeat_review_findings", "recent_findings"):
            self.assertEqual(
                [item for page in pages for item in page[section]],
                [item for item in history[section] if item["path"] != paths[1]],
            )
        markers = [page["oversized_entry"] for page in pages if "oversized_entry" in page]
        self.assertEqual([m["section"] for m in markers], ["repeat_review_findings", "recent_findings"])
        self.assertEqual(markers[0]["local_reference"], batch.items[1].local_reference)
        self.assertEqual(markers[0]["fingerprint"], batch.items[1].fingerprint)
        with capacity.execution(capacity.CapacityLimits(100_000, 10_000, 100_000)):
            self.assertEqual(read(), history)

    def test_live_context_filters_before_limit_and_resolves_repeat_suppression(
        self,
    ) -> None:
        prior = self.reviews.start(pr_number=60, request_suffix="4401")
        prior_batch = self.reviews.record_finding(
            prior,
            findings=(
                self.reviews.finding(),
                self.reviews.finding(
                    rule_id="reliability.retry-contract",
                    anchor="retry contract",
                    title="Retry contract can lose a request",
                ),
            ),
        )
        review_decisions.decide_finding(
            self.runtime,
            review_decisions.DecisionRequest(
                repository=self.reviews.repository,
                fingerprint=prior_batch.items[0].fingerprint,
                decision="false_positive",
                reason="The reviewed context proves this is intentional.",
                actor="operator@example.org",
                occurrence_id=int(prior_batch.items[0].occurrence_id),
                expires_days=45,
            ),
            # The context reader uses the wall clock, so the decision must be
            # recorded inside its own expiry window.
            now=datetime.now(timezone.utc),
        )
        self.reviews.start(
            pr_number=60,
            request_suffix="4402",
            head_sha="d" * 40,
        )

        unrelated = tuple(
            self.reviews.finding(path=f"src/unrelated_{index:03d}.py") for index in range(200)
        )
        self.reviews.record_finding(
            self.reviews.start(
                pr_number=61,
                request_suffix="4403",
                paths=tuple(item.path for item in unrelated),
            ),
            findings=unrelated,
        )

        context = review_findings.load_live_context(
            self.runtime,
            review_findings.FindingContextQuery(
                repository=self.reviews.repository,
                paths=("src/flags.py",),
                pr_number=60,
            ),
        )

        self.assertEqual(
            {item["fingerprint"] for item in context["recent_findings"]},
            {item.fingerprint for item in prior_batch.items},
        )
        self.assertEqual(
            [item["fingerprint"] for item in context["historical_suppressions"]],
            [prior_batch.items[0].fingerprint],
        )
        self.assertEqual(
            [item["fingerprint"] for item in context["repeat_review_findings"]],
            [prior_batch.items[1].fingerprint],
        )

        repository_context = review_findings.load_live_context(
            self.runtime,
            review_findings.FindingContextQuery(
                repository=self.reviews.repository,
                paths=(),
            ),
        )
        self.assertEqual(len(repository_context["recent_findings"]), 30)
        self.assertEqual(
            [
                item["path"]
                for item in repository_context["recent_findings"]
                if not str(item["path"]).startswith("src/unrelated_")
            ],
            [],
        )

    def test_visible_finding_limit_is_applied_after_suppression(self) -> None:
        visible_findings = (
            self.reviews.finding(path="src/visible_one.py"),
            self.reviews.finding(path="src/visible_two.py"),
        )
        visible = self.reviews.record_finding(
            self.reviews.start(
                pr_number=62,
                request_suffix="4411",
                paths=tuple(item.path for item in visible_findings),
            ),
            findings=visible_findings,
        )
        suppressed_findings = (
            self.reviews.finding(path="src/suppressed_one.py"),
            self.reviews.finding(path="src/suppressed_two.py"),
        )
        suppressed = self.reviews.record_finding(
            self.reviews.start(
                pr_number=63,
                request_suffix="4412",
                paths=tuple(item.path for item in suppressed_findings),
            ),
            findings=suppressed_findings,
        )
        for item in suppressed.items:
            review_decisions.decide_finding(
                self.runtime,
                review_decisions.DecisionRequest(
                    repository=self.reviews.repository,
                    fingerprint=item.fingerprint,
                    decision="false_positive",
                    reason="The reviewed context proves this is intentional.",
                    actor="operator@example.org",
                    occurrence_id=int(item.occurrence_id),
                    expires_days=45,
                ),
                now=datetime(2026, 8, 25, 12, 0, tzinfo=timezone.utc),
            )

        listed = inspection.list_findings(
            self.runtime,
            repository=self.reviews.repository,
            limit=2,
            include_suppressed=False,
            now=datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(
            {item.fingerprint for item in listed},
            {item.fingerprint for item in visible.items},
        )
