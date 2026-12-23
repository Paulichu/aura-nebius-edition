"""Real Gmail/Calendar read-only connectors: fully mocked, no network.

Fake BYOK values only. The transport double records requests so tests
can prove: refresh-token OAuth, Bearer use, read-only endpoints only,
secret values never leak into results/errors, honest failures.
"""
import base64
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from aura.connectors import (
    ConnectorNotConnected,
    connector_summary,
    execute_connector_action,
    get_connector,
    list_connectors,
    verify_connector,
)
from aura.core import SUBAGENT_TOOL_NAMES, TOOLS, Store, execute_tool
from aura.google_connectors import (
    GmailReadOnly,
    GoogleCalendarReadOnly,
    GoogleConnectorError,
    GoogleNotConfigured,
    missing_env,
)

ENV = {
    "GOOGLE_OAUTH_CLIENT_ID": "fake-client-id",
    "GOOGLE_OAUTH_CLIENT_SECRET": "fake-client-secret",
    "GMAIL_OAUTH_REFRESH_TOKEN": "fake-gmail-refresh",
    "GCAL_OAUTH_REFRESH_TOKEN": "fake-gcal-refresh",
}
SECRETS = list(ENV.values()) + ["fake-access-token"]


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class FakeGoogle:
    """Transport double routing token + Gmail + Calendar endpoints."""

    def __init__(self, fail_token=False, fail_api=False):
        self.calls = []
        self.fail_token = fail_token
        self.fail_api = fail_api

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, dict(headers), body))
        if url == "https://oauth2.googleapis.com/token":
            form = urllib.parse.parse_qs(body.decode())
            assert form["grant_type"] == ["refresh_token"]
            if self.fail_token:
                return 400, {"error": "invalid_grant",
                             "error_description": "Token has been expired or revoked."}
            return 200, {"access_token": "fake-access-token", "expires_in": 3600}
        assert headers.get("Authorization") == "Bearer fake-access-token", headers
        assert method == "GET", "read-only connectors must never write"
        if self.fail_api:
            return 403, {"error": {"message": "Insufficient Permission",
                                   "status": "PERMISSION_DENIED"}}
        if url.endswith("/profile"):
            return 200, {"emailAddress": "owner@example.com", "messagesTotal": 42}
        if "/messages?" in url:
            return 200, {"messages": [{"id": "msg1"}, {"id": "msg2"}],
                         "resultSizeEstimate": 2}
        if "/messages/msg1?" in url and "format=metadata" in url:
            return 200, self._message("msg1", "Invoice", "Snippet one")
        if "/messages/msg2?" in url and "format=metadata" in url:
            return 200, self._message("msg2", "Hello", "Snippet two", unread=True)
        if "/messages/msg1?" in url and "format=full" in url:
            msg = self._message("msg1", "Invoice", "Snippet one")
            msg["payload"]["mimeType"] = "multipart/mixed"
            msg["payload"]["parts"] = [
                {"mimeType": "text/plain",
                 "body": {"data": b64("Dzień dobry, faktura w załączniku.")}},
                {"mimeType": "application/pdf", "filename": "f.pdf",
                 "body": {"attachmentId": "att1", "size": 123}},
            ]
            return 200, msg
        if "/calendarList?" in url:
            return 200, {"items": [
                {"id": "owner@example.com", "summary": "Paula",
                 "primary": True, "accessRole": "owner",
                 "timeZone": "Europe/Berlin"},
                {"id": "work@group.calendar.google.com", "summary": "Work",
                 "accessRole": "reader", "timeZone": "Europe/Berlin"},
            ]}
        if "/calendars/primary/events?" in url:
            return 200, {"items": [{
                "id": "ev1", "summary": "Dentist", "status": "confirmed",
                "location": "Monheim",
                "start": {"dateTime": "2026-12-23T09:00:00+01:00"},
                "end": {"dateTime": "2026-12-23T09:30:00+01:00"},
                "attendees": [{"email": "a@example.com"},
                              {"email": "b@example.com"}],
                "htmlLink": "https://calendar.google.com/event?eid=ev1",
            }]}
        raise AssertionError(f"unexpected URL: {url}")

    @staticmethod
    def _message(mid, subject, snippet, unread=False):
        return {
            "id": mid, "threadId": "thr-" + mid, "snippet": snippet,
            "labelIds": ["INBOX"] + (["UNREAD"] if unread else []),
            "payload": {"headers": [
                {"name": "From", "value": "Sender <s@example.com>"},
                {"name": "To", "value": "owner@example.com"},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": "Tue, 22 Dec 2026 10:00:00 +0100"},
            ]},
        }


