"""Bounded diff snapshots for one tool process, never a source of authority.

Callers validate current access, lease, and PR revisions before every lookup and
again after a fill. Only a complete, verified Git inventory can share its
immutable text across leases of the same run. REST hints store page locations
and digests. The application owns coverage.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, field, replace
from datetime import datetime
import logging
import sys
from threading import Lock
import time
from typing import Literal
from weakref import WeakValueDictionary

from ..github.changed_files import IndexState, PageHint
from ..domain.diff import PreparedDiff

logger = logging.getLogger(__name__)
_SnapshotKind = Literal["rendered", "patches", "pages"]
_MIN_COMPRESS_BYTES = 8 * 1024 * 1024

@dataclass(frozen=True, slots=True)
class DiffSnapshotKey:
    repository: str
    pr_number: int
    run_id: int
    job_id: int | None
    lease_generation: int | None
    base_sha: str
    head_sha: str
    reported_files: int
    added_path: str = ""
    blob_sha: str = ""
    additions: int | None = None
    deletions: int | None = None


@dataclass(frozen=True, slots=True)
class DiffSnapshot:
    # None remembers a definitive 406 or capped whole-PR rendering. Transport
    # failures are never stored. Missing rendered paths still use patch fallback.
    diff: PreparedDiff | None
    index_state: IndexState = "incomplete"
    # Omitted added-file patches can be recovered individually at the exact head.
    added_blobs: Mapping[str, str] = field(default_factory=dict[str, str])
    # Shared entries contain only locations and digests. A lease-local
    # partial snapshot lists the paths its freshly fetched pages contain.
    page_hints: Mapping[str, PageHint] = field(default_factory=dict[str, PageHint])


@dataclass(frozen=True, slots=True)
class GitReadFailure:
    """A shared source condition, never a caller's exception or traceback."""
    message: str
    retry_at: datetime | None = None


_GitResult = DiffSnapshot | GitReadFailure | None


@dataclass(slots=True)
class _GitFill:
    future: Future[_GitResult]
    expires: float
    replacement: _GitFill | None = None


