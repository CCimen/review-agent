from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import psycopg


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PARENT = ROOT / "src"
sys.path.insert(0, str(PLUGIN_PARENT))

from review_agent.cli import records as memory  # noqa: E402
from review_agent.cli.records import write_private_file  # noqa: E402
from review_agent.domain import input_checks  # noqa: E402
from review_agent.postgres import quality_report, quality_triage  # noqa: E402
from review_agent.postgres.runtime import (  # noqa: E402
    PostgreSQLNotReady,
    PostgreSQLUnavailable,
)


class ReviewAgentMemoryCliTests(unittest.TestCase):
    def test_nonpositive_limit_fails_in_parser_before_resources_are_opened(
        self,
    ) -> None:
        stderr = io.StringIO()
        with (
            patch.object(memory, "_runtime") as runtime,
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            memory.main(["list", "--limit", "0"])

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("usage:", stderr.getvalue())
        with self.assertRaises(json.JSONDecodeError):
            json.loads(stderr.getvalue())
        runtime.assert_not_called()

    def test_run_modes_are_exclusive_before_resources_are_opened(self) -> None:
        stderr = io.StringIO()
        with (
            patch.object(memory, "_runtime") as runtime,
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            memory.main(["runs", "--run-id", "123", "--mark-stalled"])

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("not allowed with argument", stderr.getvalue())
        runtime.assert_not_called()

    def test_high_cost_limits_fail_before_resources_are_opened(self) -> None:
        environment = {
            "REVIEW_AGENT_OPERATOR_PAGE_MAX_ITEMS": "100",
            "REVIEW_AGENT_OPERATOR_EXPORT_MAX_ROWS": "10000",
        }
        commands = (
            ["list", "--limit", "101"],
            [
                "export",
                "--repo",
                "example/repository",
                "--row-limit",
                "10001",
            ],
        )

        for command in commands:
            with self.subTest(command=command):
                stderr = io.StringIO()
                with (
                    patch.dict(os.environ, environment, clear=True),
                    patch.object(memory, "_runtime") as runtime,
                    redirect_stderr(stderr),
                ):
                    exit_code = memory.main(command)

                self.assertEqual(exit_code, os.EX_USAGE)
                runtime.assert_not_called()
                self.assertEqual(
                    json.loads(stderr.getvalue()),
                    {"error": {"code": "invalid_command_input", "retryable": False}},
                )

    def test_database_failure_is_retryable_and_secret_safe(self) -> None:
        secret = "postgresql://operator:private-value@database/reviews"
        stderr = io.StringIO()
        with (
            patch.object(
                memory,
                "_runtime",
                side_effect=PostgreSQLUnavailable(secret),
            ),
            redirect_stderr(stderr),
        ):
            exit_code = memory.main(["list"])

        self.assertEqual(exit_code, os.EX_TEMPFAIL)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {"error": {"code": "database_unavailable", "retryable": True}},
        )

    def test_database_not_ready_is_terminal_and_secret_safe(self) -> None:
        secret = "pending migration contained private-value"
        stderr = io.StringIO()
        with (
            patch.object(memory, "_runtime", side_effect=PostgreSQLNotReady(secret)),
            redirect_stderr(stderr),
        ):
            exit_code = memory.main(["list"])

        self.assertEqual(exit_code, os.EX_CONFIG)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {"error": {"code": "database_not_ready", "retryable": False}},
        )

    def test_transient_database_contention_is_retryable(self) -> None:
        secret = "lock failure contained private-value"
        runtime = Mock()
        stderr = io.StringIO()
        with (
            patch.object(memory, "_runtime", return_value=runtime),
            patch.object(
                memory,
                "_run_live",
                side_effect=psycopg.errors.LockNotAvailable(secret),
            ),
            redirect_stderr(stderr),
        ):
            exit_code = memory.main(["list"])

        self.assertEqual(exit_code, os.EX_TEMPFAIL)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {"error": {"code": "database_busy", "retryable": True}},
        )
        runtime.close.assert_called_once_with()

    def test_operator_rejection_is_terminal_and_secret_safe(self) -> None:
        secret = "operator input contained private-value"
        runtime = Mock()
        stderr = io.StringIO()
        with (
            patch.object(memory, "_runtime", return_value=runtime),
            patch.object(
                memory,
                "_run_live",
                side_effect=input_checks.InputError(secret),
            ),
            redirect_stderr(stderr),
        ):
            exit_code = memory.main(["list"])

        self.assertEqual(exit_code, os.EX_DATAERR)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {"error": {"code": "command_rejected", "retryable": False}},
        )
        runtime.close.assert_called_once_with()

    def test_unexpected_failure_reports_type_without_message_and_closes(self) -> None:
        secret = "unexpected private-value"
        runtime = Mock()
        stderr = io.StringIO()
        with (
            patch.object(memory, "_runtime", return_value=runtime),
            patch.object(memory, "_run_live", side_effect=ValueError(secret)),
            redirect_stderr(stderr),
        ):
            exit_code = memory.main(["list"])

        self.assertEqual(exit_code, os.EX_SOFTWARE)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {
                "error": {
                    "code": "internal_error",
                    "exception_type": "ValueError",
                    "retryable": False,
                }
            },
        )
        runtime.close.assert_called_once_with()

    def test_internal_store_failure_is_not_reported_as_operator_rejection(self) -> None:
        secret = "stored quality invariant contained private-value"
        runtime = Mock()
        stderr = io.StringIO()
        with (
            patch.object(memory, "_runtime", return_value=runtime),
            patch.object(
                memory,
                "_run_live",
                side_effect=quality_report.QualityReportingError(secret),
            ),
            redirect_stderr(stderr),
        ):
            exit_code = memory.main(["quality"])

        self.assertEqual(exit_code, os.EX_SOFTWARE)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {
                "error": {
                    "code": "internal_error",
                    "exception_type": "QualityReportingError",
                    "retryable": False,
                }
            },
        )
        runtime.close.assert_called_once_with()

    def test_triage_input_rejections_are_reported_as_command_rejections(self) -> None:
        secret = "triage input contained private-value"
        command = [
            "triage-feedback",
            "1",
            "--status",
            "insufficient",
            "--actor",
            "github:operator",
            "--reason",
            "The evidence is insufficient.",
        ]
        error_types = (
            quality_triage.QualityFeedbackNotFound,
            quality_triage.QualityFeedbackNotTriageable,
        )
        for error_type in error_types:
            with self.subTest(error_type=error_type.__name__):
                runtime = Mock()
                stderr = io.StringIO()
                with (
                    patch.object(memory, "_runtime", return_value=runtime),
                    patch.object(
                        memory,
                        "_run_live",
                        side_effect=error_type(secret),
                    ),
                    redirect_stderr(stderr),
                ):
                    exit_code = memory.main(command)

                self.assertEqual(exit_code, os.EX_DATAERR)
                self.assertNotIn(secret, stderr.getvalue())
                self.assertEqual(
                    json.loads(stderr.getvalue()),
                    {"error": {"code": "command_rejected", "retryable": False}},
                )
                runtime.close.assert_called_once_with()

    def test_internal_triage_store_failure_remains_internal(self) -> None:
        secret = "triage store invariant contained private-value"
        command = [
            "triage-feedback",
            "1",
            "--status",
            "insufficient",
            "--actor",
            "github:operator",
            "--reason",
            "The evidence is insufficient.",
        ]
        runtime = Mock()
        stderr = io.StringIO()
        with (
            patch.object(memory, "_runtime", return_value=runtime),
            patch.object(
                memory,
                "_run_live",
                side_effect=quality_triage.QualityTriageStoreError(secret),
            ),
            redirect_stderr(stderr),
        ):
            exit_code = memory.main(command)

        self.assertEqual(exit_code, os.EX_SOFTWARE)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {
                "error": {
                    "code": "internal_error",
                    "exception_type": "QualityTriageStoreError",
                    "retryable": False,
                }
            },
        )
        runtime.close.assert_called_once_with()

    def test_runs_modes_that_do_not_page_ignore_the_page_limit(self) -> None:
        environment = {"REVIEW_AGENT_OPERATOR_PAGE_MAX_ITEMS": "10"}
        for command in (["runs", "--stats"], ["runs", "--mark-stalled"]):
            with self.subTest(command=command):
                runtime = Mock()
                with (
                    patch.dict(os.environ, environment, clear=True),
                    patch.object(memory, "_runtime", return_value=runtime),
                    patch.object(memory, "_run_live", return_value=0) as run_live,
                ):
                    exit_code = memory.main(command)

                self.assertEqual(exit_code, 0)
                run_live.assert_called_once()
                runtime.close.assert_called_once_with()

    def test_close_failure_does_not_replace_a_completed_command_receipt(self) -> None:
        secret = "close failure contained private-value"
        runtime = Mock()
        runtime.close.side_effect = RuntimeError(secret)
        stdout = io.StringIO()
        stderr = io.StringIO()

        def completed_command(*_args: object) -> int:
            print('{"status":"complete"}')
            return 0

        with (
            patch.object(memory, "_runtime", return_value=runtime),
            patch.object(memory, "_run_live", side_effect=completed_command),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = memory.main(["list"])

        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(stdout.getvalue()), {"status": "complete"})
        self.assertEqual(stderr.getvalue(), "")
        runtime.close.assert_called_once_with()

    def test_private_writer_uses_0600_and_refuses_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            destination = Path(temp) / "export.json"
            write_private_file(destination, "{}\n")

            mode = stat.S_IMODE(destination.stat().st_mode)
            self.assertEqual(mode, 0o600)

            if hasattr(os, "symlink"):
                target = Path(temp) / "target.json"
                link = Path(temp) / "link.json"
                target.write_text("", encoding="utf-8")
                os.symlink(target, link)
                with self.assertRaisesRegex(ValueError, "symlink"):
                    write_private_file(link, "{}\n")

    def test_run_diagnostics_stay_readable_in_one_512_kib_file_read(self) -> None:
        from datetime import datetime, timezone

        from review_agent.capacity import MAX_REVIEW_PARTS
        from review_agent.domain.review import CoverageState, FailureStatusDelivery, ReviewRunId
        from review_agent.postgres import reporting

        moment = datetime(2026, 10, 15, tzinfo=timezone.utc)
        wide = "\N{GRINNING FACE}"  # four UTF-8 bytes per character
        run = reporting.ReviewRunReport(
            id=ReviewRunId(1), repository="o" * 100 + "/" + "r" * 100, pr_number=1,
            base_sha="b" * 40, head_sha="a" * 40, status="failed", phase="failed",
            findings_count=None, failure_code="f" * 80, failure_detail=wide * 300,
            failure_status_comment_id=None,
            failure_status_delivery_status=FailureStatusDelivery.SUPPRESSED,
            failure_status_delivery_attempt_count=0,
            failure_status_delivery_max_attempts=3,
            failure_status_delivery_failure_code="c" * 80, started_at=moment,
            last_heartbeat_at=moment, completed_at=moment,
        )
        paths = tuple(wide * 500 for _ in range(reporting.RUN_DIAGNOSTIC_PATH_LIMIT))
        report = reporting.RunDiagnostics(
            run=run, purpose="documentation", model_provider="p" * 200,
            model="m" * 200, reasoning_effort="xhigh",
            jobs=tuple(
                reporting.JobDiagnostics(
                    job_id=2**62, part=part, status="failed", attempt_count=10,
                    max_attempts=10, lease_generation=2**62, failure_code="j" * 80,
                    created_at=moment, started_at=moment, completed_at=moment,
                )
                for part in range(MAX_REVIEW_PARTS + 1)
            ),
            attempts=tuple(
                reporting.AttemptDiagnostics(
                    job_id=2**62, part=MAX_REVIEW_PARTS, lease_generation=2**62, started_at=moment,
                    finished_at=moment, provider="p" * 200, prompt_tokens=2**62,
                    completion_tokens=2**62, total_tokens=2**62,
                    failure_code="a" * 80, failure_detail=wide * 300,
                )
                for _ in range(reporting.RUN_DIAGNOSTIC_ATTEMPT_LIMIT)
            ),
            attempts_total=2**62, attempts_truncated=True,
            parts=tuple(
                reporting.PartDiagnostics(part=part, reported_at=moment, findings=2**31, notes=10)
                for part in range(1, MAX_REVIEW_PARTS + 1)
            ),
            usage=reporting.AttemptUsageTotals(2**62, 2**62, 2**62, 2**62, 2**62),
            coverage=reporting.CoverageReport(
                state=CoverageState.INCOMPLETE, coverage_hash="sha256:" + "0" * 64,
                changed_files_reported=2**31, changed_files_registered=2**31,
                registration_complete=False, changed_paths_with_complete_diff=2**31,
                changed_paths_with_source_reads=2**31, supporting_context_paths_read=2**31,
                context_ranges_read=2**31, unavailable_paths=paths, truncated_paths=paths,
            ),
            unavailable_paths_total=2**31, truncated_paths_total=2**31,
        )

        self.assertLess(len(memory._json(report).encode("utf-8")), 512 * 1024)


if __name__ == "__main__":
    unittest.main()
