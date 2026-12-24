"""Operator-provisioned Hermes control endpoints; never supplied by console users."""

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import cast

from .control import HermesControlClient, HermesControlConfigurationError, HermesControlError


class ConnectionConfigurationError(ValueError):
    """The server's managed connection configuration is invalid."""


@dataclass(frozen=True, slots=True)
class ManagedControl:
    key: str
    client: HermesControlClient | None = field(repr=False)


def load_controls(environment: Mapping[str, str]) -> dict[str, ManagedControl]:
    """Read a bounded startup configuration and preserve the shared default."""
    url = environment.get("REVIEW_AGENT_HERMES_CONTROL_URL", "").strip()
    token = environment.get("REVIEW_AGENT_HERMES_CONTROL_TOKEN", "").strip()
    if bool(url) != bool(token):
        raise ConnectionConfigurationError(
            "Shared Hermes control requires both its URL and token"
        )
    try:
        shared = HermesControlClient(url, token) if url else None
    except HermesControlConfigurationError:
        raise ConnectionConfigurationError(
            "REVIEW_AGENT_HERMES_CONTROL_URL must be one HTTP origin"
        ) from None
    except HermesControlError:
        raise ConnectionConfigurationError(
            "REVIEW_AGENT_HERMES_CONTROL_TOKEN is invalid"
        ) from None
    controls = {"shared": ManagedControl("shared", shared)}
    filename = environment.get("REVIEW_AGENT_CONNECTIONS_FILE", "").strip()
    if not filename:
        return controls
    try:
        with Path(filename).open("rb") as handle:
            content = handle.read(256 * 1024 + 1)
    except (OSError, ValueError):
        raise ConnectionConfigurationError(
            "Cannot read REVIEW_AGENT_CONNECTIONS_FILE"
        ) from None
    if len(content) > 256 * 1024:
        raise ConnectionConfigurationError("Configuration is too large")
    try:
        raw: object = json.loads(content)
    except (ValueError, RecursionError):
        raise ConnectionConfigurationError(
            "REVIEW_AGENT_CONNECTIONS_FILE must contain valid JSON"
        ) from None
    if not isinstance(raw, list):
        raise ConnectionConfigurationError("Configuration must be an array")
    rows = cast(list[object], raw)
    if len(rows) > 1000:
        raise ConnectionConfigurationError("Too many connections")
    origins = {shared.base_url} if shared else set[str]()
    for raw_row in rows:
        if not isinstance(raw_row, dict):
            raise ConnectionConfigurationError("Invalid connection")
        row = cast(dict[str, object], raw_row)
        if set(row) != {"key", "control_url", "token_env"}:
            raise ConnectionConfigurationError("Invalid connection fields")
        key, origin, token_env = row["key"], row["control_url"], row["token_env"]
        if (
            not isinstance(key, str)
            or re.fullmatch(r"[a-z][a-z0-9-]{0,62}", key) is None
            or key in controls
        ):
            raise ConnectionConfigurationError("Invalid or duplicate runtime key")
        if (
            not isinstance(origin, str)
            or not isinstance(token_env, str)
            or re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", token_env) is None
        ):
            raise ConnectionConfigurationError("Invalid control configuration")
        secret = environment.get(token_env, "").strip()
        if not secret:
            raise ConnectionConfigurationError("Control token is unavailable")
        try:
            client = HermesControlClient(origin, secret)
        except HermesControlConfigurationError:
            raise ConnectionConfigurationError(
                "Catalog control_url must be one HTTP origin"
            ) from None
        except HermesControlError:
            raise ConnectionConfigurationError("Catalog control token is invalid") from None
        if client.base_url in origins:
            raise ConnectionConfigurationError(
                "A control endpoint cannot represent multiple connections"
            )
        origins.add(client.base_url)
        controls[key] = ManagedControl(key, client)
    return controls
