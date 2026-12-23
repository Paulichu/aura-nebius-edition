import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aura.core import Store, execute_tool, parse_duckduckgo, parse_tavily


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data.json"
        self.store = Store(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_store_starts_empty(self):
        self.assertEqual(
            self.store.data,
            {"memory": [], "tasks": [], "approvals": [], "subagents": [], "subagent_batches": [], "verifications": [], "connector_actions": [], "schedules": [], "schedule_events": []},
        )
        self.assertEqual(self.store.get_memory(), "No facts stored yet.")

    def test_memory_persists_and_reloads(self):
        self.assertIn("Saved", self.store.save_memory("Likes cobalt"))
        self.assertEqual(self.store.save_memory("  "), "Nothing saved: empty fact.")
        reloaded = Store(self.path)
        self.assertEqual(reloaded.data["memory"], ["Likes cobalt"])

    def test_approval_only_records_decision(self):
        task = self.store.propose_action("email", "Send a hello email", "to a friend")
        self.assertEqual(task["status"], "pending_approval")
        decided = self.store.decide(task["id"], "approved")
        self.assertEqual(decided["status"], "approved")
        self.assertEqual(len(self.store.data["approvals"]), 1)
        with self.assertRaises(ValueError):
            self.store.decide(task["id"], "rejected")

    def test_decide_errors(self):
        with self.assertRaises(KeyError):
            self.store.decide("missing", "approved")
        task = self.store.propose_action("other", "x")
        with self.assertRaises(ValueError):
            self.store.decide(task["id"], "maybe")

    def test_corrupt_data_file_starts_empty(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(Store(self.path).data["memory"], [])


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "data.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_execute_tools(self):
        self.assertIn("Saved", execute_tool(self.store, "save_memory", {"fact": "Fact A"}))
        self.assertIn("Fact A", execute_tool(self.store, "get_memory", {}))
        out = json.loads(
            execute_tool(self.store, "propose_action", {"action_type": "payment", "description": "Pay"})
        )
        self.assertEqual(out["pending_approval"]["status"], "pending_approval")
        self.assertEqual(execute_tool(self.store, "nope", {}), "Unknown tool: nope")

    def test_web_search_uses_injected_fn_and_rejects_empty(self):
        self.assertEqual(
            execute_tool(self.store, "web_search", {"query": "  "}, search_fn=lambda q: "x"),
            "Search failed: empty query.",
        )
        self.assertEqual(
            execute_tool(self.store, "web_search", {"query": "nebius"}, search_fn=lambda q: f"hit:{q}"),
            "hit:nebius",
        )


class SearchParsingTests(unittest.TestCase):
    def test_parse_tavily_with_sources(self):
        text = parse_tavily(
            {
                "answer": "Short answer",
                "results": [
                    {"title": "Doc", "url": "https://example.com", "content": "Body"},
                    {"title": "", "url": "", "content": ""},
                ],
            },
            "q",
        )
        self.assertIn("Summary: Short answer", text)
        self.assertIn("[source: https://example.com]", text)

    def test_parse_tavily_empty(self):
        self.assertIn("No Tavily results", parse_tavily({}, "q"))

    def test_parse_duckduckgo(self):
        text = parse_duckduckgo(
            {"AbstractText": "Abstract", "RelatedTopics": [{"Text": "Topic"}, {"x": 1}]}, "q"
        )
        self.assertIn("Abstract", text)
        self.assertIn("Topic", text)
        self.assertIn("No instant answer", parse_duckduckgo({}, "q"))


if __name__ == "__main__":
    unittest.main()


class PolishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "data.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_memory_dedupes_and_caps(self):
        self.store.save_memory("Cobalt")
        self.assertIn("Already", self.store.save_memory("Cobalt"))
        self.assertEqual(self.store.data["memory"], ["Cobalt"])
        self.store.save_memory("x" * 900)
        self.assertEqual(len(self.store.data["memory"][-1]), 500)

    def test_clear_memory_and_stats(self):
        self.store.save_memory("A")
        task = self.store.propose_action("email", "Hi")
        self.assertEqual(self.store.stats()["pending_approvals"], 1)
        self.store.decide(task["id"], "rejected")
        stats = self.store.stats()
        self.assertEqual((stats["memory_items"], stats["rejected"]), (1, 1))
        self.assertEqual(self.store.clear_memory(), 1)
        self.assertEqual(self.store.stats()["memory_items"], 0)

    def test_propose_action_sanitises_type_and_text(self):
        task = self.store.propose_action("hack", "  " + "y" * 900, "d" * 2000)
        self.assertEqual(task["type"], "other")
        self.assertEqual(len(task["description"]), 500)
        self.assertEqual(len(task["details"]), 1000)
        empty = self.store.propose_action("email", "   ")
        self.assertEqual(empty["description"], "Unspecified action")