def assert_no_secrets(test, payload):
    text = json.dumps(payload, ensure_ascii=False)
    for secret in SECRETS:
        test.assertNotIn(secret, text)


class GmailReadOnlyTest(unittest.TestCase):
    def test_search_messages_mocked(self):
        fake = FakeGoogle()
        result = GmailReadOnly(env=ENV, transport=fake).search_messages("invoice", 5)
        self.assertTrue(result["read_only"])
        self.assertEqual(result["result_count"], 2)
        self.assertEqual(result["messages"][0]["subject"], "Invoice")
        self.assertTrue(result["messages"][1]["unread"])
        # One token refresh, then list + 2 metadata GETs, all read-only.
        self.assertEqual([c[0] for c in fake.calls], ["POST", "GET", "GET", "GET"])
        self.assertIn("q=invoice", fake.calls[1][1])
        assert_no_secrets(self, result)

    def test_read_message_extracts_text_skips_attachment(self):
        result = GmailReadOnly(env=ENV, transport=FakeGoogle()).read_message("msg1")
        self.assertIn("faktura", result["body_text"])
        self.assertFalse(result["attachments_downloaded"])
        self.assertFalse(result["body_truncated"])
        assert_no_secrets(self, result)

    def test_read_message_rejects_bad_id(self):
        with self.assertRaises(ValueError):
            GmailReadOnly(env=ENV, transport=FakeGoogle()).read_message("../profile")

    def test_verify_probe_does_not_return_account_address(self):
        result = GmailReadOnly(env=ENV, transport=FakeGoogle()).verify()
        self.assertTrue(result["verified_live"])
        self.assertEqual(result["messages_total"], 42)
        self.assertNotIn("owner@example.com", json.dumps(result))
        assert_no_secrets(self, result)


class CalendarReadOnlyTest(unittest.TestCase):
    def test_list_calendars_and_events_mocked(self):
        fake = FakeGoogle()
        cal = GoogleCalendarReadOnly(env=ENV, transport=fake)
        calendars = cal.list_calendars()
        self.assertEqual(calendars["result_count"], 2)
        self.assertTrue(calendars["calendars"][0]["primary"])
        events = cal.list_events(time_min="2026-12-23T00:00:00Z", max_results=5)
        self.assertEqual(events["events"][0]["summary"], "Dentist")
        self.assertEqual(events["events"][0]["attendee_count"], 2)
        # Attendee e-mails are counted, never returned.
        self.assertNotIn("a@example.com", json.dumps(events))
        # Access token cached across calls: single token POST.
        token_calls = [c for c in fake.calls if "oauth2.googleapis.com" in c[1]]
        self.assertEqual(len(token_calls), 1)
        assert_no_secrets(self, events)

    def test_verify_probe(self):
        result = GoogleCalendarReadOnly(env=ENV, transport=FakeGoogle()).verify()
        self.assertTrue(result["verified_live"])
        self.assertEqual(result["calendars_visible_at_least"], 2)
        assert_no_secrets(self, result)

    def test_bad_calendar_id_and_datetime_refused(self):
        cal = GoogleCalendarReadOnly(env=ENV, transport=FakeGoogle())
        with self.assertRaises(ValueError):
            cal.list_events(calendar_id="../../etc")
        with self.assertRaises(ValueError):
            cal.list_events(time_min="not-a-date")


class HonestFailureTest(unittest.TestCase):
    def test_missing_env_names_only_no_attempt(self):
        fake = FakeGoogle()
        with self.assertRaises(GoogleNotConfigured) as ctx:
            GmailReadOnly(env={}, transport=fake).search_messages("x")
        self.assertIn("GMAIL_OAUTH_REFRESH_TOKEN", str(ctx.exception))
        self.assertEqual(fake.calls, [])  # nothing attempted
        self.assertEqual(
            missing_env("google_calendar", ENV), [])
        shared = {k: v for k, v in ENV.items() if "REFRESH" not in k}
        shared["GOOGLE_OAUTH_REFRESH_TOKEN"] = "fake-shared-refresh"
        self.assertEqual(missing_env("gmail", shared), [])
        self.assertEqual(missing_env("google_calendar", shared), [])

    def test_token_failure_honest_no_secrets(self):
        with self.assertRaises(GoogleConnectorError) as ctx:
            GmailReadOnly(env=ENV, transport=FakeGoogle(fail_token=True)).verify()
        self.assertIn("token refresh failed", str(ctx.exception))
        for secret in SECRETS:
            self.assertNotIn(secret, str(ctx.exception))

    def test_api_failure_honest(self):
        with self.assertRaises(GoogleConnectorError) as ctx:
            GoogleCalendarReadOnly(
                env=ENV, transport=FakeGoogle(fail_api=True)).list_events()
        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertIn("Insufficient Permission", str(ctx.exception))


