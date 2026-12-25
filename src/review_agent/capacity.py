"""Per-response capacity for model-facing review tools."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .domain.model_execution import ModelWindow
from .domain.review import BASE_REVIEW_PARTS


DEFAULT_RESULT_MAX_CHARS = 160_000
# The largest two-finding report across 58 measured parts took 2,595
# serialized characters with a full-width run ID. Keep one spare share
# and bound the job count even when the operator raises the result limit.
_EXPANDED_REPORT_CHARS = 2_600
MAX_REVIEW_PARTS = DEFAULT_RESULT_MAX_CHARS // _EXPANDED_REPORT_CHARS - 1
MIN_TEXT_PAGE_CHARS = 1_000
_JSON_WORST_CASE_EXPANSION = 6
_TEXT_PAGE_DIVISOR = _JSON_WORST_CASE_EXPANSION + 1
MIN_RESULT_MAX_CHARS = MIN_TEXT_PAGE_CHARS * _TEXT_PAGE_DIVISOR
# The review procedure issues at most this many diff calls in one response.
PARALLEL_DIFF_CALLS = 4
# Page limits the tool schemas declare and the GitHub gateway enforces.
CHANGED_FILE_PAGE_MAX_ITEMS = 200
DIFF_BATCH_MAX_PATHS = 50
SOURCE_PAGE_MAX_LINES = 400


class CapacityError(ValueError):
    """A plugin capacity setting is invalid."""


@dataclass(frozen=True, slots=True)
class CapacityLimits:
    """The operator's result setting within what Hermes lets one session hold.

    ``result_max_chars`` bounds one tool result and ``response_max_chars`` all
    results of one model response; above either, Hermes replaces results with
    a preview the reviewer cannot open.
    """

    result_max_chars: int
    text_page_max_chars: int
    response_max_chars: int

    @property
    def batch_result_max_chars(self) -> int:
        """Serialized size of one batched diff.

        Four parallel batches leave one equal share of the response total for
        any other tool result issued beside them, which the plugin cannot see.
        """
        return min(
            self.result_max_chars, self.response_max_chars // (PARALLEL_DIFF_CALLS + 1)
        )

    @property
    def review_part_limit(self) -> int:
        """Only expand the plan if the final session can hold the reports."""
        affordable = self.response_max_chars // _EXPANDED_REPORT_CHARS - 1
        return min(MAX_REVIEW_PARTS, max(BASE_REVIEW_PARTS, affordable))

    def part_report_max_chars(self, parts: int, *, committed: Sequence[int] = ()) -> int:
        """Share unused characters among unfinished parts, keeping one spare share.

        At a fixed window, committing at most the current share can only raise
        the next share. Concurrent parts can safely use an older snapshot.
        """
        if not 1 <= parts <= MAX_REVIEW_PARTS:
            raise CapacityError(f"parts must be between 1 and {MAX_REVIEW_PARTS}")
        initial = min(self.result_max_chars, self.response_max_chars // (parts + 1))
        pending = parts - len(committed)
        if not committed or pending <= 0:
            return initial
        remaining = self.response_max_chars - sum(committed)
        # Keep a share for another tool result. After a window decrease an
        # earlier report may already be larger than the new equal share.
        share = remaining // (pending + 1)
        after_largest = (remaining - max(committed, default=0)) // pending
        # A smaller part session need not hold all previous reports. Preserve
        # its initial allowance and recheck the total at the final session.
        return max(initial, min(self.result_max_chars, share, after_largest))

    @property
    def reduced_response_budget(self) -> bool:
        """A previous session of the same installed review could have had more room."""
        return self.response_max_chars < _configured


def _limits(configured: int, *, result_chars: int, turn_chars: int) -> CapacityLimits:
    result_max_chars = min(configured, result_chars)
    return CapacityLimits(
        result_max_chars=result_max_chars,
        # JSON may escape one source character as six. The seventh share keeps
        # room for stable metadata, so any page fits the session's result limit.
        # Hermes' smallest per-result limit (8,000) keeps it above the minimum page.
        text_page_max_chars=result_max_chars // _TEXT_PAGE_DIVISOR,
        response_max_chars=min(configured, turn_chars),
    )


_configured = DEFAULT_RESULT_MAX_CHARS
_default = CapacityLimits(
    result_max_chars=DEFAULT_RESULT_MAX_CHARS,
    text_page_max_chars=DEFAULT_RESULT_MAX_CHARS // _TEXT_PAGE_DIVISOR,
    response_max_chars=DEFAULT_RESULT_MAX_CHARS,
)
_execution: ContextVar[CapacityLimits | None] = ContextVar(
    "review_agent_capacity", default=None
)


def configure(
    *, result_max_chars: object, result_chars: int, turn_chars: int
) -> CapacityLimits:
    """Install the operator setting and the limits used before a model is known."""
    if isinstance(result_max_chars, bool) or not isinstance(result_max_chars, int):
        raise CapacityError("result_max_chars must be an integer")
    if result_max_chars < MIN_RESULT_MAX_CHARS:
        raise CapacityError(
            f"result_max_chars must be at least {MIN_RESULT_MAX_CHARS}"
        )
    global _configured, _default
    _configured = result_max_chars
    _default = _limits(result_max_chars, result_chars=result_chars, turn_chars=turn_chars)
    return _default


def for_window(window: ModelWindow) -> CapacityLimits:
    """Limits for one execution of the model with this window."""
    return _limits(
        _configured, result_chars=window.result_chars, turn_chars=window.turn_chars
    )


@contextmanager
def execution(limits: CapacityLimits) -> Iterator[None]:
    """Apply one execution's limits to the tool call running in this context."""
    token = _execution.set(limits)
    try:
        yield
    finally:
        _execution.reset(token)


def current() -> CapacityLimits:
    """Return the running execution's limits, or the startup limits outside one."""
    return _execution.get() or _default
