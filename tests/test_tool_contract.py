from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
from http.client import BadStatusLine
import json
import os
import sys
import unittest
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict
from unittest.mock import Mock, call, patch

from psycopg.errors import LockNotAvailable

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(PACKAGE_ROOT))

import review_agent
from review_agent import capacity
from review_agent.review import (
    contract as review_contract,
    diff_cache,
    runs as review_runs,
    source_initialization as review_source_initialization,
    tool_runtime as review_tool_runtime,
)
from review_agent.tools.catalog import review_tools
from review_agent.tools import (
    deliver as deliver_tool,
    documentation as documentation_tools,
    findings as finding_tools,
    related_code as related_code_tool,
    source as source_tools,
)
from review_agent.hermes import window as hermes_window
from review_agent.domain import (
    repository_decision_context,
    repository_guidance_context,
)
from review_agent.domain.repository_decisions import RepositoryDecision
from review_agent.domain.documentation_review import DocumentationResult, PreviousDocumentationFinding
from review_agent.domain.documentation_scope import DocumentationScope
from review_agent.domain.review import (
    DiffState,
    ReviewPurpose,
    ReviewRunId,
    ReviewStatus,
    classify_review_mode,
    resolve_review_subject,
)
from review_agent.github.source import ReviewFilePage, ReviewPullSource, ReviewSourceBytes
from review_agent.github.gateway import GitHubGatewayRejected, GitHubGatewayRetryable
from review_agent.postgres import jobs, review_runs as postgres_runs
from review_agent.postgres.coverage import (
    FileIndexSummary,
    RunFile,
    RunFileLookup,
    RunFilePage,
)
from review_agent.domain.model_execution import ModelWindow
from review_agent.code_graph.contract import GraphError

TEST_REVIEW_CONTRACT = review_contract.ReviewContract(
    profile="default-standard",
    hermes_image="hermes@test",
    model_provider="openai-codex",
    model="gpt-test",
    reasoning_effort="high",
    plugin_result_max_chars=160_000,
    profile_bundle_sha256="1" * 64,
    managed_config_sha256="2" * 64,
    engine_bundle_sha256="3" * 64,
    sha256="contract",
)


def _snapshot(pull: Mapping[str, object]) -> review_runs.SnapshotResult[Mapping[str, object]]:
    return review_runs.SnapshotResult(
        pull=pull, run=review_runs.ValidatedRun("a" * 40, "b" * 40),
    )


class _Registration(TypedDict):
    toolset: str
    schema: review_tool_runtime.JsonObject
    handler: Callable[..., str]


class _FakeRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, _Registration] = {}

    def register_platform_handler(self, platform: str, factory: object) -> None:
        self.platform_handler = (platform, factory)

    def register_tool(
        self,
        *,
        name: str,
        toolset: str,
        schema: review_tool_runtime.JsonObject,
        handler: Callable[..., str],
    ) -> None:
        if name in self.tools:
            raise AssertionError(f"duplicate tool registration: {name}")
        self.tools[name] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
        }


WINDOW = ModelWindow(
    context_tokens=500_000, result_chars=100_000, turn_chars=200_000, compaction_tokens=400_000
)