class RestFill:
    """One attempt's concurrent readers can share even an uncached result."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.snapshot: DiffSnapshot | None = None


class ReviewDiffCache:
    """An LRU with limits on retained Python storage and snapshot count."""

    def __init__(self, *, max_bytes: int = 32 * 1024 * 1024, max_entries: int = 16) -> None:
        if max_bytes < 1 or max_entries < 1:
            raise ValueError("diff cache limits must be positive")
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._entries: OrderedDict[
            tuple[DiffSnapshotKey, _SnapshotKind], tuple[DiffSnapshot, int]
        ] = OrderedDict()
        # A returning run signals contention. One-off sequential reviews
        # can evict each other without spending CPU on compression.
        self._evicted: deque[int] = deque(maxlen=max_entries)
        self._pending: dict[DiffSnapshotKey, _GitFill] = {}
        self._bytes = 0
        self._rest_fills: WeakValueDictionary[DiffSnapshotKey, RestFill] = WeakValueDictionary()
        self._lock = Lock()

    def rest_fill(self, key: DiffSnapshotKey) -> RestFill:
        # Only active callers keep the handoff alive, even on failure.
        with self._lock:
            return self._rest_fills.setdefault(key, RestFill())

    def release_lease(self, job_id: int, lease_generation: int) -> None:
        """Drop only one finished execution's private reads, keeping shared Git blocks."""
        self._release(lambda key: key.job_id == job_id and key.lease_generation == lease_generation)

    def release_run(self, run_id: int) -> None:
        """A frozen publication no longer needs local source snapshots."""
        self._release(lambda key: key.run_id == run_id)

    def _release(self, matches: Callable[[DiffSnapshotKey], bool]) -> None:
        # Keep references until we leave the lock. Dropping thousands of blocks
        # can take longer than scanning the bounded list of keys.
        released: list[DiffSnapshot] = []
        with self._lock:
            # A late fill must not repopulate the LRU after publication.
            for key in list(self._pending):
                if matches(key):
                    del self._pending[key]
            for entry in list(self._entries):
                if matches(entry[0]):
                    snapshot, charge = self._entries.pop(entry)
                    self._bytes -= charge
                    released.append(snapshot)

    def get(self, key: DiffSnapshotKey, kind: _SnapshotKind) -> DiffSnapshot | None:
        with self._lock:
            return self._lookup(key, kind)

    def _lookup(self, key: DiffSnapshotKey, kind: _SnapshotKind) -> DiffSnapshot | None:
        cache_key = (key, kind)
        entry = self._entries.get(cache_key)
        logger.debug(
            "Diff snapshot lookup run=%s lease=%s kind=%s hit=%s",
            key.run_id, key.lease_generation, kind, entry is not None,
        )
        if entry is None:
            return None
        self._entries.move_to_end(cache_key)
        return entry[0]

    def shared_patches(
        self, key: DiffSnapshotKey, load: Callable[[bool], _GitResult],
        recheck: Callable[[], object], *, timeout: float,
    ) -> _GitResult:
        """Share a verified Git fill, including snapshots too large for the LRU.

        Pass whether the loader waited so it can recheck its lease before a
        takeover and share a provider cooldown. Other readers revalidate before
        using the result. None leaves REST to each caller.
        """
        deadline = time.monotonic() + timeout
        previous: _GitFill | None = None
        while True:
            with self._lock:
                cached = self._lookup(key, "patches")
                pending = self._pending.get(key)
                # Replace a stalled fill only when another caller needs it.
                # A waiter's own deadline can predate a healthy replacement.
                now = time.monotonic()
                if cached is None:
                    # Peers of an interrupted fill must see the same takeover,
                    # even if it already returned a cooldown or an uncached diff.
                    if previous is not None and previous.replacement is not None:
                        pending = previous.replacement
                    elif pending is None or now >= pending.expires:
                        future: Future[_GitResult] = Future()
                        self._pending[key] = _GitFill(future, now + timeout)
                        if pending is not None:
                            pending.replacement = self._pending[key]
                        if previous is not None:
                            previous.replacement = self._pending[key]
                        break
                    elif previous is not None:
                        previous.replacement = pending
            if cached is not None:
                if previous is not None:
                    recheck()
                return cached
            assert pending is not None
            try:
                until = min(deadline, pending.expires)
                result = pending.future.result(timeout=max(0.0, until - time.monotonic()))
            except CancelledError:
                # The loader stopped. One live peer can take over, without
                # resetting the wait budget or inheriting a lost lease.
                if time.monotonic() >= deadline:
                    recheck()
                    raise TimeoutError from None
                previous = pending
                continue
            except TimeoutError:
                # A late joiner may still have time to pick up a replacement.
                if pending.expires <= time.monotonic() < deadline:
                    previous = pending
                    continue
                recheck()
                raise
            # A provider cooldown carries no data. Do not query GitHub again.
            if not (isinstance(result, GitReadFailure) and result.retry_at is not None):
                recheck()
            return result
        # A stalled loader needs only its own future. Holding its queue entry
        # would also keep a replacement's uncached snapshot alive.
        waited = previous is not None
        del previous, pending
        try:
            result = load(waited)
            if isinstance(result, DiffSnapshot):
                self.put(key, "patches", result, pending=future)
            future.set_result(result)
            return result
        finally:
            # Wake waiters even on cancellation. Never pass one lease's error
            # to another, or remove a newer fill started after a release.
            with self._lock:
                if self._owns_fill(key, future):
                    del self._pending[key]
            future.cancel()

    def _owns_fill(self, key: DiffSnapshotKey, future: Future[_GitResult]) -> bool:
        current = self._pending.get(key)
        return current is not None and current.future is future

    def put(
        self, key: DiffSnapshotKey, kind: _SnapshotKind, value: DiffSnapshot,
        *, pending: Future[_GitResult] | None = None,
    ) -> None:
        # Include key strings, records, and an allowance for the LRU node/tuple.
        overhead = (
            1024 + sys.getsizeof(key) + sys.getsizeof(value)
            + sum(sys.getsizeof(s) for s in (
                key.repository, key.base_sha, key.head_sha, key.added_path, key.blob_sha
            ))
            + sys.getsizeof(value.page_hints)
            + sum(sys.getsizeof(path) + sys.getsizeof(hint) + sys.getsizeof(hint.digest)
                  for path, hint in value.page_hints.items())
            + sys.getsizeof(value.added_blobs)
            + sum(sys.getsizeof(path) + sys.getsizeof(sha)
                  for path, sha in value.added_blobs.items())
        )
        charge = overhead + (value.diff.retained_bytes if value.diff is not None else 0)
        cache_key = (key, kind)
        # A verified Git fill that cannot fit on its own would otherwise
        # reparse the entire comparison on every page, even in an empty LRU.
        oversized_git = pending is not None and overhead < self._max_bytes < charge
        returning_under_pressure = False
        if self._max_entries > 1 and _MIN_COMPRESS_BYTES <= charge <= self._max_bytes:
            with self._lock:
                existing = self._entries.get(cache_key)
                other_bytes = self._bytes - (existing[1] if existing else 0)
                returning_under_pressure = (
                    key.run_id in self._evicted and other_bytes + charge > self._max_bytes
                )
        if value.diff is not None and (oversized_git or returning_under_pressure):
            # Compress outside the lock. Recheck ownership and actual cost below.
            compact = value.diff.compressed()
            compact_charge = overhead + compact.retained_bytes
            if compact_charge < charge:
                charge = compact_charge
                value = replace(value, diff=compact)
        if charge > self._max_bytes:
            logger.debug("Diff snapshot exceeds cache budget kind=%s bytes=%s", kind, charge)
            return
        with self._lock:
            if pending is not None and not self._owns_fill(key, pending):
                return
            previous = self._entries.pop(cache_key, None)
            if previous is not None:
                self._bytes -= previous[1]
            while self._entries and (
                len(self._entries) >= self._max_entries or self._bytes + charge > self._max_bytes
            ):
                (old_key, _), (_, removed_bytes) = self._entries.popitem(last=False)
                self._bytes -= removed_bytes
                if removed_bytes >= _MIN_COMPRESS_BYTES:
                    self._evicted.append(old_key.run_id)
            self._entries[cache_key] = (value, charge)
            self._bytes += charge


snapshots = ReviewDiffCache()
