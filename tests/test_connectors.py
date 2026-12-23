"""Connector framework: BYOK stubs, approval cards, honest not-connected.

No real credentials and no network: the point is that nothing here
can claim to be connected or executed.
"""
import json
import tempfile
import unittest
from pathlib import Path

from aura.connectors import (
    CONNECTORS,
    ConnectorNotConnected,
    connector_summary,
    execute_connector_action,
    get_connector,
    list_connectors,
    sanitize_params,
    validate_action,
)
from aura.core import SUBAGENT_TOOL_NAMES, TOOLS, Store, execute_tool

EXPECTED_IDS = {
    "gmail", "outlook_mail", "imap_smtp",
    "google_calendar", "outlook_calendar", "caldav",
    "google_drive", "onedrive", "dropbox", "local_files",
    "notion", "google_sheets", "airtable", "todoist", "trello",
    "github", "gitlab",
    "slack", "discord", "telegram", "whatsapp",
    "linkedin", "x_twitter", "youtube", "meta_social", "tiktok",
    "stripe", "paypal", "gumroad", "shopify",
    "places_maps", "weather", "rss",
    "webhook_rest", "mcp_server",
}


class RegistryTest(unittest.TestCase):
    def test_registry_covers_expected_connectors(self):
        self.assertEqual({c.id for c in CONNECTORS}, EXPECTED_IDS)
        self.assertGreaterEqual(len(CONNECTORS), 30)

    def test_every_connector_has_actions_and_byok_env(self):
        for spec in CONNECTORS:
            self.assertTrue(spec.actions, spec.id)
            self.assertTrue(spec.env_vars, spec.id)
            self.assertTrue(spec.setup_hint, spec.id)
            names = [a.name for a in spec.actions]
            self.assertEqual(len(names), len(set(names)), spec.id)

    def test_risk_and_approval_policy(self):
        for spec in CONNECTORS:
            for action in spec.actions:
                self.assertIn(action.risk, ("read", "write", "sensitive"))
                if action.risk in ("write", "sensitive"):
                    self.assertTrue(action.approval_required, (spec.id, action.name))
                if action.requires_verification:
                    self.assertEqual(action.risk, "sensitive")
        # Sending/publishing/deleting/money is never a mere "read".
        self.assertEqual(get_connector("gmail").action("send_message").risk, "sensitive")
        self.assertEqual(get_connector("linkedin").action("publish_post").risk, "sensitive")
        self.assertTrue(get_connector("stripe").action("refund_payment").requires_verification)
        self.assertTrue(get_connector("paypal").action("send_payout").requires_verification)

    def test_status_honest_without_credentials(self):
        for item in list_connectors(env={}):
            self.assertEqual(item["status"], "not_connected", item["id"])
            self.assertFalse(item["connected"])
            self.assertFalse(item["live_verified"])
            if item["id"] in ("gmail", "google_calendar"):
                # Implemented read-only, but unverified/not connected.
                self.assertTrue(item["implemented_readonly"], item["id"])
            else:
                self.assertFalse(item["implemented"], item["id"])
                for action in item["actions"]:
                    self.assertFalse(action["implemented"], item["id"])
        summary = connector_summary(env={})
        self.assertEqual(summary["connected"], 0)
        self.assertEqual(summary["implemented_readonly"], 2)
        self.assertEqual(summary["not_connected"], summary["total"])

    def test_credentials_present_is_still_not_connected(self):
        env = {"GITHUB_TOKEN": "test-value-not-a-real-token"}
        item = get_connector("github").public(env)
        self.assertEqual(item["status"], "credentials_present_unverified")
        self.assertFalse(item["connected"])
        # The value itself must never appear in a public payload.
        self.assertNotIn("test-value-not-a-real-token", json.dumps(item))
        self.assertNotIn("test-value-not-a-real-token", json.dumps(list_connectors(env)))

    def test_partial_credentials_stay_not_connected(self):
        env = {"GOOGLE_OAUTH_CLIENT_ID": "x"}  # secret + refresh token missing
        self.assertEqual(get_connector("gmail").status(env), "not_connected")

    def test_unknown_connector_or_action(self):
        with self.assertRaises(ValueError):
            get_connector("nope")
        with self.assertRaises(ValueError):
            validate_action("gmail", "teleport", {})

    def test_execute_refuses_stubs_honestly(self):
        with self.assertRaises(ConnectorNotConnected) as ctx:
            execute_connector_action(
                "gmail", "send_message",
                {"to": "a@example.com", "subject": "hi", "body": "hello"}, env={},
            )
        self.assertIn("not implemented", str(ctx.exception))
        self.assertIn("Nothing was executed", str(ctx.exception))
        # Even with credentials present, a stub must not execute.
        with self.assertRaises(ConnectorNotConnected):
            execute_connector_action(
                "github", "create_issue", {"repo": "o/r", "title": "t"},
                env={"GITHUB_TOKEN": "test-value"},
            )


