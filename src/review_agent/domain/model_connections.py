"""Provider accounts and the model choices allowed on a connection."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, get_args


# Migration 024 reserves this identity for retained and unassigned shared work.
SHARED_CONNECTION_ID = 1


class ModelProvider(StrEnum):
    CODEX = "openai-codex"
    ANTHROPIC = "anthropic"


# Deployment settings expose plain string IDs in the API and environment.
ModelProviderId = Literal["openai-codex", "anthropic"]
MODEL_PROVIDER_IDS: tuple[ModelProviderId, ...] = tuple(
    provider.value for provider in ModelProvider
)


# Hermes configuration reference, validated again by the installed runtime.
ReasoningEffort = Literal[
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"
]
REASONING_EFFORTS: frozenset[str] = frozenset(get_args(ReasoningEffort))


@dataclass(frozen=True, slots=True)
class ModelChoice:
    provider: ModelProvider
    model: str
    reasoning_efforts: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            not self.model.strip()
            or len(self.model) > 200
            or not self.model.isprintable()
        ):
            raise ValueError("Model must be printable and at most 200 characters")
        if (
            not self.reasoning_efforts
            or len(self.reasoning_efforts) > 8
            or len(set(self.reasoning_efforts)) != len(self.reasoning_efforts)
            or any(effort not in REASONING_EFFORTS for effort in self.reasoning_efforts)
        ):
            raise ValueError("Model reasoning choices are invalid")

    def to_json(self) -> dict[str, object]:
        return {
            "provider": self.provider.value,
            "model": self.model,
            "reasoning_efforts": list(self.reasoning_efforts),
        }


class AccountAvailability(StrEnum):
    AVAILABLE = "available"
    DISCONNECTED = "disconnected"
    MULTIPLE_ACCOUNTS = "multiple_accounts"
    IDENTITY_UNAVAILABLE = "identity_unavailable"
    ISOLATION_REQUIRED = "isolation_required"


@dataclass(frozen=True, slots=True)
class RuntimeAccount:
    provider: ModelProvider
    availability: AccountAvailability
    account_count: int
    identity_sha256: str | None
