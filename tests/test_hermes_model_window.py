"""Offline model-window contract checks executed inside the pinned Hermes image."""

import importlib.util
import unittest
from unittest.mock import patch

CONFIG = {"compression": {"threshold": 0.8}}


@unittest.skipUnless(importlib.util.find_spec("hermes_cli"), "requires Hermes")
class HermesModelWindowTests(unittest.TestCase):
    def resolve(self, provider: str, model: str, context_tokens: int):
        from review_agent.hermes import window as hermes_window

        runtime = {
            "provider": provider,
            "base_url": "https://chatgpt.com/backend-api/codex",
            "api_key": "",
        }
        # Autospec keeps Hermes' real signatures, so an incompatible call fails.
        with (
            patch(
                "hermes_cli.runtime_provider.resolve_runtime_provider",
                autospec=True,
                return_value=runtime,
            ) as resolve_runtime,
            patch(
                "agent.context_compressor.get_model_context_length",
                autospec=True,
                return_value=context_tokens,
            ) as context_length,
            patch(
                "hermes_cli.config.load_config_readonly",
                autospec=True,
                return_value=CONFIG,
            ),
        ):
            window = hermes_window.resolve(provider, model)
        resolve_runtime.assert_called_once_with(requested=provider, target_model=model)
        context_length.assert_called_once()
        self.assertEqual(context_length.call_args.args[0], model)
        self.assertEqual(context_length.call_args.kwargs["provider"], provider)
        self.assertEqual(context_length.call_args.kwargs["base_url"], runtime["base_url"])
        return window

    def test_resolves_through_the_functions_hermes_uses_for_its_sessions(self) -> None:
        from review_agent.domain.model_execution import ModelWindow
        from review_agent.hermes import window as hermes_window

        window = self.resolve("openai-codex", "selected-model", 500_000)
        self.assertEqual(window, ModelWindow(500_000, 100_000, 200_000, 400_000))
        self.assertEqual(hermes_window.default_budget(), (100_000, 200_000))

    def test_small_windows_follow_hermes_even_with_a_legacy_output_cap(self) -> None:
        # The gateway no longer reads HERMES_MAX_TOKENS. The compressor's
        # minimum threshold is capped at 85% of this small window.
        with patch.dict("os.environ", {"HERMES_MAX_TOKENS": "8192"}):
            window = self.resolve("anthropic", "small-model", 32_000)
        self.assertEqual(window.compaction_tokens, 27_200)

    def test_budgets_follow_hermes_for_a_small_window(self) -> None:
        from tools.results import budget_for_context_window

        window = self.resolve("openai-codex", "small-model", 128_000)
        budget = budget_for_context_window(128_000)
        self.assertEqual(
            (window.result_chars, window.turn_chars),
            (budget.default_result_size, budget.turn_budget),
        )
        self.assertLess(window.turn_chars, 200_000)


if __name__ == "__main__":
    unittest.main()
