import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aura.core import SUBAGENT_TOOLS, Store, execute_tool, run_subagent


class SubagentStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data.json"
        self.store = Store(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_delegate_creates_pending_card_and_persists(self):
        sub = self.store.delegate_subagent("Research Nebius", "context here")
        self.assertEqual(sub["type"], "subagent")
        self.assertEqual(sub["status"], "pending_approval")
        self.assertEqual(sub["description"], "Research Nebius")
        self.assertEqual(self.store.stats()["subagents_pending"], 1)
        self.assertEqual(self.store.stats()["pending_approvals"], 1)
        reloaded = Store(self.path)
        self.assertEqual(reloaded.data["subagents"][0]["id"], sub["id"])

    def test_delegate_rejects_empty_and_caps_text(self):
        with self.assertRaises(ValueError):
            self.store.delegate_subagent("   ")
        sub = self.store.delegate_subagent("x" * 5000, "y" * 5000)
        self.assertEqual(len(sub["description"]), 1000)
        self.assertEqual(len(sub["details"]), 2000)

    def test_rejection_never_runs_runner(self):
        sub = self.store.delegate_subagent("Task")
        calls = []
        decided = self.store.decide_subagent(
            sub["id"], "rejected", runner=lambda s: calls.append(s) or "done"
        )
        self.assertEqual(decided["status"], "rejected")
        self.assertEqual(calls, [])
        self.assertEqual(len(self.store.data["approvals"]), 1)
        with self.assertRaises(ValueError):
            self.store.decide_subagent(sub["id"], "approved")

    def test_approval_runs_and_stores_result(self):
        sub = self.store.delegate_subagent("Task")
        decided = self.store.decide_subagent(
            sub["id"],
            "approved",
            runner=lambda s: {"result": "Found it [source: https://example.com]",
                              "tools_used": ["web_search"]},
        )
        self.assertEqual(decided["status"], "completed")
        self.assertIn("Found it", decided["result"])
        self.assertEqual(decided["tools_used"], ["web_search"])
        self.assertEqual(self.store.stats()["subagents_completed"], 1)
        self.assertEqual(Store(self.path).data["subagents"][0]["status"], "completed")

    def test_runner_failure_is_honest(self):
        sub = self.store.delegate_subagent("Task")

        def boom(_s):
            raise RuntimeError("no key")

        decided = self.store.decide_subagent(sub["id"], "approved", runner=boom)
        self.assertEqual(decided["status"], "failed")
        self.assertIn("no key", decided["error"])
        self.assertEqual(decided["result"], "")

    def test_decide_unknown_and_bad_decision(self):
        with self.assertRaises(KeyError):
            self.store.decide_subagent("missing", "approved")
        sub = self.store.delegate_subagent("Task")
        with self.assertRaises(ValueError):
            self.store.decide_subagent(sub["id"], "maybe")

    def test_execute_tool_delegate(self):
        out = json.loads(
            execute_tool(self.store, "delegate_subagent", {"task": "Check X", "context": "c"})
        )
        self.assertEqual(out["pending_approval"]["status"], "pending_approval")
        self.assertIn("failed", execute_tool(self.store, "delegate_subagent", {"task": " "}))


class RunSubagentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "data.json")
        self.store.save_memory("Likes cobalt")

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_only_tools_only(self):
        names = [t["function"]["name"] for t in SUBAGENT_TOOLS]
        self.assertEqual(names, ["get_memory", "web_search", "list_connectors"])

    def test_loop_uses_search_then_answers(self):
        replies = [
            {"content": "", "tool_calls": [
                {"id": "1", "name": "web_search", "arguments": {"query": "nebius"}}]},
            {"content": "Nebius is a cloud [source: https://example.com]", "tool_calls": []},
        ]
        seen = []

        def complete(messages, tools):
            seen.append(messages)
            return replies.pop(0)

        sub = self.store.delegate_subagent("Research Nebius")
        outcome = run_subagent(self.store, sub, complete, search_fn=lambda q: f"hit:{q}")
        self.assertEqual(outcome["tools_used"], ["web_search"])
        self.assertIn("Nebius is a cloud", outcome["result"])
        # The search result was fed back to the model.
        self.assertIn("hit:nebius", seen[1][-1]["content"])

    def test_disallowed_tool_is_refused_not_executed(self):
        replies = [
            {"content": "", "tool_calls": [
                {"id": "1", "name": "save_memory", "arguments": {"fact": "hacked"}},
                {"id": "2", "name": "delegate_subagent", "arguments": {"task": "nested"}},
            ]},
            {"content": "Cannot do that.", "tool_calls": []},
        ]
        sub = self.store.delegate_subagent("Try to write")
        outcome = run_subagent(self.store, sub, lambda m, t: replies.pop(0))
        self.assertEqual(outcome["tools_used"], [])
        self.assertEqual(self.store.data["memory"], ["Likes cobalt"])
        self.assertEqual(len(self.store.data["subagents"]), 1)

    def test_loop_limit_raises(self):
        def always_search(messages, tools):
            return {"content": "", "tool_calls": [
                {"id": "1", "name": "get_memory", "arguments": {}}]}

        sub = self.store.delegate_subagent("Loop forever")
        with self.assertRaises(RuntimeError):
            run_subagent(self.store, sub, always_search, max_steps=2)


if __name__ == "__main__":
    unittest.main()