class RegistryIntegrationTest(unittest.TestCase):
    def test_gmail_calendar_implemented_readonly_others_stub(self):
        for cid, reads in (("gmail", {"search_messages", "read_message"}),
                           ("google_calendar", {"list_calendars", "list_events"})):
            spec = get_connector(cid)
            self.assertTrue(spec.implemented_readonly, cid)
            for action in spec.actions:
                self.assertEqual(action.implemented, action.name in reads,
                                 (cid, action.name))
                if action.implemented:
                    self.assertEqual(action.risk, "read")
            public = spec.public(ENV)
            self.assertTrue(public["implemented_readonly"])
            self.assertFalse(public["connected"])       # unverified live
            self.assertFalse(public["live_verified"])
            self.assertEqual(public["status"], "credentials_present_unverified")
            assert_no_secrets(self, public)
        summary = connector_summary(env=ENV)
        self.assertEqual(summary["implemented_readonly"], 2)
        self.assertEqual(summary["stubs"], summary["total"] - 2)
        self.assertEqual(summary["connected"], 0)  # standing claim stays 0
        for item in list_connectors(env={}):
            if item["id"] not in ("gmail", "google_calendar"):
                self.assertFalse(item["implemented"], item["id"])

    def test_execute_dispatch_readonly_only(self):
        result = execute_connector_action(
            "gmail", "search_messages", {"query": "invoice"},
            env=ENV, transport=FakeGoogle())
        self.assertTrue(result["executed"])
        self.assertEqual(result["result_count"], 2)
        result = execute_connector_action(
            "google_calendar", "list_events", {}, env=ENV, transport=FakeGoogle())
        self.assertEqual(result["events"][0]["summary"], "Dentist")
        # Write/sensitive stay stubs even with credentials present.
        for cid, action, params in (
            ("gmail", "send_message",
             {"to": "a@example.com", "subject": "s", "body": "b"}),
            ("gmail", "create_draft",
             {"to": "a@example.com", "subject": "s", "body": "b"}),
            ("google_calendar", "create_event",
             {"title": "t", "starts_at": "2026-12-23T09:00:00Z"}),
            ("google_calendar", "delete_event", {"event_id": "ev1"}),
        ):
            with self.assertRaises(ConnectorNotConnected):
                execute_connector_action(cid, action, params,
                                         env=ENV, transport=FakeGoogle())
        # Missing BYOK env: honest refusal, no fake result.
        with self.assertRaises(ConnectorNotConnected) as ctx:
            execute_connector_action("gmail", "search_messages",
                                     {"query": "x"}, env={},
                                     transport=FakeGoogle())
        self.assertIn("not configured", str(ctx.exception))

    def test_verify_connector_probe_and_stub_refusal(self):
        result = verify_connector("gmail", env=ENV, transport=FakeGoogle())
        self.assertTrue(result["verified_live"])
        with self.assertRaises(ConnectorNotConnected):
            verify_connector("github", env={"GITHUB_TOKEN": "x"},
                             transport=FakeGoogle())
        with self.assertRaises(ConnectorNotConnected):
            verify_connector("gmail", env={}, transport=FakeGoogle())


class ToolIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "data.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_tools_registered_main_only(self):
        names = {t["function"]["name"] for t in TOOLS}
        for name in ("gmail_search", "gmail_read",
                     "calendar_list_calendars", "calendar_list_events"):
            self.assertIn(name, names)
            # Owner's mail/calendar stay out of delegated subagents.
            self.assertNotIn(name, SUBAGENT_TOOL_NAMES)

    def test_gmail_search_tool_mocked(self):
        result = execute_tool(
            self.store, "gmail_search", {"query": "invoice"},
            connector_env=ENV, connector_transport=FakeGoogle())
        payload = json.loads(result)
        self.assertEqual(payload["messages"][0]["subject"], "Invoice")
        assert_no_secrets(self, payload)

    def test_calendar_tool_honest_failure_without_credentials(self):
        result = execute_tool(
            self.store, "calendar_list_events", {},
            connector_env={}, connector_transport=FakeGoogle())
        self.assertIn("failed honestly", result)
        self.assertIn("not configured", result)

    def test_list_connectors_tool_honest(self):
        result = execute_tool(self.store, "list_connectors", {})
        self.assertIn("implemented READ-ONLY", result)
        self.assertIn("unverified live", result)
        self.assertIn("0 connected", result)


if __name__ == "__main__":
    unittest.main()
