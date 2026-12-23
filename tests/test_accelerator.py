import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aura.accelerator import Accelerator, PerfMetrics, SearchCache
from aura.config import load_config
from aura.core import Store, execute_tool


class SearchCacheTests(unittest.TestCase):
    def test_hit_is_labelled_and_fetch_runs_once(self):
        cache = SearchCache(ttl_s=300)
        calls = []
        wrapped = cache.wrap(lambda q: calls.append(q) or f"hit:{q}")
        first = wrapped("Nebius  Token")
        second = wrapped("nebius token")  # normalised key
        self.assertEqual(calls, ["Nebius  Token"])
        self.assertNotIn("cache hit", first)
        self.assertIn("cache hit", second)
        self.assertIn("not re-fetched", second)
        stats = cache.stats()
        self.assertEqual((stats["hits"], stats["misses"], stats["entries"]), (1, 1, 1))
        self.assertEqual(stats["hit_rate"], 0.5)

    def test_expiry_and_lru_eviction(self):
        clock = [1000.0]
        cache = SearchCache(ttl_s=10, max_entries=2, now_fn=lambda: clock[0])
        fetch = lambda q: f"r:{q}"
        cache.get_or_call("a", fetch)
        cache.get_or_call("b", fetch)
        cache.get_or_call("a", fetch)  # a becomes most-recent
        cache.get_or_call("c", fetch)  # evicts b (LRU)
        self.assertEqual(cache.stats()["evictions"], 1)
        _text, hit_b, _age = cache.get_or_call("b", fetch)
        self.assertFalse(hit_b)
        clock[0] += 11  # entries still present expire by TTL
        _text, hit_b2, _age = cache.get_or_call("b", fetch)
        self.assertFalse(hit_b2)
        self.assertGreaterEqual(cache.stats()["expirations"], 1)

    def test_failures_are_not_cached(self):
        cache = SearchCache(ttl_s=300)
        calls = []

        def flaky(_q):
            calls.append(1)
            return "Search failed for 'x': URLError. No results were retrieved."

        cache.get_or_call("x", flaky)
        cache.get_or_call("x", flaky)
        self.assertEqual(len(calls), 2)
        self.assertEqual(cache.stats()["entries"], 0)

    def test_disabled_cache_and_clear(self):
        cache = SearchCache(ttl_s=0)
        calls = []
        cache.get_or_call("x", lambda q: calls.append(q) or "r")
        cache.get_or_call("x", lambda q: calls.append(q) or "r")
        self.assertEqual(len(calls), 2)
        self.assertFalse(cache.stats()["enabled"])
        cache2 = SearchCache(ttl_s=300)
        cache2.get_or_call("x", lambda q: "r")
        self.assertEqual(cache2.clear(), 1)
        self.assertEqual(cache2.stats()["entries"], 0)

    def test_concurrent_same_query_shares_one_fetch(self):
        cache = SearchCache(ttl_s=300)
        calls = []
        barrier = threading.Barrier(4)

        def slow(q):
            calls.append(q)
            time.sleep(0.05)
            return "shared"

        results = []

        def worker():
            barrier.wait()
            results.append(cache.get_or_call("same", slow)[0])

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(calls, ["same"])
        self.assertEqual(results, ["shared"] * 4)
        self.assertGreaterEqual(cache.stats()["shared_fetches"], 1)


class MetricsTests(unittest.TestCase):
    def test_percentiles_errors_and_honest_scope(self):
        metrics = PerfMetrics()
        for ms in (10, 20, 30, 40, 100):
            metrics.record("op", ms)
        metrics.record("op", 50, ok=False)
        snap = metrics.snapshot()
        self.assertTrue(snap["measured_in_process"])
        self.assertTrue(snap["resets_on_restart"])
        op = snap["operations"]["op"]
        self.assertEqual(op["count"], 6)
        self.assertEqual(op["errors"], 1)
        self.assertEqual(op["p50_ms"], 30)
        self.assertEqual(op["max_ms"], 100)
        self.assertEqual(op["last_ms"], 50)


