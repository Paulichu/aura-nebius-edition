"""Accelerator mode for Aura — Nebius Edition.

Three honest speed-ups, nothing simulated:

1. Parallel subagents: independent delegated tasks run concurrently in
   a bounded thread pool (still read-only, still behind one approval
   card for the whole batch).
2. A TTL/LRU cache for web-search results, so a repeated query does
   not re-hit Tavily/DuckDuckGo. Cache hits are labelled in the result
   text with their age — a cached answer is never passed off as fresh.
   LLM chat replies are deliberately NOT cached.
3. Performance metrics measured in-process (monotonic clock): counts,
   errors, average and p50/p95 latency per operation, cache hit rate,
   and for parallel batches the measured wall time versus the sum of
   the individual task times. No speedup figure is ever invented:
   ``speedup_vs_sum`` is exactly ``sum_ms / wall_ms`` from that run,
   and metrics reset on restart (they describe this process only).
"""
from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# Tools that only read, so running several of them at once cannot race
# a write or reorder a side effect. Everything else stays sequential.
READONLY_PARALLEL_TOOLS = frozenset(
    {
        "get_memory",
        "web_search",
        "list_connectors",
        "gmail_search",
        "gmail_read",
        "calendar_list_calendars",
        "calendar_list_events",
    }
)

_FAILURE_MARKERS = ("Search failed", "Tavily search failed")


def _is_failure(text: str) -> bool:
    return any(marker in text for marker in _FAILURE_MARKERS)


class SearchCache:
    """Thread-safe TTL + LRU cache for web-search result text.

    Concurrent requests for the same query share one fetch
    (singleflight): waiters reuse the first caller's result instead of
    stampeding the search provider.
    """

    def __init__(
        self,
        ttl_s: float = 300.0,
        max_entries: int = 128,
        now_fn: Callable[[], float] = time.monotonic,
    ):
        self.ttl_s = max(0.0, float(ttl_s))
        self.max_entries = max(1, int(max_entries))
        self._now = now_fn
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, Tuple[float, str]]" = OrderedDict()
        self._inflight: Dict[str, threading.Event] = {}
        self._inflight_results: Dict[str, str] = {}
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.expirations = 0
        self.shared_fetches = 0

    @staticmethod
    def _key(query: str) -> str:
        return " ".join((query or "").strip().lower().split())

    @property
    def enabled(self) -> bool:
        return self.ttl_s > 0

    def get_or_call(
        self, query: str, fetch: Callable[[str], str]
    ) -> Tuple[str, bool, float]:
        """Return (result_text, cache_hit, age_seconds)."""
        if not self.enabled:
            return fetch(query), False, 0.0
        key = self._key(query)
        while True:
            with self._lock:
                entry = self._entries.get(key)
                if entry is not None:
                    stored_at, text = entry
                    age = self._now() - stored_at
                    if age <= self.ttl_s:
                        self._entries.move_to_end(key)
                        self.hits += 1
                        return text, True, age
                    del self._entries[key]
                    self.expirations += 1
                event = self._inflight.get(key)
                if event is None:
                    event = threading.Event()
                    self._inflight[key] = event
                    self.misses += 1
                    break  # this caller fetches
            # Another thread is fetching this query: wait and share it.
            event.wait()
            with self._lock:
                shared = self._inflight_results.pop(key, None)
                if shared is not None:
                    self.shared_fetches += 1
                    self.hits += 1
                    return shared, True, 0.0
            # Fetcher failed without a result: loop and try ourselves.
        try:
            text = fetch(query)
        except BaseException:
            with self._lock:
                self._inflight.pop(key, None)
                event.set()
            raise
        with self._lock:
            if not _is_failure(text):
                self._entries[key] = (self._now(), text)
                self._entries.move_to_end(key)
                while len(self._entries) > self.max_entries:
                    self._entries.popitem(last=False)
                    self.evictions += 1
            self._inflight_results[key] = text
            self._inflight.pop(key, None)
            event.set()
        return text, False, 0.0

    def wrap(self, fetch: Callable[[str], str]) -> Callable[[str], str]:
        """Wrap a search function; hits are labelled with their age."""

        def cached(query: str) -> str:
            text, hit, age = self.get_or_call(query, fetch)
            if hit:
                return (
                    f"{text}\n[Accelerator cache hit — this search result "
                    f"is {age:.0f}s old and was not re-fetched.]"
                )
            return text

        return cached

    def clear(self) -> int:
        with self._lock:
            removed = len(self._entries)
            self._entries.clear()
            return removed

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            total = self.hits + self.misses
            return {
                "enabled": self.enabled,
                "ttl_s": self.ttl_s,
                "max_entries": self.max_entries,
                "entries": len(self._entries),
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(self.hits / total, 4) if total else None,
                "evictions": self.evictions,
                "expirations": self.expirations,
                "shared_fetches": self.shared_fetches,
            }


