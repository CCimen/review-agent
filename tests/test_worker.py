from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import io
from pathlib import Path
import sys
import subprocess
import textwrap
import tempfile
import threading
import unittest
import urllib.error
from typing import Any, cast
from unittest.mock import Mock, patch


PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

from review_agent.review import (
    contract as review_contract,
    runs as review_runs,
)
from review_agent.https import SameOriginHttpsRedirectHandler
from review_agent.domain.review import ReviewRunId
from review_agent.postgres import jobs
from review_agent.postgres.telemetry import TokenUsage
from review_agent.postgres.runtime import (
    PostgreSQLRuntime,
    PostgreSQLUnavailable,
)
from review_agent.hermes.chat import (
    HermesChatClient,
    HermesChatConfigurationError,
    HermesChatSettings,
    parse_usage,
)
from review_agent.review.turn import ClaimedReview, ReviewTurnError
from review_agent.cli.worker import (
    ReviewWorker,
    WorkerConfigurationError,
    WorkerPolicy,
)


class _ChatHandler(BaseHTTPRequestHandler):
    requests: list[tuple[dict[str, str], dict[str, object]]] = []
    response_status = 200

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.requests.append((dict(self.headers), body))
        response = b'{"choices":[{"message":{"role":"assistant","content":"done"}}]}'
        self.send_response(self.response_status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class WorkerBoundaryTests(unittest.TestCase):
    def test_documentation_preflight_routes_terminal_and_semantic_work(self) -> None:
        from review_agent.documentation import (
            preflight as documentation_preflight,
        )
        from review_agent.publication import (
            publish as publication_publish,
        )
        from review_agent.domain.review import ReviewPurpose

        for frozen in (True, False):
            with self.subTest(frozen=frozen):
                runtime = Mock(spec=PostgreSQLRuntime)
                runtime.transaction.side_effect = lambda: nullcontext(Mock())
                client = self._client()
                client.review.return_value = None
                claimed = replace(self._claim(generation=1), purpose=ReviewPurpose.DOCUMENTATION)
                worker = ReviewWorker(runtime, client, self._policy(), lease_owner="worker",
                    stop_event=threading.Event(), source_client=Mock())
                with (
                    patch.object(documentation_preflight, "run_preflight", return_value=Mock(frozen=frozen)) as preflight,
                    patch.object(publication_publish, "prepare_documentation_publication") as publish,
                    patch.object(jobs, "get_job", return_value=replace(claimed.job, status=jobs.ReviewJobStatus.SUCCEEDED)),
                ):
                    worker._execute(claimed)
                preflight.assert_called_once()
                self.assertEqual(client.review.call_count, 0 if frozen else 1)
                self.assertEqual(publish.call_count, 1 if frozen else 0)

    def setUp(self) -> None:
        _ChatHandler.requests = []
        _ChatHandler.response_status = 200
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _ChatHandler)
        self.server_thread = threading.Thread(target=self.server.serve_forever)
        self.server_thread.start()
        self.addCleanup(self._stop_server)
        contract = self._contract()
        contract_loader = patch.object(
            review_contract, "load_installed_contract", return_value=contract
        )
        contract_loader.start()
        self.addCleanup(contract_loader.stop)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join()

    def test_hermes_usage_is_bounded_and_optional(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            skill = Path(directory) / "SKILL.md"
            skill.write_text("Review the assigned request.")
            response = Mock()
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            opener = Mock()
            opener.open.return_value = response
            client = HermesChatClient(
                HermesChatSettings(
                    endpoint="http://127.0.0.1:8642/v1/review-agent/review",
                    bearer_token="test-token",
                    skill_path=skill,
                ),
                opener=opener,
            )
            response.read.return_value = b'{"usage":{"prompt_tokens":12,"completion_tokens":3,"total_tokens":15}}'
            self.assertEqual(
                client.review(self._claim(generation=1), timeout=self._timeout()),
                TokenUsage(12, 3, 15),
            )
            response.read.assert_called_once_with(1024 * 1024 + 1)
            for body in (b"not json", b"{}", b" " * (1024 * 1024 + 1)):
                response.read.return_value = body
                self.assertIsNone(
                    client.review(self._claim(generation=1), timeout=self._timeout())
                )
            response.read.side_effect = TimeoutError("optional response body timed out")
            self.assertIsNone(
                client.review(self._claim(generation=1), timeout=self._timeout())
            )
        for usage in (
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            {"prompt_tokens": True, "completion_tokens": 1, "total_tokens": 2},
            {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 3},
        ):
            self.assertIsNone(parse_usage(json.dumps({"usage": usage}).encode()))

    def test_unfinished_turns_keep_a_bounded_cause_and_their_usage(self) -> None:
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        with tempfile.TemporaryDirectory() as directory:
            skill = Path(directory) / "SKILL.md"
            skill.write_text("Review the assigned request.")
            client = HermesChatClient(
                HermesChatSettings(
                    endpoint="http://127.0.0.1:8642/v1/review-agent/review",
                    bearer_token="test-token",
                    skill_path=skill,
                ),
                opener=opener,
            )

            def failure(body: bytes | None = None, status: int | None = None) -> ReviewTurnError:
                if status is None:
                    opener.open.side_effect = None
                    opener.open.return_value = response
                    response.read.return_value = body
                else:
                    opener.open.side_effect = urllib.error.HTTPError(
                        "http://127.0.0.1:8642", status, "error", HTTPMessage(),
                        io.BytesIO(body or b""),
                    )
                with self.assertRaises(ReviewTurnError) as caught:
                    client.review(self._claim(generation=1), timeout=self._timeout())
                return caught.exception

            overloaded = failure(json.dumps({
                "choices": [{"message": {"content": "x"}, "finish_reason": "error"}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10},
                "hermes": {"failed": True, "error": "API call failed after 3 retries: overloaded",
                           "error_code": "agent_error"},
            }).encode())
            for reason, source_code, expected in (
                ("length", "iteration_budget_exhausted", "hermes_iteration_budget_exhausted"),
                ("length", "output_truncated", "hermes_output_truncated"),
                ("cancelled", "agent_error", "hermes_cancelled"),
            ):
                with self.subTest(reason=reason, source_code=source_code):
                    stopped = failure(json.dumps({
                        "choices": [{"finish_reason": reason}],
                        "hermes": {"completed": False, "error_code": source_code},
                    }).encode())
                    self.assertEqual(stopped.code, expected)
            incomplete = failure(json.dumps({"error": {
                "message": "Agent run did not produce a response.", "code": "agent_incomplete",
            }}).encode(), status=502)
            throttled = failure(b'{"error":{"code":"rate_limited","message":"secret detail"}}', status=429)
            unreadable = failure(b"<html>", status=503)
            # Malformed failure metadata is ignored; valid usage still counts.
            opener.open.side_effect = None
            for finish_reason in ([], {}):
                response.read.return_value = json.dumps({
                    "choices": [{"finish_reason": finish_reason}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                }).encode()
                self.assertEqual(
                    client.review(self._claim(generation=1), timeout=self._timeout()),
                    TokenUsage(2, 1, 3),
                )

        self.assertEqual(
            (overloaded.code, overloaded.detail, overloaded.usage, overloaded.retryable),
            ("hermes_agent_error", "API call failed after 3 retries: overloaded",
             TokenUsage(9, 1, 10), True),
        )
        self.assertEqual(
            (incomplete.code, incomplete.detail),
            ("hermes_agent_error", "Agent run did not produce a response."),
        )
        # Other error bodies keep only their machine-readable code.
        self.assertEqual((throttled.code, throttled.detail), ("hermes_http_429", "rate_limited"))
        self.assertEqual((unreadable.code, unreadable.detail), ("hermes_http_503", None))

    def test_documentation_request_uses_installed_docs_procedure_and_exact_run(self) -> None:
        from review_agent.domain.review import ReviewPurpose

        with tempfile.TemporaryDirectory() as directory:
            code_skill = Path(directory) / "code.md"
            docs_skill = Path(directory) / "docs.md"
            code_skill.write_text("Code procedure.")
            docs_skill.write_text("Documentation procedure.")
            settings = HermesChatSettings(
                endpoint=f"http://127.0.0.1:{self.server.server_port}/v1/review-agent/review",
                bearer_token="test-token", skill_path=code_skill,
                documentation_skill_path=docs_skill,
            )
            claimed = replace(self._claim(generation=1), purpose=ReviewPurpose.DOCUMENTATION)
            HermesChatClient(settings).review(claimed, timeout=self._timeout())
            with self.assertRaisesRegex(ReviewTurnError, "skill is not installed"):
                HermesChatClient(replace(settings, documentation_skill_path=None)).review(
                    claimed, timeout=self._timeout(),
                )
            docs_skill.write_text("---\nname: unclosed\n", encoding="utf-8")
            with self.assertRaisesRegex(HermesChatConfigurationError, "review-agent-docs"):
                HermesChatClient(settings)
        self.assertEqual(len(_ChatHandler.requests), 1)
        headers, body = _ChatHandler.requests[0]
        messages = body["messages"]
        self.assertEqual(messages[0]["content"], "Documentation procedure.")
        self.assertIn(f"review_agent_docs_begin first with run_id {claimed.job.review_run_id}", messages[1]["content"])
        self.assertEqual(headers["Idempotency-Key"], "review-agent-job-17-lease-1")

    def test_usage_storage_failure_does_not_change_completed_job(self) -> None:
        runtime = Mock(spec=PostgreSQLRuntime)
        connection = Mock()
        connection.execute.side_effect = PostgreSQLUnavailable("database unavailable")
        runtime.transaction.side_effect = lambda: nullcontext(connection)
        client = self._client()
        client.review.return_value = TokenUsage(12, 3, 15)
        claimed = self._claim(generation=1)
        worker = ReviewWorker(
            runtime, client, self._policy(), lease_owner="worker", stop_event=threading.Event()
        )
        with (
            patch.object(jobs, "get_job", return_value=replace(claimed.job, status=jobs.ReviewJobStatus.SUCCEEDED)),
            patch.object(review_runs, "fail_claimed_job_in_transaction") as fail,
            self.assertLogs("review_agent.postgres.telemetry", level="WARNING"),
        ):
            worker._execute(claimed)
        fail.assert_not_called()

    def test_a_split_review_tells_each_session_its_role_and_an_ordinary_one_nothing_new(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            skill_path = Path(directory) / "SKILL.md"
            skill_path.write_text(
                "---\nname: review-agent-pr\n---\nFollow the review procedure.\n",
                encoding="utf-8",
            )
            client = HermesChatClient(
                HermesChatSettings(
                    endpoint=(
                        f"http://127.0.0.1:{self.server.server_port}"
                        "/v1/review-agent/review"
                    ),
                    bearer_token="test-token",
                    skill_path=skill_path,
                )
            )
            ordinary = self._claim(generation=1)
            client.review(ordinary, timeout=self._timeout())
            client.review(replace(ordinary, part=3, parts=11), timeout=self._timeout())
            client.review(replace(ordinary, parts=11), timeout=self._timeout())

        (system, user), (part_system, part_user), (final_system, final_user) = (
            tuple(message["content"] for message in body["messages"])
            for _, body in _ChatHandler.requests
        )
        self.assertEqual(system, "Follow the review procedure.\n")
        self.assertTrue(user.startswith("Continue the assigned durable pull-request review."))
        self.assertTrue(part_system.startswith(system))
        self.assertIn("This session reviews one part", part_system)
        self.assertRegex(" ".join(part_system.split()), r"part_notes.*contracts.*`findings` is empty")
        self.assertIn("part 3 of 11", part_user)
        self.assertIn("review_agent_memory_record", part_user)
        self.assertTrue(final_system.startswith(system))
        self.assertIn("review_agent_part_report", final_system)
        self.assertRegex(" ".join(final_system.split()), r"contract notes.*unchanged callers")
        self.assertNotIn("This session reviews one part", final_system)
        self.assertIn("11 part reports", final_user)
        for message in (user, part_user, final_user):
            self.assertIn("existing_run_id 23", message)

    def test_reclaim_changes_identity_while_each_generation_is_stable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            skill_path = Path(directory) / "SKILL.md"
            skill_path.write_text(
                "---\nname: review-agent-pr\n---\nFollow the review procedure.\n",
                encoding="utf-8",
            )
            settings = HermesChatSettings(
                endpoint=f"http://127.0.0.1:{self.server.server_port}/v1/review-agent/review",
                bearer_token="test-token",
                skill_path=skill_path,
            )

            def verify(*, skill_contents: dict[str, bytes]) -> review_contract.ReviewContract:
                self.assertEqual(skill_contents, {"review-agent-pr": skill_path.read_bytes()})
                skill_path.write_text("Replacement instructions.", encoding="utf-8")
                return self._contract()

            with patch.object(review_contract, "load_installed_contract", side_effect=verify):
                client = HermesChatClient(settings)
            first = self._claim(generation=1)
            second = self._claim(generation=2)
            client.review(first, timeout=self._timeout())
            client.review(first, timeout=self._timeout())
            client.review(second, timeout=self._timeout())

        self.assertEqual(len(_ChatHandler.requests), 3)
        first_headers, first_body = _ChatHandler.requests[0]
        retry_headers, _ = _ChatHandler.requests[1]
        second_headers, second_body = _ChatHandler.requests[2]
        self.assertEqual(
            first_headers["Idempotency-Key"],
            "review-agent-job-17-lease-1",
        )
        self.assertEqual(
            retry_headers["Idempotency-Key"],
            first_headers["Idempotency-Key"],
        )
        self.assertEqual(
            second_headers["Idempotency-Key"],
            "review-agent-job-17-lease-2",
        )
        self.assertEqual(
            first_headers["X-Hermes-Session-Id"],
            "review-agent-job-17-lease-1",
        )
        self.assertEqual(
            second_headers["X-Hermes-Session-Id"],
            "review-agent-job-17-lease-2",
        )
        self.assertEqual(
            second_headers["Idempotency-Key"],
            second_headers["X-Hermes-Session-Id"],
        )
        self.assertEqual(first_body["model"], "gpt-test")
        self.assertEqual(first_body["provider"], "openai-codex")
        self.assertEqual(first_body["model_options"], {"reasoning": {"enabled": True, "effort": "high"}})
        self.assertEqual(second_body["stream"], False)
        messages = cast(list[dict[str, Any]], second_body["messages"])
        self.assertEqual(messages[0]["content"], "Follow the review procedure.\n")
        self.assertIn("existing_run_id 23", messages[1]["content"])

    def test_http_status_classifies_retryable_and_terminal_failures(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            skill_path = Path(directory) / "SKILL.md"
            skill_path.write_text("Review safely.\n", encoding="utf-8")
            client = HermesChatClient(
                HermesChatSettings(
                    endpoint=(
                        f"http://127.0.0.1:{self.server.server_port}"
                        "/v1/review-agent/review"
                    ),
                    bearer_token="test-token",
                    skill_path=skill_path,
                )
            )
            for status, retryable in ((429, True), (400, False)):
                with self.subTest(status=status):
                    _ChatHandler.response_status = status
                    with self.assertRaises(ReviewTurnError) as caught:
                        client.review(
                            self._claim(generation=1), timeout=self._timeout()
                        )
                    self.assertEqual(caught.exception.retryable, retryable)

    def test_hermes_credentials_reject_cross_origin_redirects(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            skill_path = Path(directory) / "SKILL.md"
            skill_path.write_text("Review safely.\n", encoding="utf-8")
            client = HermesChatClient(
                HermesChatSettings(
                    endpoint="http://hermes-review:8642/v1/review-agent/review",
                    bearer_token="internal-secret",
                    skill_path=skill_path,
                )
            )

        self.assertTrue(
            any(
                type(handler) is SameOriginHttpsRedirectHandler
                for handler in client._opener.handlers
            )
        )

    def test_worker_retries_after_a_transient_claim_failure(self) -> None:
        stop = threading.Event()
        runtime = Mock(spec=PostgreSQLRuntime)
        client = self._client()
        worker = ReviewWorker(
            runtime,
            client,
            self._policy(),
            lease_owner="worker-test",
            stop_event=stop,
        )
        attempts = 0

        def claim() -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise PostgreSQLUnavailable("temporary outage")
            stop.set()
            return None

        with (
            patch.object(worker, "_recover_if_due"),
            patch.object(worker, "_claim", side_effect=claim),
            self.assertLogs("review_agent.cli.worker", level="WARNING") as logged,
        ):
            worker.run()

        self.assertEqual(attempts, 2)
        self.assertIn("claim deferred", "\n".join(logged.output))
        client.review.assert_not_called()

    def test_worker_claims_only_for_available_execution_slots(self) -> None:
        stop = threading.Event()
        runtime = Mock(spec=PostgreSQLRuntime)
        client = self._client()
        worker = ReviewWorker(
            runtime,
            client,
            replace(self._policy(), concurrency=2),
            lease_owner="worker-test",
            stop_event=stop,
        )
        claims = [
            replace(
                self._claim(generation=1),
                job=replace(
                    self._claim(generation=1).job,
                    id=job_id,
                    review_run_id=ReviewRunId(job_id + 100),
                ),
            )
            for job_id in range(1, 5)
        ]
        two_started = threading.Event()
        recovery_while_full = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        active = 0
        maximum_active = 0
        completed: list[int] = []
        errors: list[BaseException] = []

        def claim() -> ClaimedReview | None:
            if claims:
                return claims.pop(0)
            stop.set()
            return None

        def execute(claimed: ClaimedReview) -> None:
            nonlocal active, maximum_active
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
                if active == 2:
                    two_started.set()
            release.wait()
            with lock:
                completed.append(claimed.job.id)
                active -= 1

        def run_worker() -> None:
            try:
                worker.run()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        def recover() -> None:
            if two_started.is_set():
                recovery_while_full.set()

        with (
            patch.object(worker, "_recover_if_due", side_effect=recover),
            patch.object(worker, "_claim", side_effect=claim) as claim_job,
            patch.object(worker, "_execute", side_effect=execute),
        ):
            runner = threading.Thread(target=run_worker)
            runner.start()
            self.assertTrue(two_started.wait(timeout=2))
            self.assertTrue(recovery_while_full.wait(timeout=2))
            self.assertEqual(claim_job.call_count, 2)
            release.set()
            runner.join(timeout=2)

        self.assertFalse(runner.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(maximum_active, 2)
        self.assertCountEqual(completed, [1, 2, 3, 4])

    def test_worker_concurrency_must_be_positive(self) -> None:
        with self.assertRaisesRegex(
            WorkerConfigurationError, "concurrency must be positive"
        ):
            replace(self._policy(), concurrency=0)

    def test_unexpected_execution_error_stops_and_fails_after_active_drain(
        self,
    ) -> None:
        stop = threading.Event()
        worker = ReviewWorker(
            Mock(spec=PostgreSQLRuntime),
            self._client(),
            replace(self._policy(), concurrency=2),
            lease_owner="worker-test",
            stop_event=stop,
        )
        claims = [
            replace(
                self._claim(generation=1),
                job=replace(self._claim(generation=1).job, id=job_id),
            )
            for job_id in (1, 2)
        ]
        second_started = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def claim() -> ClaimedReview | None:
            return claims.pop(0) if claims else None

        def execute(claimed: ClaimedReview) -> None:
            if claimed.job.id == 1:
                second_started.wait(timeout=2)
                raise RuntimeError("unexpected probe")
            second_started.set()
            release.wait()

        def run_worker() -> None:
            try:
                worker.run()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        with (
            patch.object(worker, "_recover_if_due"),
            patch.object(worker, "_claim", side_effect=claim) as claim_job,
            patch.object(worker, "_execute", side_effect=execute),
            self.assertLogs("review_agent.cli.worker", level="ERROR") as logged,
        ):
            runner = threading.Thread(target=run_worker)
            runner.start()
            stopped_before_drain = stop.wait(timeout=2)
            still_draining = runner.is_alive()
            release.set()
            runner.join(timeout=2)

        self.assertTrue(stopped_before_drain)
        self.assertTrue(still_draining)
        self.assertFalse(runner.is_alive())
        self.assertEqual(claim_job.call_count, 2)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertIn("Review job 1 failed unexpectedly", "\n".join(logged.output))

    def test_stop_keeps_a_blocked_hermes_review_leased_until_it_returns(
        self,
    ) -> None:
        stop = threading.Event()
        runtime = Mock(spec=PostgreSQLRuntime)
        runtime.transaction.return_value = nullcontext(Mock())
        client = self._client()
        worker = ReviewWorker(
            runtime,
            client,
            replace(
                self._policy(),
                heartbeat_interval=timedelta(milliseconds=10),
                lease_duration=timedelta(seconds=1),
            ),
            lease_owner="worker-test",
            stop_event=stop,
        )
        claimed = self._claim(generation=1)
        started = threading.Event()
        release = threading.Event()
        heartbeat_after_stop = threading.Event()
        errors: list[BaseException] = []

        def review(*_args: object, **_kwargs: object) -> None:
            started.set()
            release.wait()
            raise ReviewTurnError("termination probe", retryable=True)

        def heartbeat(*_args: object, **_kwargs: object) -> jobs.ReviewJob:
            if stop.is_set():
                heartbeat_after_stop.set()
            return claimed.job

        client.review.side_effect = review

        def run_worker() -> None:
            try:
                worker.run()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        with (
            patch.object(worker, "_recover_if_due"),
            patch.object(worker, "_claim", return_value=claimed) as claim_job,
            patch.object(jobs, "heartbeat_job", side_effect=heartbeat),
            patch.object(jobs, "get_job", return_value=claimed.job),
            patch.object(
                review_runs,
                "fail_claimed_job_in_transaction",
                return_value=Mock(
                    job=Mock(status=jobs.ReviewJobStatus.QUEUED),
                ),
            ) as fail_job,
            self.assertLogs("review_agent.cli.worker", level="INFO") as logged,
        ):
            runner = threading.Thread(target=run_worker)
            runner.start()
            try:
                self.assertTrue(started.wait(timeout=2))
                stop.set()
                self.assertTrue(heartbeat_after_stop.wait(timeout=2))
                self.assertTrue(runner.is_alive())
                fail_job.assert_not_called()
            finally:
                release.set()
                runner.join(timeout=2)

        self.assertFalse(runner.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(claim_job.call_count, 1)
        fail_job.assert_called_once()
        self.assertIn("draining 1 active review", "\n".join(logged.output))

    def test_stop_before_activation_requeues_without_starting_hermes(self) -> None:
        for once in (False, True):
            with self.subTest(once=once):
                stop = threading.Event()
                connection = Mock()
                runtime = Mock(spec=PostgreSQLRuntime)
                runtime.transaction.return_value = nullcontext(connection)
                client = self._client()
                worker = ReviewWorker(
                    runtime,
                    client,
                    self._policy(),
                    lease_owner="worker-test",
                    stop_event=stop,
                )
                claimed = replace(
                    self._claim(generation=1),
                    job=replace(
                        self._claim(generation=1).job,
                        attempt_count=1,
                        max_attempts=1,
                    ),
                )
                execute = worker._execute

                def stop_before_activation(item: ClaimedReview) -> None:
                    stop.set()
                    execute(item)

                with (
                    patch.object(worker, "_recover_if_due"),
                    patch.object(worker, "_claim", return_value=claimed),
                    patch.object(
                        worker,
                        "_execute",
                        side_effect=stop_before_activation,
                    ),
                    patch.object(jobs, "requeue_unstarted_job") as requeue,
                    self.assertLogs(
                        "review_agent.cli.worker", level="INFO"
                    ) as logged,
                ):
                    worker.run(once=once)

                client.review.assert_not_called()
                requeue.assert_called_once_with(
                    connection,
                    job_id=claimed.job.id,
                    lease_owner="worker-test",
                    lease_generation=claimed.job.lease_generation,
                )
                self.assertIn(
                    "returned review job 17 to the queue without consuming an attempt",
                    "\n".join(logged.output),
                )

    def test_once_does_not_claim_when_already_stopped(self) -> None:
        stop = threading.Event()
        stop.set()
        worker = ReviewWorker(
            Mock(spec=PostgreSQLRuntime),
            self._client(),
            self._policy(),
            lease_owner="worker-test",
            stop_event=stop,
        )

        with patch.object(worker, "_claim") as claim:
            worker.run(once=True)

        claim.assert_not_called()

    def test_once_executes_only_one_review_at_higher_concurrency(self) -> None:
        worker = ReviewWorker(
            Mock(spec=PostgreSQLRuntime),
            self._client(),
            replace(self._policy(), concurrency=4),
            lease_owner="worker-test",
            stop_event=threading.Event(),
        )
        claimed = self._claim(generation=1)

        with (
            patch.object(worker, "_recover_if_due"),
            patch.object(worker, "_claim", return_value=claimed) as claim_job,
            patch.object(worker, "_execute") as execute,
        ):
            worker.run(once=True)

        claim_job.assert_called_once_with()
        execute.assert_called_once_with(claimed)

    def test_worker_does_not_guess_outcome_after_transient_state_read(self) -> None:
        stop = threading.Event()
        runtime = Mock(spec=PostgreSQLRuntime)
        runtime.transaction.side_effect = PostgreSQLUnavailable("temporary outage")
        client = self._client()
        worker = ReviewWorker(
            runtime,
            client,
            self._policy(),
            lease_owner="worker-test",
            stop_event=stop,
        )
        claimed = self._claim(generation=1)
        attempts = 0

        def claim() -> ClaimedReview | None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return claimed
            stop.set()
            return None

        with (
            patch.object(worker, "_recover_if_due"),
            patch.object(worker, "_claim", side_effect=claim),
            patch.object(
                review_runs,
                "fail_claimed_job_in_transaction",
            ) as fail_job,
            self.assertLogs("review_agent.cli.worker", level="WARNING"),
        ):
            worker.run()

        self.assertEqual(attempts, 2)
        client.review.assert_called_once_with(
            claimed, timeout=self._policy().request_timeout
        )
        fail_job.assert_not_called()

    def test_worker_rejects_a_changed_contract_before_hermes(self) -> None:
        runtime = Mock(spec=PostgreSQLRuntime)
        runtime.transaction.return_value = nullcontext(Mock())
        client = self._client()
        worker = ReviewWorker(
            runtime,
            client,
            self._policy(),
            lease_owner="worker-test",
            stop_event=threading.Event(),
        )
        claimed = self._claim(generation=1)
        claimed = ClaimedReview(
            job=claimed.job,
            repository=claimed.repository,
            pr_number=claimed.pr_number,
            resolved_config={"profile": "changed"},
        )

        with patch.object(
            review_runs,
            "fail_claimed_job_in_transaction",
        ) as fail_job:
            worker._execute(claimed)

        client.review.assert_not_called()
        self.assertEqual(
            fail_job.call_args.kwargs["run_failure_code"],
            "review_contract_changed",
        )
        self.assertFalse(fail_job.call_args.kwargs["retryable"])

    def test_worker_returns_unstarted_lease_when_installation_changes_or_is_unreadable(self) -> None:
        claimed = self._claim(generation=2)
        claimed = replace(claimed, job=replace(claimed.job, attempt_count=1))
        for installation in (
            self._contract(),
            review_contract.ReviewContractError("receipt unreadable"),
            PermissionError("skill unreadable"),
            UnicodeDecodeError("utf-8", bytes([255]), 0, 1, "invalid receipt"),
        ):
            with self.subTest(installation=installation):
                runtime = Mock(spec=PostgreSQLRuntime)
                connection = Mock()
                runtime.transaction.return_value = nullcontext(connection)
                client = self._client()
                # The queued review matches disk, but this process cached older instructions.
                client.installed_contract = replace(self._contract(), profile_bundle_sha256="b" * 64)
                stop = threading.Event()
                worker = ReviewWorker(
                    runtime, client, self._policy(), lease_owner="worker-test", stop_event=stop
                )
                with (
                    patch.object(review_contract, "load_installed_contract", side_effect=[installation]),
                    patch.object(jobs, "requeue_unstarted_job") as requeue,
                    self.assertLogs("review_agent.cli.worker", level="CRITICAL"),
                ):
                    worker._execute(claimed)

                self.assertTrue(stop.is_set())
                client.review.assert_not_called()
                requeue.assert_called_once_with(
                    connection, job_id=claimed.job.id,
                    lease_owner="worker-test", lease_generation=2,
                )

    def test_heartbeat_survives_transient_database_failure(self) -> None:
        runtime = Mock(spec=PostgreSQLRuntime)
        runtime.transaction.return_value = nullcontext(Mock())
        worker = ReviewWorker(
            runtime,
            self._client(),
            WorkerPolicy(
                lease_duration=timedelta(seconds=1),
                heartbeat_interval=timedelta(milliseconds=1),
                retry_delay=timedelta(seconds=1),
                poll_interval=timedelta(milliseconds=1),
                request_timeout=timedelta(seconds=2),
                recovery_interval=timedelta(seconds=30),
                recovery_batch_size=10,
                priority_aging_interval=timedelta(minutes=15),
            ),
            lease_owner="worker-test",
            stop_event=threading.Event(),
        )
        job = self._claim(generation=1).job
        lease_lost = threading.Event()

        with (
            patch.object(
                jobs,
                "heartbeat_job",
                side_effect=(
                    PostgreSQLUnavailable("temporary outage"),
                    jobs.ReviewJobLeaseLost(job),
                ),
            ) as heartbeat,
            self.assertLogs("review_agent.cli.worker", level="WARNING"),
        ):
            worker._heartbeat(job, threading.Event(), lease_lost)

        self.assertTrue(lease_lost.is_set())
        self.assertEqual(heartbeat.call_count, 2)

    @staticmethod
    def _policy() -> WorkerPolicy:
        return WorkerPolicy(
            lease_duration=timedelta(seconds=5),
            heartbeat_interval=timedelta(seconds=1),
            retry_delay=timedelta(seconds=1),
            poll_interval=timedelta(milliseconds=1),
            request_timeout=timedelta(seconds=2),
            recovery_interval=timedelta(seconds=30),
            recovery_batch_size=10,
            priority_aging_interval=timedelta(minutes=15),
        )

    @staticmethod
    def _timeout() -> timedelta:
        return timedelta(seconds=2)

    @staticmethod
    def _claim(*, generation: int) -> ClaimedReview:
        now = datetime.now(timezone.utc)
        return ClaimedReview(
            job=jobs.ReviewJob(
                id=17,
                review_run_id=ReviewRunId(23),
                status=jobs.ReviewJobStatus.LEASED,
                priority=0,
                available_at=now,
                attempt_count=generation,
                max_attempts=3,
                lease_owner="worker",
                lease_generation=generation,
                lease_expires_at=now,
                last_heartbeat_at=now,
                failure_code=None,
                created_at=now,
                started_at=now,
                completed_at=None,
            ),
            repository="example/repository",
            pr_number=5,
            resolved_config=review_contract.resolved_config(
                WorkerBoundaryTests._contract()
            ),
        )

    def _client(self) -> Mock:
        return Mock(spec=HermesChatClient, installed_contract=self._contract())

    @staticmethod
    def _contract() -> review_contract.ReviewContract:
        contract = review_contract.ReviewContract(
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

        return review_contract.with_model_route(contract, provider="openai-codex", model="gpt-test", effort="high")


class WorkerEntrypointLoggingTests(unittest.TestCase):
    def test_entrypoints_emit_info_once_after_repeated_initialization(self) -> None:
        for name in ("worker", "publisher"):
            with self.subTest(entrypoint=name):
                result = subprocess.run(
                    [sys.executable, "-c", textwrap.dedent(f"""
                        import logging
                        import sys
                        from unittest.mock import patch
                        sys.path.insert(0, 'src')
                        from review_agent.cli import {name} as module
                        with patch.object(
                            module.ReviewAgentSettings, 'from_environment',
                            side_effect=RuntimeError('stop before configuration'),
                        ):
                            for _ in range(2):
                                try:
                                    module.main(['--once'])
                                except RuntimeError as exc:
                                    assert str(exc) == 'stop before configuration'
                        logging.getLogger('review_agent.cli.{name}').info('lifecycle visible')
                        """)],
                    cwd=PACKAGE_ROOT.parent,
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout,
                    f"INFO review_agent.cli.{name} lifecycle visible\n",
                )
                self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