class ParallelTests(unittest.TestCase):
    def test_parallel_order_concurrency_and_measured_speedup(self):
        accel = Accelerator(enabled=True, max_parallel=4)
        lock = threading.Lock()
        active = [0]
        peak = [0]

        def work(n):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1
            return n * 2

        outcome = accel.run_parallel([1, 2, 3, 4], work)
        self.assertEqual([r["value"] for r in outcome["results"]], [2, 4, 6, 8])
        self.assertGreaterEqual(peak[0], 2)  # really concurrent
        metrics = outcome["metrics"]
        self.assertEqual(metrics["mode"], "parallel")
        self.assertTrue(metrics["measured"])
        self.assertLess(metrics["wall_ms"], metrics["sum_ms"])
        self.assertGreater(metrics["speedup_vs_sum"], 1)
        self.assertEqual(accel.status()["parallel_tasks_run"], 4)

    def test_failure_isolated_and_disabled_is_sequential(self):
        accel = Accelerator(enabled=True, max_parallel=2)

        def work(n):
            if n == 2:
                raise RuntimeError("boom")
            return n

        outcome = accel.run_parallel([1, 2, 3], work)
        self.assertEqual([r["ok"] for r in outcome["results"]], [True, False, True])
        self.assertIn("boom", outcome["results"][1]["error"])
        off = Accelerator(enabled=False)
        outcome = off.run_parallel([1, 2], lambda n: n)
        self.assertEqual(outcome["metrics"]["mode"], "sequential")
        self.assertEqual(outcome["metrics"]["workers"], 1)

    def test_tool_round_parallel_only_when_all_readonly(self):
        accel = Accelerator(enabled=True, max_parallel=4)
        order = []

        def execute(name, args):
            order.append(name)
            time.sleep(0.02)
            return f"{name}:done"

        results, info = accel.execute_tools(
            [("web_search", {"query": "a"}), ("get_memory", {})], execute
        )
        self.assertEqual(info["mode"], "parallel")
        self.assertEqual(results, ["web_search:done", "get_memory:done"])

        order.clear()
        results, info = accel.execute_tools(
            [("web_search", {"query": "a"}), ("save_memory", {"fact": "x"})], execute
        )
        self.assertEqual(info["mode"], "sequential")
        self.assertEqual(order, ["web_search", "save_memory"])  # order kept

        _results, info = accel.execute_tools(
            [("web_search", {"query": "a"}), ("get_memory", {})],
            execute,
            use_accelerator=False,
        )
        self.assertEqual(info["mode"], "sequential")

    def test_search_fn_cache_and_metrics_ops(self):
        accel = Accelerator(enabled=True)
        search = accel.search_fn(lambda q: f"hit:{q}")
        search("x")
        second = search("x")
        self.assertIn("cache hit", second)
        ops = accel.metrics.snapshot()["operations"]
        self.assertEqual(ops["web_search"]["count"], 1)
        self.assertEqual(ops["web_search_cache_hit"]["count"], 1)


class BatchStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data.json"
        self.store = Store(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_batch_card_counts_as_one_decision(self):
        batch = self.store.delegate_subagent_batch(["Task A", "Task B", "Task C"], "ctx")
        self.assertEqual(batch["type"], "subagent_batch")
        self.assertEqual(batch["status"], "pending_approval")
        stats = self.store.stats()
        self.assertEqual(stats["pending_approvals"], 1)  # one card, not three
        self.assertEqual(stats["subagents_pending"], 3)
        self.assertEqual(stats["subagent_batches_pending"], 1)
        reloaded = Store(self.path)
        self.assertEqual(reloaded.data["subagent_batches"][0]["id"], batch["id"])
        self.assertEqual(len(reloaded.data["subagents"]), 3)

    def test_batch_validation(self):
        with self.assertRaises(ValueError):
            self.store.delegate_subagent_batch(["only one"])
        with self.assertRaises(ValueError):
            self.store.delegate_subagent_batch([f"t{i}" for i in range(9)])
        with self.assertRaises(ValueError):
            self.store.delegate_subagent_batch([" ", ""])

    def test_rejection_never_runs(self):
        batch = self.store.delegate_subagent_batch(["A", "B"])
        calls = []
        decided = self.store.decide_subagent_batch(
            batch["id"], "rejected", batch_runner=lambda c: calls.append(c)
        )
        self.assertEqual(decided["status"], "rejected")
        self.assertEqual(calls, [])
        self.assertTrue(
            all(s["status"] == "rejected" for s in self.store.data["subagents"])
        )
        with self.assertRaises(ValueError):
            self.store.decide_subagent_batch(batch["id"], "approved")

    def test_approval_parallel_outcomes_and_partial_failure(self):
        accel = Accelerator(enabled=True, max_parallel=4)
        batch = self.store.delegate_subagent_batch(["A", "B", "C"])

        def runner(children):
            outcome = accel.run_parallel(
                children,
                lambda c: (_ for _ in ()).throw(RuntimeError("nope"))
                if c["description"] == "B"
                else {"result": f"done {c['description']}", "tools_used": ["web_search"]},
                operation="subagent",
            )
            outcomes = []
            for child, result in zip(children, outcome["results"]):
                if result["ok"]:
                    outcomes.append({"id": child["id"], **result["value"],
                                     "error": "", "elapsed_ms": result["elapsed_ms"]})
                else:
                    outcomes.append({"id": child["id"], "result": "", "tools_used": [],
                                     "error": result["error"],
                                     "elapsed_ms": result["elapsed_ms"]})
            return {"outcomes": outcomes, "metrics": outcome["metrics"]}

        decided = self.store.decide_subagent_batch(batch["id"], "approved", runner)
        self.assertEqual(decided["status"], "partially_failed")
        self.assertIn("done A", decided["result"])
        self.assertIn("Failed: RuntimeError: nope", decided["result"])
        self.assertEqual(decided["metrics"]["tasks"], 3)
        self.assertTrue(decided["metrics"]["measured"])
        by_desc = {s["description"]: s for s in self.store.data["subagents"]}
        self.assertEqual(by_desc["A"]["status"], "completed")
        self.assertEqual(by_desc["B"]["status"], "failed")
        self.assertIn("elapsed_ms", by_desc["A"])
        stats = self.store.stats()
        self.assertEqual(stats["subagents_completed"], 2)
        self.assertEqual(stats["subagents_failed"], 1)
        self.assertEqual(stats["pending_approvals"], 0)

    def test_whole_batch_runner_failure_is_honest(self):
        batch = self.store.delegate_subagent_batch(["A", "B"])

        def boom(_children):
            raise RuntimeError("no key")

        decided = self.store.decide_subagent_batch(batch["id"], "approved", boom)
        self.assertEqual(decided["status"], "failed")
        self.assertTrue(
            all("no key" in s["error"] for s in self.store.data["subagents"])
        )

    def test_execute_tool_batch(self):
        out = json.loads(
            execute_tool(
                self.store,
                "delegate_parallel_subagents",
                {"tasks": ["A", "B"], "context": "c"},
            )
        )
        self.assertEqual(out["pending_approval"]["type"], "subagent_batch")
        failed = execute_tool(
            self.store, "delegate_parallel_subagents", {"tasks": ["one"]}
        )
        self.assertIn("failed", failed)


class AcceleratorConfigTests(unittest.TestCase):
    def test_defaults_and_health(self):
        cfg = load_config({})
        self.assertTrue(cfg.accelerator_enabled)
        self.assertEqual(cfg.accelerator_max_parallel, 4)
        self.assertEqual(cfg.search_cache_ttl_s, 300.0)
        health = cfg.public_health()
        self.assertEqual(health["accelerator"]["max_parallel"], 4)

    def test_env_overrides_and_clamps(self):
        cfg = load_config(
            {
                "AURA_ACCELERATOR": "off",
                "AURA_ACCELERATOR_MAX_PARALLEL": "99",
                "AURA_SEARCH_CACHE_TTL_S": "99999",
                "AURA_SEARCH_CACHE_MAX_ENTRIES": "0",
            }
        )
        self.assertFalse(cfg.accelerator_enabled)
        self.assertEqual(cfg.accelerator_max_parallel, 8)
        self.assertEqual(cfg.search_cache_ttl_s, 3600.0)
        self.assertEqual(cfg.search_cache_max_entries, 1)
        bad = load_config({"AURA_ACCELERATOR_MAX_PARALLEL": "abc"})
        self.assertEqual(bad.accelerator_max_parallel, 4)


if __name__ == "__main__":
    unittest.main()