class ToolContractTests(unittest.TestCase):
    repository = "example-org/example-repository"
    lease = jobs.WorkerLeaseSession(7, 3)
    session_id = lease.encode()

    def setUp(self) -> None:
        self.enterContext(patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache()))
        # Exercise the lease fence and gateway session using local stores and transport.
        self.connection = Mock()
        self.runtime = Mock()
        self.runtime.transaction.return_value = nullcontext(self.connection)
        for module in (review_tool_runtime, source_tools, documentation_tools, deliver_tool, finding_tools):
            self.enterContext(patch.object(module, "postgres_runtime", return_value=self.runtime))
        self.require_lease = self.enterContext(patch.object(jobs, "require_live_lease"))
        self.require_lease.return_value = Mock(spec_set=jobs.ReviewJob, part=0)
        self.enterContext(patch.dict(os.environ, {
            "REVIEW_AGENT_PROFILE": "default-standard",
            "REVIEW_AGENT_GITHUB_GATEWAY_URL": "http://review-github-gateway:8646",
        }, clear=True))
        self.gateway_factory = self.enterContext(
            patch.object(review_tool_runtime, "ReviewGitHubGatewayClient", autospec=True)
        )
        self.client = self.gateway_factory.return_value
        review_tool_runtime.register_execution_window(7, 3, WINDOW)
        self.addCleanup(review_tool_runtime.release_execution_window, 7, 3)

    def _scope(self, purpose: ReviewPurpose = ReviewPurpose.CODE) -> postgres_runs.ReviewRunScope:
        return postgres_runs.ReviewRunScope(
            run=Mock(spec_set=postgres_runs.ReviewRun, id=41, purpose=purpose, status=ReviewStatus.RUNNING),
            provider_repository_id=1, repository=self.repository, pr_number=1,
            base_sha="a" * 40, head_sha="b" * 40,
            resolved_config=self._live_state().resolved_config,
        )

    def _prepare_documentation_review(self) -> None:
        run = self._scope(ReviewPurpose.DOCUMENTATION).run
        self.enterContext(patch.object(postgres_runs, "get_run", return_value=run))
        self.enterContext(patch.object(
            documentation_tools.documentation_reviews, "get_result",
            return_value=Mock(spec_set=DocumentationResult, scope=Mock(spec=DocumentationScope), frozen=False),
        ))

    def test_begin_keeps_transient_initialization_failure_retryable(self) -> None:
        retry_at = datetime(2026, 10, 7, 18, 0, tzinfo=timezone.utc)
        transient = review_tool_runtime.source_error(
            GitHubGatewayRetryable("github_read_unavailable", retry_at=retry_at)
        )
        lost = jobs.ReviewJobLeaseLost(Mock(spec=jobs.ReviewJob))
        rejected = review_tool_runtime.source_error(GitHubGatewayRejected("review_job_lease_lost"))
        busy = LockNotAvailable()
        self.client.get_review_pull.return_value = ReviewPullSource("example/project", 1, {})
        for failure in (transient, busy, lost, rejected, review_tool_runtime.ToolInputError("invalid snapshot")):
            with (
                self.subTest(failure=type(failure).__name__),
                patch.object(source_tools, "installed_review_contract"),
                patch.object(source_tools, "initialize_review", side_effect=failure),
                patch.object(source_tools, "mark_run_failed") as mark_failed,
            ):
                result = json.loads(
                    source_tools.review_begin({"existing_run_id": 41}, session_id=self.session_id)
                )
            if failure in (transient, busy):
                mark_failed.assert_not_called()
                self.assertTrue(result["retryable"])
                self.assertEqual(result["retry_at"], retry_at.isoformat() if failure is transient else None)
            elif failure in (lost, rejected):
                mark_failed.assert_not_called()
                self.assertIn("stop this review turn", result["error"])
            else:
                self.assertEqual(mark_failed.call_args.kwargs["lease"], self.lease)

    def test_delivery_keeps_transient_snapshot_failure_retryable(self) -> None:
        transient = review_tool_runtime.source_error(GitHubGatewayRetryable("github_read_unavailable"))
        lost = jobs.ReviewJobLeaseLost(Mock(spec=jobs.ReviewJob))
        rejected = review_tool_runtime.source_error(GitHubGatewayRejected("review_job_lease_lost"))
        busy = LockNotAvailable()
        self.client.get_review_pull.return_value = ReviewPullSource("example/project", 1, {"head": {"sha": "a" * 40}})
        for failure in (transient, busy, lost, rejected, review_tool_runtime.ToolInputError("invalid snapshot")):
            with (
                self.subTest(failure=type(failure).__name__),
                patch.object(review_runs, "load_live_run_state", return_value=self._live_state()),
                patch.object(deliver_tool, "review_run_snapshot", side_effect=failure),
                patch.object(deliver_tool, "mark_run_failed") as mark_failed,
                patch.object(deliver_tool.publish, "prepare_review_publication") as prepare,
            ):
                result = json.loads(deliver_tool.review_deliver({"run_id": 41}, session_id=self.session_id))
            prepare.assert_not_called()
            if failure in (transient, busy):
                mark_failed.assert_not_called()
                self.assertTrue(result["retryable"])
            elif failure in (lost, rejected):
                mark_failed.assert_not_called()
                self.assertIn("stop this review turn", result["error"])
            else:
                self.assertEqual(mark_failed.call_args.kwargs["lease"], self.lease)

    def test_documentation_file_preserves_provider_retry_deadline(self) -> None:
        retry_at = datetime(2026, 10, 7, 18, 0, tzinfo=timezone.utc)
        self.client.get_review_file_page.side_effect = GitHubGatewayRetryable(
            "github_read_unavailable", retry_at=retry_at
        )
        self._prepare_documentation_review()
        result = json.loads(documentation_tools.docs_file(
            {"run_id": 41, "path": "README.md"}, session_id=self.session_id,
        ))
        self.assertTrue(result["retryable"])
        self.assertEqual(result["retry_at"], retry_at.isoformat())

    def _java_guidance_result(
        self,
        *,
        changed_path: str,
        java_path: str,
        files: dict[str, RunFile],
        purpose: ReviewPurpose = ReviewPurpose.CODE,
        body: str = "Java guidance body.",
    ) -> tuple[dict[str, object], Mock]:
        def lookup(_connection: object, *, path: str, **_kwargs: object) -> RunFileLookup:
            return RunFileLookup(files.get(path), True)

        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, {})
        with (
            patch.object(source_tools, "installed_review_contract", return_value=TEST_REVIEW_CONTRACT),
            patch.object(postgres_runs, "get_run_scope", return_value=self._scope(purpose)),
            patch.object(review_runs.postgres_coverage, "lookup_run_file", side_effect=lookup),
            patch.object(review_contract, "load_installed_java_guidance", return_value=body) as read,
        ):
            result = json.loads(source_tools.review_java_guidance(
                {"run_id": 41, "changed_path": changed_path, "java_path": java_path},
                session_id=self.session_id,
            ))
        return result, read

    @staticmethod
    def _guidance_file(path: str, *, changed: bool) -> RunFile:
        status = "modified" if changed else "unchanged"
        return RunFile(path, status, "", "general",
                       classify_review_mode(path, status).value,
                       DiffState.UNSEEN, changed)

    def test_java_guidance_loads_for_changed_java_and_configuration_with_observed_java(self) -> None:
        java = "backend/src/main/java/example/Service.java"
        for changed in (java, "backend/pom.xml", "backend/src/main/resources/application.yml"):
            with self.subTest(changed=changed):
                files = {java: self._guidance_file(java, changed=changed == java),
                         changed: self._guidance_file(changed, changed=True)}
                with self.assertLogs("review_agent.tools.source", level="INFO") as logs:
                    result, read = self._java_guidance_result(changed_path=changed, java_path=java, files=files)
                self.assertEqual(result["instructions"], "Java guidance body.")
                self.assertEqual(result["changed_path"], changed)
                self.assertEqual(result["java_path"], java)
                read.assert_called_once()
                self.assertIn("Java guidance returned run_id=41", logs.output[0])
                self.assertNotIn(java, logs.output[0])
                self.assertNotIn("Java guidance body", logs.output[0])

        deleted = "backend/src/main/resources/application.yml"
        result, read = self._java_guidance_result(
            changed_path=deleted, java_path=java,
            files={
                deleted: replace(self._guidance_file(deleted, changed=True),
                                 change_status="removed", review_mode="normal"),
                java: self._guidance_file(java, changed=False),
            },
        )
        self.assertEqual(result["instructions"], "Java guidance body.")
        read.assert_called_once()

    def test_java_guidance_does_not_read_companion_for_irrelevant_or_unobserved_context(self) -> None:
        java = "backend/src/main/java/example/Service.java"
        cases: tuple[tuple[str, str, dict[str, RunFile]], ...] = (
            ("backend/service.py", java, {java: self._guidance_file(java, changed=False)}),
            ("frontend/component.tsx", java, {java: self._guidance_file(java, changed=False)}),
            ("frontend/package.json", java, {java: self._guidance_file(java, changed=False)}),
            ("backend/pom.xml", java, {}),
            ("backend/pom.xml", "backend/service.py", {}),
        )
        for changed, context, extra in cases:
            with self.subTest(changed=changed, context=context):
                files = {changed: self._guidance_file(changed, changed=True), **extra}
                result, read = self._java_guidance_result(changed_path=changed, java_path=context, files=files)
                self.assertIn("error", result)
                self.assertNotIn("instructions", result)
                read.assert_not_called()

    def test_java_guidance_rejects_documentation_reviews_without_reading_companion(self) -> None:
        java = "src/main/java/example/Service.java"
        result, read = self._java_guidance_result(
            changed_path=java, java_path=java,
            files={java: self._guidance_file(java, changed=True)},
            purpose=ReviewPurpose.DOCUMENTATION,
        )
        self.assertIn("error", result)
        read.assert_not_called()

    def test_java_guidance_returns_bounded_failure_without_truncating_instructions(self) -> None:
        java = "src/main/java/example/Service.java"
        with self.assertNoLogs("review_agent.tools.source", level="INFO"):
            result, _ = self._java_guidance_result(
                changed_path=java, java_path=java,
                files={java: self._guidance_file(java, changed=True)},
                body="x" * (capacity.current().result_max_chars + 1),
            )
        self.assertIn("error", result)
        self.assertNotIn("instructions", result)

    def test_documentation_previous_findings_are_paged_as_untrusted_context(self) -> None:
        previous = tuple(PreviousDocumentationFinding(
            local_reference=f"F{index}", fingerprint=f"{index:064x}",
            occurrence_id=index, source_run_id=40, document_path="docs/api.md",
            title="Update the request example", evidence="The old example omits a required field.",
            smallest_fix="Include the required field.", rule_id="documentation.accuracy",
            path="docs/api.md", symbol="", anchor="Request example",
        ) for index in range(1, 13))
        self._prepare_documentation_review()
        with patch.object(documentation_tools.documentation_reviews, "previous_findings", return_value=previous):
            result = json.loads(documentation_tools.docs_scope({
                "run_id": 41, "section": "previous_findings", "page": 2, "limit": 5,
            }, session_id=self.session_id))
            self.assertEqual(result["total"], 12)
            self.assertEqual(result["next_page"], 3)
            self.assertEqual([item["local_reference"] for item in result["items_untrusted"]],
                             ["F6", "F7", "F8", "F9", "F10"])
            self.assertEqual(result["items_untrusted"][0]["anchor"], "Request example")
            rejected = json.loads(documentation_tools.docs_scope({
                "run_id": 41, "section": "previous_findings", "limit": 11,
            }, session_id=self.session_id))
            self.assertIn("limit must be between 1 and 10", rejected["error"])

    @staticmethod
    def _live_state() -> review_runs.LiveRunState:
        return review_runs.LiveRunState(
            run_id=41,
            phase="reviewing",
            started_at="2026-08-24T10:00:00Z",
            file_index=FileIndexSummary(
                changed_files_reported=1,
                changed_files_registered=1,
                registration_complete=True,
                by_domain=(("general", 1),),
                by_review_mode=(("normal", 1),),
                by_change_status=(("modified", 1),),
                by_diff_state=(("unseen", 1),),
                sample_paths=(),
            ),
            resolved_config=resolve_review_subject(
                base_sha="a" * 40,
                head_sha="b" * 40,
                policy_revision="policy-v1",
                resolved_config_schema_version=2,
                resolved_config=review_contract.resolved_config(TEST_REVIEW_CONTRACT),
            ).resolved_config,
        )

    def test_shared_source_initialization_collects_inventory_without_graph_work(self) -> None:
        pull = {
            "state": "open",
            "base": {"sha": "a" * 40},
            "head": {"sha": "b" * 40},
            "changed_files": 2,
        }
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        self.client.get_changed_files_page.return_value = ReviewSourceBytes(
            state="ok", truncated=False, headers={},
            body=json.dumps([{
                "filename": "src/app.py", "status": "modified", "sha": "c" * 40,
                "additions": 1, "deletions": 1, "changes": 2,
                "patch": "@@ -1 +1 @@\n-old\n+new",
            }]).encode(),
        )
        source = review_tool_runtime.GatewaySourceSession(41, self.lease, self.client)
        state = self._live_state()
        incomplete = replace(
            state.file_index,
            changed_files_reported=2,
            registration_complete=False,
        )
        with (
            patch.object(review_runs, "load_live_run_state", return_value=replace(
                state, phase="accepted", file_index=incomplete,
            )),
            patch.object(review_runs, "load_live_snapshot", return_value=_snapshot(pull)) as snapshot,
            patch.object(review_runs, "advance_live_phase") as advance,
            patch.object(review_runs, "register_live_changed_files", return_value=incomplete) as register,
            patch.object(source_tools, "prepare_graph") as graph,
        ):
            result = review_source_initialization.initialize_review(
                source, self.runtime, TEST_REVIEW_CONTRACT
            )

        self.assertEqual(result.phase, "collecting_diff")
        self.assertEqual(result.changed_files_reported, 2)
        self.assertFalse(result.file_index.registration_complete)
        self.assertEqual(result.subject.run_id, 41)
        self.assertEqual([call.kwargs["phase"] for call in snapshot.call_args_list], ["accepted", "fetching_pr"])
        self.assertTrue(all(call.args[0] is self.runtime for call in snapshot.call_args_list))
        self.assertEqual([call.args for call in advance.call_args_list], [
            (self.runtime, result.subject, "fetching_pr"), (self.runtime, result.subject, "collecting_diff"),
        ])
        self.assertEqual(register.call_args.kwargs["files"][0]["path"], "src/app.py")
        self.assertEqual(register.call_args.kwargs["changed_files_reported"], 2)
        graph.assert_not_called()

    def test_begin_reports_changed_file_length_limit_without_disclosing_the_name(self) -> None:
        pull = {"changed_files": 1}
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        name = "private/" + "dir/" * 122 + "a.py "
        self.client.get_changed_files_page.return_value = ReviewSourceBytes(
            state="ok", truncated=False, headers={}, body=json.dumps([{"filename": name}]).encode(),
        )
        state = self._live_state()
        incomplete = replace(state.file_index, registration_complete=False, changed_files_registered=0)
        with (
            patch.object(source_tools, "installed_review_contract", return_value=TEST_REVIEW_CONTRACT),
            patch.object(review_runs, "load_live_run_state", return_value=replace(
                state, phase="fetching_pr", file_index=incomplete,
            )),
            patch.object(review_runs, "load_live_snapshot", return_value=_snapshot(pull)),
            patch.object(source_tools, "mark_run_failed") as failed,
        ):
            result = json.loads(
                source_tools.review_begin({"existing_run_id": 41}, session_id=self.session_id)
            )
        for message in (result["error"], failed.call_args.kwargs["failure_detail"]):
            self.assertIn("1 to 500 characters", message)
            self.assertNotIn("private", message)

    def test_shared_initialization_rejects_contract_drift_before_collecting_sources(self) -> None:
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, {"state": "open"})
        source = review_tool_runtime.GatewaySourceSession(41, self.lease, self.client)
        with (
            patch.object(review_runs, "load_live_run_state", return_value=self._live_state()),
            patch.object(review_runs, "advance_live_phase") as advance,
            self.assertRaises(review_contract.ReviewContractError),
        ):
            review_source_initialization.initialize_review(
                source, self.runtime, replace(TEST_REVIEW_CONTRACT, model="different")
            )
        advance.assert_not_called()
        self.client.get_changed_files_page.assert_not_called()

    def test_source_schemas_accept_only_run_scoped_authority(self) -> None:
        for schema, _ in review_tools(capacity.current()):
            with self.subTest(tool=schema["name"]):
                parameters = schema["parameters"]
                self.assertFalse(parameters["additionalProperties"])
                properties = parameters["properties"]
                self.assertNotIn("repository", properties)
                self.assertNotIn("pr_number", properties)
                self.assertNotIn("head_sha", properties)
                if schema["name"] == "review_agent_begin":
                    self.assertEqual(parameters["required"], ["existing_run_id"])
                else:
                    self.assertIn("run_id", parameters["required"])

    def test_worker_continues_the_exact_run_without_starting_another(self) -> None:
        pull = {
            "state": "open",
            "title": "Continue",
            "base": {
                "sha": "a" * 40,
                "ref": "main",
                "repo": {"id": 1, "full_name": self.repository},
            },
            "head": {
                "sha": "b" * 40,
                "ref": "change",
                "repo": {"id": 1, "full_name": self.repository},
            },
            "changed_files": 1,
        }
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        with (
            patch.object(
                review_runs,
                "load_live_run_state",
                return_value=self._live_state(),
            ),
            patch.object(
                review_runs,
                "load_live_snapshot",
                return_value=_snapshot(pull),
            ),
            patch.object(
                review_runs,
                "load_or_create_live_repository_guidance",
                return_value=repository_guidance_context.not_configured(
                    base_sha="a" * 40,
                ),
            ),
            patch.object(
                review_runs,
                "load_or_create_live_repository_decisions",
                return_value=repository_decision_context.not_configured(
                    base_sha="a" * 40,
                ),
            ),
            patch.object(source_tools, "load_changed_files") as changed,
            patch.object(
                review_contract,
                "load_installed_contract",
                return_value=TEST_REVIEW_CONTRACT,
            ),
        ):
            result = json.loads(
                source_tools.review_begin(
                    {"existing_run_id": 41},
                    session_id=self.session_id,
                )
            )
            with (
                patch.dict(os.environ, {"REVIEW_AGENT_CODE_GRAPH_URL": "http://graph:8647"}),
                patch("review_agent.code_graph.client.urllib.request.build_opener") as opener,
            ):
                opener.return_value.open.side_effect = BadStatusLine("invalid graph response")
                result = json.loads(source_tools.review_begin(
                    {"existing_run_id": 41}, session_id=self.session_id,
                ))
                self.assertEqual(result["code_graph"]["status"], "unavailable")

        self.assertEqual(result["run_id"], 41)
        self.assertEqual(result["phase"], "reviewing")
        self.assertTrue(result["continued"])
        self.assertEqual(
            result["repository_guidance_untrusted"]["status"],
            "not_configured",
        )
        self.assertEqual(
            result["repository_decisions_untrusted"]["status"],
            "not_configured",
        )
        self.assertEqual(
            result["repository_decisions_untrusted"]["decisions"],
            [],
        )
        changed.assert_not_called()

    def test_review_begin_loads_ordered_guidance_once_and_reuses_its_snapshot(self) -> None:
        pull = {
            "state": "open",
            "title": "Continue",
            "base": {
                "sha": "a" * 40,
                "ref": "main",
                "repo": {"id": 1, "full_name": self.repository},
            },
            "head": {
                "sha": "b" * 40,
                "ref": "change",
                "repo": {"id": 1, "full_name": self.repository},
            },
            "changed_files": 1,
        }

        def page(content: str) -> ReviewFilePage:
            lines = content.splitlines()
            return ReviewFilePage(
                state="ok",
                repository=self.repository,
                revision="a" * 40,
                start_line=1,
                total_lines=len(lines),
                content="\n".join(
                    f"{number}: {line}"
                    for number, line in enumerate(lines, start=1)
                ),
                complete_lines=len(lines),
                partial_line=False,
            )

        self.client.get_review_file_page.side_effect = [
            page(
                'version = 1\ncontext = ["context/platform.md", '
                '"context/service.md"]'
            ),
            page("Prefer one clear owner for each lifecycle transition."),
            page("The platform owns authentication."),
            page("This service owns billing reconciliation."),
        ]
        stored: list[repository_guidance_context.RepositoryGuidanceContext] = []

        def load_context(*_args: object, **_kwargs: object):
            if stored:
                return stored[0]
            return repository_guidance_context.pending(base_sha="a" * 40)

        def store_context(
            *_args: object,
            context: repository_guidance_context.RepositoryGuidanceContext,
            **_kwargs: object,
        ) -> repository_guidance_context.RepositoryGuidanceContext:
            stored.append(context)
            return context

        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        with (
            patch.object(
                review_runs,
                "load_live_run_state",
                return_value=self._live_state(),
            ),
            patch.object(
                review_runs,
                "load_live_snapshot",
                return_value=_snapshot(pull),
            ),
            patch.object(postgres_runs, "get_run_scope", return_value=self._scope()),
            patch.object(
                review_runs.postgres_repository_guidance,
                "load_context",
                side_effect=load_context,
            ),
            patch.object(
                review_runs.postgres_repository_guidance,
                "store_context",
                side_effect=store_context,
            ),
            patch.object(
                review_runs,
                "load_or_create_live_repository_decisions",
                return_value=repository_decision_context.not_configured(
                    base_sha="a" * 40,
                ),
            ),
            patch.object(
                review_contract,
                "load_installed_contract",
                return_value=TEST_REVIEW_CONTRACT,
            ),
        ):
            first = json.loads(
                source_tools.review_begin(
                    {"existing_run_id": 41},
                    session_id=self.session_id,
                )
            )
            second = json.loads(
                source_tools.review_begin(
                    {"existing_run_id": 41},
                    session_id=self.session_id,
                )
            )

        first_guidance = first["repository_guidance_untrusted"]
        second_guidance = second["repository_guidance_untrusted"]
        self.assertEqual(first_guidance["status"], "loaded")
        self.assertEqual(first_guidance["base_sha"], "a" * 40)
        self.assertEqual(
            first_guidance["instructions"]["content"],
            "Prefer one clear owner for each lifecycle transition.",
        )
        self.assertEqual(
            [item["path"] for item in first_guidance["context_files"]],
            [
                ".review-agent/context/platform.md",
                ".review-agent/context/service.md",
            ],
        )
        self.assertEqual(
            [item["content"] for item in first_guidance["context_files"]],
            [
                "The platform owns authentication.",
                "This service owns billing reconciliation.",
            ],
        )
        self.assertEqual(
            [
                call.kwargs["path"]
                for call in self.client.get_review_file_page.call_args_list
            ],
            [
                ".review-agent/config.toml",
                ".review-agent/instructions.md",
                ".review-agent/context/platform.md",
                ".review-agent/context/service.md",
            ],
        )
        self.assertEqual(first_guidance, second_guidance)
        self.assertEqual(self.client.get_review_file_page.call_count, 4)
        self.assertEqual(len(stored), 1)

    def test_split_overviews_keep_gap_counts_but_only_the_final_shows_global_examples(self) -> None:
        pull = {
            "state": "open",
            "title": "Continue",
            "base": {
                "sha": "a" * 40,
                "ref": "main",
                "repo": {"id": 1, "full_name": self.repository},
            },
            "head": {
                "sha": "b" * 40,
                "ref": "change",
                "repo": {"id": 1, "full_name": self.repository},
            },
            "changed_files": 120,
        }
        decisions = tuple(
            RepositoryDecision(
                id=f"ADR-{number:04d}",
                adr_path=f".review-agent/decisions/ADR-{number:04d}.md",
                applies_to=("src/**",),
                title="T" * 300,
                status="accepted",
                invariant="I" * 500,
                on_change=tuple("C" * 300 for _ in range(10)),
                evidence=None,
                origin_pr=None,
                supersedes=None,
                invariant_line=5,
                matched_path_count=1,
                metadata_hash="sha256:" + (f"{number:x}" * 64)[:64],
            )
            for number in range(10)
        )
        stored = repository_decision_context.loaded(
            base_sha="a" * 40,
            index_hash="sha256:" + ("f" * 64),
            decisions=decisions,
        )
        paths = tuple(
            RunFile(f'src/{i:02}/' + 'a"' * 220, "renamed", f"old/{i}.py",
                    "backend", "normal", DiffState.UNSEEN, True)
            for i in range(40)
        )
        state = self._live_state()
        index = replace(
            state.file_index, changed_files_reported=120, changed_files_registered=120,
            by_diff_state=(("complete", 70), ("unseen", 50)), sample_paths=paths,
        )
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        with (
            patch.object(
                source_tools.review_parts, "begin_part",
                return_value=source_tools.review_parts.PartBriefing(
                    part=2, parts=2, assigned_files=60, earlier=(),
                ),
            ),
            patch.object(
                review_runs,
                "load_live_run_state",
                return_value=replace(state, parts=2, file_index=index),
            ),
            patch.object(review_runs, "load_live_snapshot", return_value=_snapshot(pull)),
            patch.object(
                review_runs,
                "load_or_create_live_repository_guidance",
                return_value=repository_guidance_context.not_configured(
                    base_sha="a" * 40,
                ),
            ),
            patch.object(
                review_runs,
                "load_or_create_live_repository_decisions",
                return_value=stored,
            ),
            patch.object(
                review_contract,
                "load_installed_contract",
                return_value=TEST_REVIEW_CONTRACT,
            ),
        ):
            review_tool_runtime.register_execution_window(
                7, 3, replace(WINDOW, result_chars=7_000, turn_chars=7_000),
            )
            self.require_lease.return_value.part = 2
            part = json.loads(source_tools.review_begin(
                {"existing_run_id": 41}, session_id=self.session_id,
            ))
            self.require_lease.return_value.part = 0
            payload = source_tools.review_begin(
                {"existing_run_id": 41}, session_id=self.session_id,
            )
        self.assertLessEqual(len(payload), 7_000)
        result = json.loads(payload)
        self.assertEqual(part["review_part"]["changed_files"], 60)
        self.assertEqual(part["file_index"], dict(result["file_index"], sample_paths=[]))
        self.assertEqual(result["review_parts"]["count"], 2)
        self.assertEqual(result["file_index"]["by_diff_state"], {"complete": 70, "unseen": 50})
        sample = result["file_index"]["sample_paths"]
        self.assertTrue(0 < len(sample) < len(paths))
        self.assertEqual([r["path"] for r in sample], [p.path for p in paths[:len(sample)]])

        self.assertEqual(result["run_id"], 41)
        self.assertEqual(result["repository_decisions_untrusted"]["status"], "unavailable")
        self.assertEqual(
            result["repository_decisions_untrusted"]["failure_code"],
            "decision_context_result_budget",
        )
        self.assertEqual(result["repository_decisions_untrusted"]["decisions"], [])

    def test_pr_files_returns_the_persisted_run_inventory(self) -> None:
        pull = {
            "base": {"sha": "a" * 40},
            "head": {"sha": "b" * 40},
        }
        page = RunFilePage(
            run_id=ReviewRunId(41),
            repository=self.repository,
            pr_number=1,
            limit=100,
            next_cursor=None,
            total_matching=1,
            items=(
                RunFile(
                    path="src/app.py",
                    change_status="modified",
                    previous_path="",
                    domain="backend",
                    review_mode="normal",
                    diff_state=review_runs.DiffState.UNSEEN,
                    is_changed_path=True,
                ),
            ),
        )
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        with patch.object(review_runs, "load_live_changed_file_page", return_value=page) as load_page:
            result = json.loads(
                source_tools.pr_files(
                    {"run_id": 41, "changed_only": False, "cursor": "a.py "}, session_id=self.session_id,
                )
            )
            rejected = json.loads(
                source_tools.pr_files(
                    {"run_id": 41, "diff_state": "skimmed"}, session_id=self.session_id,
                )
            )

        self.assertEqual(result["total_matching"], 1)
        self.assertEqual(result["items"][0]["path"], "src/app.py")
        self.assertIn("diff_state must be", rejected["error"])
        self.assertEqual(load_page.call_count, 1)
        self.assertEqual(load_page.call_args.kwargs["cursor"], "a.py ")

    def test_diff_pages_carry_exact_exposure_from_both_sources(self) -> None:
        patch_text = "@@ -0,0 +1 @@\n+" + "å" * 4000 + "\n"
        text = (
            "diff --git a/big.py b/big.py\n--- /dev/null\n+++ b/big.py\n" + patch_text
        )
        pull = {"changed_files": 1, "base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        self.client.get_changed_files_page.return_value = ReviewSourceBytes(
            "ok", json.dumps([{"filename": "big.py", "status": "added", "patch": patch_text}]).encode(),
            False, {},
        )
        for state, expected_source in (("ok", "rendered"), ("diff_unavailable", "per_file_patch")):
            self.client.get_review_diff.return_value = ReviewSourceBytes(state, text.encode(), False, {})
            with (
                self.subTest(state=state),
                patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache()),
                patch.object(
                    source_tools, "review_run_snapshot", return_value=pull
                ),
                patch.object(
                    review_runs, "record_live_diff_result"
                ) as record,
            ):
                result = json.loads(
                    source_tools.pr_diff(
                        {
                            "run_id": 41,
                            "path": "big.py",
                            "max_chars": 1000,
                            "start_char": 1000,
                        }, session_id=self.session_id,
                    )
                )
            self.assertEqual(result["diff_source"], expected_source)
            self.assertEqual(result["diff"], text[1000:2000])
            self.assertEqual(result["next_start_char"], 2000)
            self.assertTrue(result["truncated"])
            record.assert_called_once()
            exposure = record.call_args.args[2]
            self.assertEqual(exposure.page.path, "big.py")
            self.assertEqual(exposure.page.start_char, 1000)
            self.assertEqual(exposure.page.end_char, 2000)
            self.assertEqual(exposure.page.total_chars, len(text))
            self.assertEqual(exposure.page.content_sha256, hashlib.sha256(text.encode("utf-8")).hexdigest())

    def test_terminal_per_file_handoff_records_only_registered_paths(self) -> None:
        pull = {"changed_files": 1, "base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}
        self.client.get_review_diff.return_value = ReviewSourceBytes("diff_unavailable", b"", False, {})
        registered = RunFile(
            path="missing.py",
            change_status="modified",
            previous_path="",
            domain="general",
            review_mode="normal",
            diff_state=review_runs.DiffState.UNSEEN,
            is_changed_path=True,
        )
        cases = (
            ("complete", None, (), "not_in_changed_files"),
            ("complete", registered, ("missing.py",), "not_in_changed_files"),
            ("incomplete", registered, (), "not_in_changed_index"),
        )
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        for index_state, item, expected, path_state in cases:
            files = b'[{"filename":"other.py","status":"modified"}]' if index_state == "complete" else b"[]"
            self.client.get_changed_files_page.return_value = ReviewSourceBytes("ok", files, False, {})
            with (
                self.subTest(index_state=index_state, registered=item is not None),
                patch.object(diff_cache, "snapshots", diff_cache.ReviewDiffCache()),
                patch.object(source_tools, "review_run_snapshot", return_value=pull),
                patch.object(
                    review_runs,
                    "lookup_live_run_file",
                    return_value=RunFileLookup(
                        item=item,
                        registration_complete=True,
                    ),
                ),
                patch.object(
                    review_runs, "record_live_diff_result"
                ) as record,
            ):
                result = json.loads(
                    source_tools.pr_diff({"run_id": 41, "path": "missing.py"}, session_id=self.session_id)
                )

            exposure = record.call_args.args[2]
            self.assertEqual(exposure.unavailable_paths, expected)
            self.assertEqual(result["changed_file_index_state"], index_state)
            self.assertEqual(result["path_state"], path_state)
            self.assertEqual(result["unavailable_paths"], list(expected))
            self.assertTrue(result["terminal"])

    def test_pr_file_reads_a_renamed_base_file_at_its_previous_path(self) -> None:
        pull = {
            "base": {"sha": "a" * 40},
            "head": {"sha": "b" * 40},
        }
        self.client.get_review_file_page.return_value = ReviewFilePage(
            state="ok",
            repository=self.repository,
            revision="a" * 40,
            start_line=1,
            total_lines=1,
            content="1: previous content",
            complete_lines=1,
            partial_line=False,
        )
        run_file = RunFileLookup(
            item=RunFile("src/new.py", "renamed", "src/old.py", "backend", "normal", DiffState.UNSEEN, True),
            registration_complete=True,
        )
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        with (
            patch.object(
                review_runs,
                "load_live_file_context",
                return_value=(_snapshot(pull), run_file),
            ),
            patch.object(
                review_runs, "record_live_source_read"
            ) as record,
        ):
            args = {"run_id": 41, "path": "src/new.py", "side": "base"}
            result = json.loads(source_tools.pr_file(args, session_id=self.session_id))
            # On a small window the page is read within the session's result
            # limit even when every character must be JSON-escaped.
            small_window = ModelWindow(
                context_tokens=128_000, result_chars=76_800, turn_chars=153_600, compaction_tokens=102_400,
            )
            small = capacity.for_window(small_window)
            escaped = "1: " + "\x1b" * (small.text_page_max_chars - 3)
            self.client.get_review_file_page.return_value = replace(
                self.client.get_review_file_page.return_value,
                content=escaped,
                complete_lines=0,
                partial_line=True,
            )
            review_tool_runtime.register_execution_window(7, 3, small_window)
            partial = source_tools.pr_file(args, session_id=self.session_id)
            # A page the session's result budget cannot carry is refused unrecorded.
            review_tool_runtime.register_execution_window(7, 3, replace(small_window, result_chars=8_000))
            rejected = json.loads(source_tools.pr_file(args, session_id=self.session_id))

        self.assertEqual(result["content"], "1: previous content")
        self.assertEqual(self.client.get_review_file_page.call_args.kwargs["path"], "src/old.py")
        self.assertEqual(
            self.client.get_review_file_page.call_args_list[1].kwargs["max_chars"],
            small.text_page_max_chars,
        )
        self.assertLessEqual(len(partial), small.result_max_chars)
        self.assertEqual(json.loads(partial)["content"], escaped)
        self.assertIn("request a smaller page", rejected["error"])
        # The first page and the partial line are recorded; the refused page is not.
        self.assertEqual(record.call_count, 2)
        self.assertEqual(record.call_args_list[1].kwargs["line_count"], 0)

    def test_pr_file_rejects_a_gateway_page_for_another_revision(self) -> None:
        pull = {
            "base": {"sha": "a" * 40},
            "head": {"sha": "b" * 40},
        }
        self.client.get_review_file_page.return_value = ReviewFilePage(
            state="ok",
            repository=self.repository,
            revision="c" * 40,
            start_line=1,
            total_lines=1,
            content="1: wrong revision",
            complete_lines=1,
            partial_line=False,
        )
        run_file = RunFileLookup(item=None, registration_complete=True)
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 1, pull)
        with (
            patch.object(
                review_runs,
                "load_live_file_context",
                return_value=(_snapshot(pull), run_file),
            ),
            patch.object(review_runs, "record_live_source_read") as record,
        ):
            result = json.loads(
                source_tools.pr_file(
                    {"run_id": 41, "path": "src/app.py", "side": "head"}, session_id=self.session_id,
                )
            )

        self.assertEqual(
            result["error"], "GitHub gateway returned a different review subject"
        )
        record.assert_not_called()

    def test_missing_worker_session_fails_before_source_or_database_work(self) -> None:
        with (
            patch.object(source_tools, "gateway_source_session") as source,
            patch.object(review_tool_runtime, "postgres_runtime") as runtime,
        ):
            result = json.loads(
                source_tools.review_begin({"existing_run_id": 41})
            )

        self.assertEqual(
            result["error"],
            "a live review worker lease is required; stop this review turn",
        )
        source.assert_not_called()
        runtime.assert_not_called()

    def test_graph_context_matches_repository_and_commit_and_fails_without_blocking_source_work(self) -> None:
        pull = {"head": {"sha": "a" * 40, "repo": {"id": 91}}}
        response = {"status": "ready", "repository_id": 91, "head_sha": "a" * 40,
                    "results": [{"path": "validation.py", "line_start": 3, "line_end": 8}]}
        args = {"run_id": 41, "pattern": "callers_of", "target": "validate_default"}
        self.client.get_review_pull.return_value = ReviewPullSource("example/project", 12, pull)
        with (
            patch.dict(os.environ, {"REVIEW_AGENT_CODE_GRAPH_URL": "http://graph:8647"}),
            patch.object(related_code_tool, "review_run_snapshot", return_value=pull) as snapshot,
            patch.object(related_code_tool, "request_graph", return_value=response) as graph,
        ):
            with self.assertLogs("review_agent.tools.related_code", level="INFO") as logs:
                result = json.loads(related_code_tool.related_code(args, session_id=self.session_id))
            self.assertEqual(
                logs.output,
                ["INFO:review_agent.tools.related_code:Code graph query run_id=41 "
                 "pattern=callers_of status=ready results=1"],
            )
            self.assertEqual(result["results"], response["results"])
            self.assertEqual(result["context_trust"], "untrusted")
            self.assertEqual(snapshot.call_count, 2)
            for mismatch in ({**response, "repository_id": 92}, {**response, "head_sha": "b" * 40}):
                graph.return_value = mismatch
                result = json.loads(related_code_tool.related_code(args, session_id=self.session_id))
                self.assertEqual(result["status"], "unavailable")
                self.assertNotIn("results", result)
            graph.side_effect = GraphError("service unavailable")
            with self.assertLogs("review_agent.tools.related_code", level="INFO") as logs:
                result = json.loads(related_code_tool.related_code(args, session_id=self.session_id))
            self.assertIn("run_id=41 status=unavailable results=0", logs.output[0])
            self.assertEqual(result["status"], "unavailable")
            self.assertNotIn("error", result)

    def test_every_model_handler_requires_a_worker_lease(self) -> None:
        next_session = jobs.WorkerLeaseSession(7, 4).encode()
        for schema, handler in review_tools(capacity.current()):
            with self.subTest(tool=schema["name"]):
                field = "existing_run_id" if schema["name"] == "review_agent_begin" else "run_id"
                args = {field: 41}
                result = json.loads(handler(args))
                self.assertEqual(
                    result["error"],
                    "a live review worker lease is required; stop this review turn",
                )
                self.require_lease.side_effect = jobs.ReviewJobLeaseLost(Mock(spec=jobs.ReviewJob))
                lost = json.loads(handler(args, session_id=self.session_id))
                self.assertIn("lease is no longer current", lost["error"])
                self.require_lease.assert_called_with(
                    self.connection, job_id=7, review_run_id=41, lease_generation=3,
                )

                self.require_lease.side_effect = None
                unadmitted = json.loads(handler(args, session_id=next_session))
                self.assertIn("execution was not admitted", unadmitted["error"])
                self.require_lease.assert_called_with(
                    self.connection, job_id=7, review_run_id=41, lease_generation=4,
                )
        self.gateway_factory.assert_not_called()

    def test_memory_record_rejects_oversized_batches_before_loading_files(self) -> None:
        pull = {"state": "open", "head": {"sha": "b" * 40}, "changed_files": 3001}
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 7, pull)
        with (
            patch.object(finding_tools, "review_run_snapshot", return_value=pull) as snapshot,
            patch.object(review_runs, "reopen_live_finding_collection") as reopen,
        ):
            result = json.loads(finding_tools.record_review_findings(
                {"run_id": 41, "findings": [{"path": "flags.py"}] * 201}, session_id=self.session_id,
            ))
        snapshot.assert_called_once()
        reopen.assert_not_called()
        self.assertEqual(
            self.client.mock_calls,
            [call.get_review_pull(run_id=41, job_id=7, lease_generation=3)],
        )
        self.assertEqual(result["error"], "findings exceeds operational safety limit of 200")

    def test_memory_record_keeps_only_suggestion_patches_and_hides_machine_metadata(self) -> None:
        hunk = "@@ -1 +1 @@\n-safe = None\n+safe = False"
        self.client.get_changed_files_page.return_value = ReviewSourceBytes(
            state="ok", truncated=False, headers={},
            body=json.dumps([
                {"filename": "unrelated.py", "sha": "e" * 40, "patch": "@@ -1 +1 @@\n-x\n+y"},
                {"filename": "other.py", "sha": "c" * 40, "patch": "@@ -1 +1 @@\n-a\n+b"},
                {"filename": "flags.py", "sha": "d" * 40, "patch": hunk},
            ]).encode(),
        )
        suggestion = {
            "start_line": 1, "end_line": 1,
            "expected_text": "safe = False", "replacement_text": "safe = True",
        }
        pull = {"state": "open", "head": {"sha": "b" * 40}}
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 7, pull)
        with (
            patch.object(review_runs, "reopen_live_finding_collection"),
            patch.object(
                finding_tools,
                "review_run_snapshot",
                return_value=pull,
            ),
            patch.object(
                finding_tools.review_parts, "unread_reports", return_value=()
            ),
            patch.object(
                finding_tools.review_findings,
                "record_live_findings",
                return_value=finding_tools.review_findings.LiveFindingRecordResult(items=(), suggestions_recorded=0),
            ) as record,
        ):
            result = json.loads(
                finding_tools.record_review_findings(
                    {"run_id": 41, "findings": [
                        {"path": "other.py"},
                        {"path": "flags.py", "suggestion": suggestion},
                    ]}, session_id=self.session_id,
                )
            )

        contexts = {item.path: item for item in record.call_args.kwargs["changed_files"]}
        self.assertEqual(set(contexts), {"flags.py", "other.py"})
        self.assertEqual(contexts["flags.py"].patch, hunk)
        self.assertEqual(contexts["other.py"].context_hash, "c" * 40)
        self.assertIsNone(contexts["other.py"].patch)
        self.assertIn("only in hidden review metadata", result["instruction"])
        self.assertIn("do not put fingerprints in the visible review body", result["instruction"])

    def test_delivery_retries_a_recoverable_changed_path_coverage_gap(self) -> None:
        key = diff_cache.DiffSnapshotKey(self.repository, 7, 41, None, None, "a" * 40, "b" * 40, 3001)
        diff_cache.snapshots.put(key, "patches", diff_cache.DiffSnapshot(None))
        pull = {"state": "open", "head": {"sha": "b" * 40}}
        state = self._live_state()
        index = replace(
            state.file_index, changed_files_reported=2, changed_files_registered=2,
            by_diff_state=(("unseen", 1), ("complete", 1)),
        )
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 7, pull)
        with (
            patch.object(
                review_runs,
                "load_live_run_state",
                return_value=replace(state, file_index=index),
            ),
            patch.object(
                deliver_tool,
                "review_run_snapshot",
                return_value=pull,
            ),
            patch.object(
                deliver_tool.publish,
                "prepare_review_publication",
            ) as prepare,
        ):
            result = json.loads(
                deliver_tool.review_deliver({"run_id": 41}, session_id=self.session_id)
            )

        self.assertEqual(result["stage"], "validation_failed")
        self.assertTrue(result["retryable"])
        self.assertEqual(result["changed_paths_registered"], 2)
        self.assertEqual(result["changed_paths_with_complete_diff"], 1)
        self.assertEqual(result["changed_paths_unseen"], 1)
        self.assertIsNotNone(diff_cache.snapshots.get(key, "patches"))
        self.assertIn("diff_state unseen", result["next_action"])
        self.assertIn("review_agent_pr_files", result["next_action"])
        self.assertIn("review_agent_pr_diff", result["next_action"])
        prepare.assert_not_called()

    def test_delivery_publishes_after_one_coverage_recovery_attempt(self) -> None:
        key = diff_cache.DiffSnapshotKey(self.repository, 7, 41, None, None, "a" * 40, "b" * 40, 3001)
        diff_cache.snapshots.put(key, "patches", diff_cache.DiffSnapshot(None))
        pull = {"state": "open", "head": {"sha": "b" * 40}}
        prepared = deliver_tool.publish.PreparedPublication(
            publication_id=81,
            findings_count=0,
            suggestions_count=0,
            resolved_count=0,
            ignored_previous_verdicts=(),
        )
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 7, pull)
        with (
            patch.object(
                review_runs,
                "load_live_run_state",
                return_value=replace(self._live_state(), phase="rendering"),
            ),
            patch.object(
                deliver_tool,
                "review_run_snapshot",
                return_value=pull,
            ),
            patch.object(
                deliver_tool.publish,
                "prepare_review_publication",
                return_value=prepared,
            ) as prepare,
        ):
            result = json.loads(
                deliver_tool.review_deliver({"run_id": 41}, session_id=self.session_id)
            )

        self.assertEqual(result["stage"], "queued_for_publication")
        self.assertEqual(result["publication_id"], 81)
        self.assertIsNone(diff_cache.snapshots.get(key, "patches"))
        prepare.assert_called_once()
        self.assertEqual(prepare.call_args.kwargs["review_job_id"], 7)
        self.assertEqual(prepare.call_args.kwargs["review_lease_generation"], 3)

    def test_malformed_worker_session_fails_before_source_or_database_work(self) -> None:
        with (
            patch.object(source_tools, "gateway_source_session") as source,
            patch.object(review_tool_runtime, "postgres_runtime") as runtime,
        ):
            result = json.loads(
                source_tools.review_begin(
                    {"existing_run_id": 41},
                    session_id="review-agent-job-invalid",
                )
            )

        self.assertIn("worker session identity is malformed", result["error"])
        source.assert_not_called()
        runtime.assert_not_called()

    def test_worker_fence_fails_closed_on_unexpected_runtime_error(self) -> None:
        runtime = Mock()
        runtime.transaction.side_effect = RuntimeError("internal detail")
        with (
            patch.object(review_tool_runtime, "postgres_runtime", return_value=runtime),
            patch.object(source_tools, "gateway_source_session") as source,
            self.assertLogs("review_agent.review.tool_runtime", level="ERROR"),
        ):
            result = json.loads(
                source_tools.review_begin(
                    {"existing_run_id": 41},
                    session_id=self.session_id,
                )
            )

        self.assertEqual(
            result["error"],
            "worker lease could not be verified; stop this review turn",
        )
        source.assert_not_called()

    def test_delivery_preserves_primary_error_when_failure_state_write_fails(
        self,
    ) -> None:
        pull = {"state": "open", "head": {"sha": "b" * 40}}
        secret_detail = "postgresql://operator:secret@example.test/reviews"
        self.client.get_review_pull.return_value = ReviewPullSource(self.repository, 7, pull)
        with (
            patch.object(
                review_runs,
                "load_live_run_state",
                return_value=self._live_state(),
            ),
            patch.object(
                deliver_tool,
                "review_run_snapshot",
                side_effect=review_tool_runtime.ToolInputError(
                    "primary review failure"
                ),
            ),
            patch.object(
                review_tool_runtime.review_runs,
                "fail_live_run",
                side_effect=RuntimeError(secret_detail),
            ),
            self.assertLogs(
                "review_agent.review.tool_runtime",
                level="ERROR",
            ) as logged,
        ):
            result = json.loads(
                deliver_tool.review_deliver({"run_id": 41}, session_id=self.session_id)
            )

        self.assertEqual(result["error"], "primary review failure")
        rendered_logs = "\n".join(logged.output)
        self.assertIn("run_id=41", rendered_logs)
        self.assertIn("failure_code=review_deliver_error", rendered_logs)
        self.assertNotIn(secret_detail, rendered_logs)

    def test_plugin_manifest_and_registered_handlers_have_one_owner(self) -> None:
        registry = _FakeRegistry()
        # Registration installs process-wide limits; restore the module default.
        default = capacity.DEFAULT_RESULT_MAX_CHARS
        self.addCleanup(
            capacity.configure,
            result_max_chars=default,
            result_chars=default,
            turn_chars=default,
        )
        with patch.object(
            review_contract,
            "load_installed_contract",
            side_effect=[
                replace(TEST_REVIEW_CONTRACT, plugin_result_max_chars=120_000),
                replace(TEST_REVIEW_CONTRACT, plugin_result_max_chars=20_000),
            ],
        ), patch.object(hermes_window, "default_budget", return_value=(100_000, 200_000)):
            review_agent.register(registry)
            # A second registration must not overwrite the first diff schema.
            smaller = _FakeRegistry()
            review_agent.register(smaller)

        manifest = (PACKAGE_ROOT / "review_agent" / "plugin.yaml").read_text(
            encoding="utf-8"
        )
        declared_block = manifest.partition("provides_tools:")[2].partition(
            "requires_env:"
        )[0]
        declared = {
            line.strip().removeprefix("- ").strip()
            for line in declared_block.splitlines()
            if line.strip().startswith("- ")
        }
        self.assertEqual(registry.platform_handler[0], "api_server")
        self.assertTrue(callable(registry.platform_handler[1]))
        self.assertEqual(set(registry.tools), declared)
        bindings = {schema["name"]: handler for schema, handler in review_tools(capacity.current())}
        self.assertEqual({name: tool["handler"] for name, tool in registry.tools.items()}, bindings)
        self.assertIs(registry.tools["review_agent_pr_diff"]["handler"], source_tools.pr_diff)
        self.assertIs(registry.tools["review_agent_pr_files"]["handler"], source_tools.pr_files)
        for name, registration in registry.tools.items():
            self.assertEqual(registration["toolset"], "review_agent")
            schema = registration["schema"]
            self.assertIsInstance(schema, dict)
            self.assertEqual(schema["name"], name)
            self.assertTrue(callable(registration["handler"]))
            if name == "review_agent_pr_diff":
                limit = schema["parameters"]["properties"]["max_chars"]
                self.assertEqual(limit["maximum"], 24_000)
                self.assertNotIn("default", limit)
                other = smaller.tools[name]["schema"]
                self.assertIsInstance(other, dict)
                self.assertEqual(other["parameters"]["properties"]["max_chars"]["maximum"], 4_000)


if __name__ == "__main__":
    unittest.main()
