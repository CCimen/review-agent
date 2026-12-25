"""The context window and tool-result budgets Hermes gives one review model."""

from __future__ import annotations

from importlib import import_module
from typing import Protocol, cast

from ..domain import model_execution


class ModelWindowError(RuntimeError):
    """Hermes could not resolve a usable context window for the model."""


class _RuntimeProviderModule(Protocol):
    def resolve_runtime_provider(
        self, *, requested: str | None = None, target_model: str | None = None
    ) -> dict[str, object]: ...


class _Compressor(Protocol):
    context_length: int
    threshold_tokens: int


class _CompressionModule(Protocol):
    def ContextCompressor(
        self, *, model: str, provider: str, base_url: str, api_key: str,
        threshold_percent: float, quiet_mode: bool,
    ) -> _Compressor: ...


class _Budget(Protocol):
    default_result_size: int
    turn_budget: int


class _BudgetConfigModule(Protocol):
    def budget_for_context_window(self, context_length: int | None) -> _Budget: ...


class _ConfigModule(Protocol):
    def load_config_readonly(self) -> object: ...


def _positive(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ModelWindowError("Hermes returned an invalid model window")
    return value


def _window(context_tokens: int | None) -> tuple[int, int]:
    budgets = cast(_BudgetConfigModule, import_module("tools.results"))
    budget = budgets.budget_for_context_window(context_tokens)
    return _positive(budget.default_result_size), _positive(budget.turn_budget)


def _compression_threshold() -> float:
    """The managed profile uses one threshold across providers and models."""
    config = cast(
        _ConfigModule, import_module("hermes_cli.config")
    ).load_config_readonly()
    compression = (
        cast(dict[str, object], config).get("compression")
        if isinstance(config, dict)
        else None
    )
    threshold = (
        cast(dict[str, object], compression).get("threshold")
        if isinstance(compression, dict)
        else None
    )
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, int | float)
        or not 0 < threshold <= 1
    ):
        raise ModelWindowError("the managed compression threshold is invalid")
    return float(threshold)


def default_budget() -> tuple[int, int]:
    """Hermes' per-result and per-turn budgets before a model is known."""
    try:
        return _window(None)
    except ModelWindowError:
        raise
    except Exception as exc:  # Hermes has no shared error base for this lookup.
        raise ModelWindowError("Hermes tool-result budget is unavailable") from exc


def resolve(provider: str, model: str) -> model_execution.ModelWindow:
    """Resolve the window the way Hermes resolves it for this model's session.

    A model connection runs its own Hermes home with one account per provider,
    so the runtime provider resolved here is the session's account.
    """
    try:
        runtime = cast(
            _RuntimeProviderModule, import_module("hermes_cli.runtime_provider")
        ).resolve_runtime_provider(requested=provider, target_model=model)
        compression = cast(_CompressionModule, import_module("agent.context_compressor"))
        # Resolve the window once and let Hermes apply its small-window rules.
        compressor = compression.ContextCompressor(
            model=model,
            provider=str(runtime.get("provider") or provider),
            base_url=str(runtime.get("base_url") or ""),
            api_key=str(runtime.get("api_key") or ""),
            threshold_percent=_compression_threshold(),
            quiet_mode=True,
        )
        context_tokens = _positive(compressor.context_length)
        compaction_tokens = _positive(compressor.threshold_tokens)
        result_chars, turn_chars = _window(context_tokens)
    except ModelWindowError:
        raise
    except Exception as exc:  # Hermes has no shared error base for provider resolution.
        raise ModelWindowError("model context window could not be resolved") from exc
    return model_execution.ModelWindow(
        context_tokens, result_chars, turn_chars, compaction_tokens
    )
