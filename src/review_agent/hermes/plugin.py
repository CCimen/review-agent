"""Bind the review tools to the installed Hermes gateway."""

from .. import ToolRegistry, capacity
from ..review import contract
from ..tools.catalog import review_tools
from . import runtime_api, window


def register(ctx: ToolRegistry) -> None:
    result_chars, turn_chars = window.default_budget()
    limits = capacity.configure(
        result_max_chars=contract.load_installed_contract().plugin_result_max_chars,
        result_chars=result_chars,
        turn_chars=turn_chars,
    )
    ctx.register_platform_handler("api_server", runtime_api.wire_api)
    for schema, handler in review_tools(limits):
        ctx.register_tool(
            name=schema["name"], toolset="review_agent", schema=schema, handler=handler
        )
