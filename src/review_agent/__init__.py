"""Review Agent package and public plugin entry point."""

from collections.abc import Callable
from importlib import import_module
from typing import Any, Protocol


class ToolRegistry(Protocol):
    def register_platform_handler(
        self, platform: str, factory: Callable[[object, object], None]
    ) -> None: ...

    def register_tool(
        self,
        *,
        name: str,
        toolset: str,
        schema: dict[str, Any],
        handler: Callable[..., str],
    ) -> None: ...


def register(ctx: ToolRegistry) -> None:
    # Load the host only after the package is initialized. Its tools import
    # package modules and should also be usable without starting the gateway.
    import_module(f"{__name__}.hermes.plugin").register(ctx)