class PerfMetrics:
    """In-process latency samples per operation. Measured, never faked."""

    MAX_SAMPLES_PER_OP = 200

    def __init__(self):
        self._lock = threading.Lock()
        self._samples: Dict[str, List[float]] = {}
        self._errors: Dict[str, int] = {}
        self._started = time.monotonic()

    def record(self, operation: str, elapsed_ms: float, ok: bool = True) -> None:
        with self._lock:
            samples = self._samples.setdefault(operation, [])
            samples.append(max(0.0, float(elapsed_ms)))
            del samples[: -self.MAX_SAMPLES_PER_OP]
            if not ok:
                self._errors[operation] = self._errors.get(operation, 0) + 1

    def timed(self, operation: str, fn: Callable[[], Any]) -> Any:
        started = time.monotonic()
        try:
            result = fn()
        except BaseException:
            self.record(operation, (time.monotonic() - started) * 1000, ok=False)
            raise
        self.record(operation, (time.monotonic() - started) * 1000, ok=True)
        return result

    @staticmethod
    def _percentile(sorted_samples: List[float], pct: float) -> float:
        index = max(0, math.ceil(pct / 100 * len(sorted_samples)) - 1)
        return sorted_samples[index]

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            operations = {}
            for name, samples in sorted(self._samples.items()):
                ordered = sorted(samples)
                operations[name] = {
                    "count": len(samples),
                    "errors": self._errors.get(name, 0),
                    "avg_ms": round(sum(samples) / len(samples), 1),
                    "p50_ms": round(self._percentile(ordered, 50), 1),
                    "p95_ms": round(self._percentile(ordered, 95), 1),
                    "min_ms": round(ordered[0], 1),
                    "max_ms": round(ordered[-1], 1),
                    "last_ms": round(samples[-1], 1),
                }
            return {
                "measured_in_process": True,
                "resets_on_restart": True,
                "uptime_s": round(time.monotonic() - self._started, 1),
                "operations": operations,
            }


