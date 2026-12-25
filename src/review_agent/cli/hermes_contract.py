"""Verify the pinned Hermes adapter contracts in an offline image check."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch


HERMES_ROOT = Path("/opt/hermes")


def _source(relative_path: str) -> str:
    path = HERMES_ROOT / relative_path
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"Hermes contract source is unavailable: {path}") from exc


def _require(source: str, fragment: str, contract: str) -> None:
    if fragment not in source:
        raise SystemExit(f"Pinned Hermes contract changed: {contract}")


def _check_compression() -> None:
    runtime = {
        "model": "image-check",
        "provider": "openai-codex",
        "base_url": "https://example.invalid",
        "api_key": "synthetic-image-check",
        "api_mode": "codex_responses",
    }
    context = import_module("agent.context_compressor")
    compressor = context.ContextCompressor(**runtime, config_context_length=128_000)
    choice = SimpleNamespace(message=SimpleNamespace(content="summary"), finish_reason="stop")
    response = SimpleNamespace(choices=[choice])
    with (
        patch.object(context, "call_llm", return_value=response) as full,
        patch("agent.auxiliary_client.call_llm", return_value=response) as micro,
    ):
        compressor._call_summary_llm([{"role": "user", "content": "test"}], time.monotonic())
        compressor._micro_summarize_one("test")
    for mode, call in (("full", full), ("micro", micro)):
        call.assert_called_once()
        if call.call_args.kwargs.get("main_runtime") != runtime:
            raise SystemExit(f"Hermes {mode} compression lost the selected runtime")


def _check_dispatch() -> None:
    calls = import_module("tools.calls")
    registry = import_module("tools.registry").ToolRegistry()
    handler = Mock(return_value='{"ok":true}')
    name = "review_agent_contract_probe"
    registry.register(name, "review", {"name": name}, handler)
    with patch.object(calls, "registry", registry):
        calls.handle_function_call(
            name, {}, task_id="job", session_id="session", conversation_id="root", user_task="task",
            skip_pre_tool_call_hook=True,
            skip_tool_request_middleware=True,
            skip_tool_execution_middleware=True,
        )
    handler.assert_called_once_with(
        {}, task_id="job", session_id="session", conversation_id="root", user_task="task"
    )


def main() -> int:
    routes = _source("gateway/platforms/api_server_openai_routes.py")
    api_server = _source("gateway/platforms/api_server.py")
    tool_executor = _source("agent/tool_executor.py")
    system_prompt = _source("agent/system_prompt.py")

    _require(
        routes,
        'provided_session_id = request.headers.get("X-Hermes-Session-Id", "").strip()',
        "chat requests must read the trusted session header",
    )
    _require(routes, "session_id = provided_session_id", "chat must use the supplied session")
    _require(
        api_server,
        '"session_id": session_id,',
        "the API server must construct the agent with that session id",
    )
    _require(
        tool_executor,
        'session_id=agent.session_id or "",',
        "tool execution must forward the agent session id",
    )
    _require(
        system_prompt,
        "wants_soul = agent.load_soul_identity or not agent.skip_context_files",
        "the API agent must retain native SOUL loading",
    )
    _require(
        system_prompt,
        "_pb.build_context_files_prompt(",
        "the API agent must retain native AGENTS context loading",
    )
    _check_compression()
    _check_dispatch()
    print("Pinned Hermes worker contracts verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