class ParamsTest(unittest.TestCase):
    def test_required_params_enforced(self):
        with self.assertRaises(ValueError):
            validate_action("gmail", "send_message", {"to": "a@example.com"})
        plan = validate_action(
            "gmail", "send_message",
            {"to": "a@example.com", "subject": "s", "body": "b"},
        )
        self.assertTrue(plan["approval_required"])
        self.assertFalse(plan["connected"])
        self.assertFalse(plan["implemented"])

    def test_credential_params_refused(self):
        for params in (
            {"api_key": "x"},
            {"access_token": "x"},
            {"nested": {"password": "x"}},
            {"Authorization": "Bearer x"},
            {"client_secret": "x"},
        ):
            with self.assertRaises(ValueError):
                sanitize_params(params)

    def test_params_capped_and_typed(self):
        clean = sanitize_params({"text": "x" * 5000, "count": 3, "ok": True})
        self.assertEqual(len(clean["text"]), 2000)
        self.assertEqual(clean["count"], 3)
        with self.assertRaises(ValueError):
            sanitize_params({"bad": object()})
        with self.assertRaises(ValueError):
            sanitize_params(["not", "a", "dict"])


class ConnectorApprovalStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_file = Path(self.tmp.name) / "data.json"
        self.store = Store(self.data_file)

    def tearDown(self):
        self.tmp.cleanup()

    def propose_gmail(self):
        return self.store.propose_connector_action(
            "gmail", "send_message",
            {"to": "a@example.com", "subject": "Dziękuję", "body": "Cześć!"},
        )

    def test_proposal_is_pending_card_not_executed(self):
        card = self.propose_gmail()
        self.assertEqual(card["type"], "connector_action")
        self.assertEqual(card["status"], "pending_approval")
        self.assertFalse(card["executed"])
        self.assertFalse(card["connected"])
        self.assertIn("not implemented", card["details"])
        self.assertEqual(self.store.stats()["connector_actions_pending"], 1)
        self.assertEqual(self.store.stats()["pending_approvals"], 1)

    def test_approval_records_but_never_executes(self):
        card = self.propose_gmail()
        decided = self.store.decide_connector_action(card["id"], "approved")
        self.assertEqual(decided["status"], "approved_not_executed")
        self.assertFalse(decided["executed"])
        on_disk = json.loads(self.data_file.read_text(encoding="utf-8"))
        self.assertEqual(
            on_disk["connector_actions"][0]["status"], "approved_not_executed"
        )
        self.assertEqual(
            self.store.stats()["connector_actions_approved_not_executed"], 1
        )

    def test_rejection_and_double_decision(self):
        card = self.propose_gmail()
        decided = self.store.decide_connector_action(card["id"], "rejected")
        self.assertEqual(decided["status"], "rejected")
        with self.assertRaises(ValueError):
            self.store.decide_connector_action(card["id"], "approved")
        with self.assertRaises(KeyError):
            self.store.decide_connector_action("missing", "approved")

    def test_money_action_card_requires_verification(self):
        card = self.store.propose_connector_action(
            "stripe", "refund_payment", {"payment_id": "pi_test"}
        )
        self.assertTrue(card["requires_verification"])
        self.assertEqual(card["risk"], "sensitive")

    def test_credential_params_never_stored(self):
        with self.assertRaises(ValueError):
            self.store.propose_connector_action(
                "github", "create_issue",
                {"repo": "o/r", "title": "t", "access_token": "secret-value"},
            )
        self.assertEqual(self.store.data["connector_actions"], [])


class ConnectorToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "data.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_tools_registered(self):
        names = {t["function"]["name"] for t in TOOLS}
        self.assertIn("list_connectors", names)
        self.assertIn("propose_connector_action", names)
        # Subagent may only list (read-only), never propose.
        self.assertIn("list_connectors", SUBAGENT_TOOL_NAMES)
        self.assertNotIn("propose_connector_action", SUBAGENT_TOOL_NAMES)

    def test_list_connectors_tool_is_honest(self):
        result = execute_tool(self.store, "list_connectors", {})
        self.assertIn("implemented READ-ONLY", result)
        self.assertIn("unverified live", result)
        self.assertIn("0 connected", result)
        self.assertIn("gmail", result)
        filtered = execute_tool(self.store, "list_connectors", {"category": "email"})
        self.assertIn("gmail", filtered)
        self.assertNotIn("stripe", filtered)

    def test_propose_tool_returns_approval_card(self):
        result = execute_tool(
            self.store, "propose_connector_action",
            {"connector_id": "github", "action": "create_issue",
             "params": {"repo": "o/r", "title": "Bug"}},
        )
        card = json.loads(result)["pending_approval"]
        self.assertEqual(card["connector_id"], "github")
        self.assertEqual(card["status"], "pending_approval")
        bad = execute_tool(
            self.store, "propose_connector_action",
            {"connector_id": "nope", "action": "x", "params": {}},
        )
        self.assertIn("failed", bad)


if __name__ == "__main__":
    unittest.main()