class Accelerator:
    """Bundles parallel execution, the search cache and metrics."""

    def __init__(
        self,
        enabled: bool = True,
        max_parallel: int = 4,
        cache_ttl_s: float = 300.0,
        cache_max_entries: int = 128,
    ):
        self.enabled = bool(enabled)
        self.max_parallel = max(1, min(8, int(max_parallel)))
        self.cache = SearchCache(ttl_s=cache_ttl_s, max_entries=cache_max_entries)
        self.metrics = PerfMetrics()
        self._lock = threading.Lock()
        self.parallel_batches = 0
        self.parallel_tasks = 0
        self.last_batch: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------ search
    def search_fn(
        self, fetch: Callable[[str], str], use_cache: bool = True
    ) -> Callable[[str], str]:
        """Search function with cache (labelled hits) + timing metrics."""

        def run(query: str) -> str:
            started = time.monotonic()
            if self.enabled and use_cache:
                text, hit, _age = self.cache.get_or_call(query, fetch)
                if hit:
                    text = (
                        f"{text}\n[Accelerator cache hit — this search "
                        f"result is {_age:.0f}s old and was not re-fetched.]"
                    )
                op = "web_search_cache_hit" if hit else "web_search"
            else:
                text = fetch(query)
                op = "web_search_uncached"
            self.metrics.record(
                op, (time.monotonic() - started) * 1000, ok=not _is_failure(text)
            )
            return text

        return run

    # ---------------------------------------------------------- parallel
    def run_parallel(
        self,
        items: Sequence[Any],
        fn: Callable[[Any], Any],
        operation: str = "parallel_task",
    ) -> Dict[str, Any]:
        """Run fn over items concurrently; results keep input order.

        A failing item becomes {"ok": False, "error": ...} instead of
        sinking the batch. Timing is measured: wall_ms is the batch
        clock, sum_ms adds the individual clocks, and speedup_vs_sum
        is their ratio for this run only (None for a single item).
        """
        items = list(items)
        workers = min(self.max_parallel, len(items)) if self.enabled else 1
        workers = max(1, workers)

        def one(item: Any) -> Dict[str, Any]:
            started = time.monotonic()
            try:
                value = fn(item)
                elapsed = (time.monotonic() - started) * 1000
                self.metrics.record(operation, elapsed, ok=True)
                return {"ok": True, "value": value, "elapsed_ms": round(elapsed)}
            except Exception as exc:  # honest per-item failure
                elapsed = (time.monotonic() - started) * 1000
                self.metrics.record(operation, elapsed, ok=False)
                return {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                    "elapsed_ms": round(elapsed),
                }

        started = time.monotonic()
        if workers == 1 or len(items) <= 1:
            results = [one(item) for item in items]
            mode = "sequential"
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(one, items))
            mode = "parallel"
        wall_ms = round((time.monotonic() - started) * 1000)
        sum_ms = sum(r["elapsed_ms"] for r in results)
        batch = {
            "mode": mode,
            "workers": workers,
            "tasks": len(items),
            "succeeded": sum(1 for r in results if r["ok"]),
            "failed": sum(1 for r in results if not r["ok"]),
            "wall_ms": wall_ms,
            "sum_ms": sum_ms,
            "speedup_vs_sum": (
                round(sum_ms / wall_ms, 2) if len(items) > 1 and wall_ms > 0 else None
            ),
            "measured": True,
        }
        with self._lock:
            self.parallel_batches += 1
            self.parallel_tasks += len(items)
            self.last_batch = batch
        self.metrics.record("parallel_batch_wall", wall_ms, ok=batch["failed"] == 0)
        return {"results": results, "metrics": batch}

    def execute_tools(
        self,
        calls: Sequence[Tuple[str, Dict[str, Any]]],
        execute_fn: Callable[[str, Dict[str, Any]], str],
        use_accelerator: bool = True,
    ) -> Tuple[List[str], Dict[str, Any]]:
        """Execute one model tool-call round, preserving result order.

        Parallel only when accelerator is on and EVERY call in the
        round is read-only; a single write/proposal makes the whole
        round sequential, so ordering and approval semantics never
        change.
        """
        names = [name for name, _ in calls]
        parallel = (
            self.enabled
            and use_accelerator
            and len(calls) > 1
            and all(name in READONLY_PARALLEL_TOOLS for name in names)
        )
        started = time.monotonic()
        if parallel:
            outcome = self.run_parallel(
                list(calls),
                lambda call: execute_fn(call[0], call[1]),
                operation="tool_parallel",
            )
            results = [
                r["value"] if r["ok"] else f"Tool failed honestly: {r['error']}"
                for r in outcome["results"]
            ]
            info = {"mode": "parallel", **outcome["metrics"]}
        else:
            results = []
            for name, args in calls:
                results.append(
                    self.metrics.timed(f"tool:{name}", lambda n=name, a=args: execute_fn(n, a))
                )
            info = {
                "mode": "sequential",
                "workers": 1,
                "tasks": len(calls),
                "wall_ms": round((time.monotonic() - started) * 1000),
                "measured": True,
            }
        return results, info

    # ------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        with self._lock:
            last_batch = dict(self.last_batch) if self.last_batch else None
            batches, tasks = self.parallel_batches, self.parallel_tasks
        return {
            "enabled": self.enabled,
            "max_parallel": self.max_parallel,
            "parallel_batches_run": batches,
            "parallel_tasks_run": tasks,
            "last_batch": last_batch,
            "cache": self.cache.stats(),
            "metrics": self.metrics.snapshot(),
            "honest_scope": (
                "Parallelism covers independent read-only subagents and "
                "read-only tool rounds only; writes/proposals stay "
                "sequential. Cache covers web search only (hits labelled "
                "with age); LLM replies are never cached. All timings "
                "are measured in this process and reset on restart."
            ),
        }
