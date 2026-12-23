"""Connector framework for Aura — Nebius Edition (BYOK).

A broad, extensible registry of connectors (email, calendar, drive,
code, messaging, social, productivity, commerce, generic APIs) with a
uniform shape: how the owner authenticates with their OWN credentials
(BYOK, environment variables only), which actions exist, how risky
each action is, and whether it needs an approval card (and, for money
movement, a fresh IrisVerify-style verification receipt).

Honest scope — read this before believing any status:

- Gmail and Google Calendar have REAL read-only implementations
  (``aura/google_connectors.py``: search/read messages, list
  calendars/events) behind BYOK OAuth refresh tokens with read-only
  scopes. Their write/sensitive actions (send, draft, create, delete)
  have no code path and remain approval-card stubs.
- The other 33 connectors are STUBS. Nothing is sent, published,
  uploaded or paid through any connector in this edition.
- Status is never "connected" from credential presence. With no
  credentials it is "not_connected"; with BYOK credentials in .env it
  is "credentials_present_unverified" until the owner explicitly runs
  the live read-only probe (``POST /connectors/{id}/verify``) and it
  succeeds. That proof is returned to the caller, not persisted as a
  standing claim, so the registry summary still reports connected: 0.
- Credentials are read from environment variables on the backend
  only. They are never accepted from the browser or chat, never
  stored in data.json, and public status payloads contain only
  variable NAMES and a present/absent flag — never values.
- Proposing a connector action only creates an approval card.
  Approving records the decision ("approved_not_executed") and
  executes nothing. Implemented read-only actions run only when the
  owner/Aura explicitly invokes them (tool or execute endpoint).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

# Action risk levels. "read" changes nothing outside; "write" creates
# or modifies; "sensitive" sends, publishes, shares, deletes or moves
# money. Write and sensitive always need an approval card.
RISK_READ = "read"
RISK_WRITE = "write"
RISK_SENSITIVE = "sensitive"
RISKS = (RISK_READ, RISK_WRITE, RISK_SENSITIVE)

STATUS_NOT_CONNECTED = "not_connected"
STATUS_CREDENTIALS_UNVERIFIED = "credentials_present_unverified"
STATUS_NO_CREDENTIALS_NEEDED = "no_credentials_configured"


@dataclass(frozen=True)
class ActionSpec:
    """One action a connector would offer once really implemented."""

    name: str
    risk: str
    description: str
    required_params: Tuple[str, ...] = ()
    # Money movement additionally requires a recent IrisVerify-style
    # verification receipt before approval (same gate as payments).
    requires_verification: bool = False
    # True only for real read-only implementations (Gmail/Calendar).
    implemented: bool = False

    @property
    def approval_required(self) -> bool:
        return self.risk in (RISK_WRITE, RISK_SENSITIVE)

    def public(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "risk": self.risk,
            "description": self.description,
            "required_params": list(self.required_params),
            "approval_required": self.approval_required,
            "requires_verification": self.requires_verification,
            "implemented": self.implemented,
        }


@dataclass(frozen=True)
class ConnectorSpec:
    """Static description of one connector (no secrets, ever)."""

    id: str
    name: str
    category: str
    auth_type: str  # oauth2 | api_key | bot_token | app_password | owner_config
    env_vars: Tuple[str, ...]  # BYOK variable names, backend .env only
    setup_hint: str
    actions: Tuple[ActionSpec, ...] = field(default_factory=tuple)
    note: str = ""
    # True when read actions are really implemented (still unverified
    # live until the owner runs the probe with their own credentials).
    implemented_readonly: bool = False

    def action(self, name: str) -> Optional[ActionSpec]:
        return next((a for a in self.actions if a.name == name), None)

    def status(self, env: Mapping[str, str]) -> str:
        if not self.env_vars:
            return STATUS_NO_CREDENTIALS_NEEDED
        if all((env.get(var) or "").strip() for var in self.env_vars):
            # Keys present is NOT proof of a working connection.
            return STATUS_CREDENTIALS_UNVERIFIED
        return STATUS_NOT_CONNECTED

    def public(self, env: Mapping[str, str]) -> Dict[str, Any]:
        """Public status: names and flags only, never credential values."""
        return {
            "id": self.id,
            "name": self.name,
            "category": self.category,
            "auth_type": self.auth_type,
            "status": self.status(env),
            # Never claimed from presence; only a live probe proves it,
            # and that result is not persisted as a standing claim.
            "connected": False,
            "implemented": self.implemented_readonly,
            "implemented_readonly": self.implemented_readonly,
            "live_verified": False,
            "byok_env_vars": [
                {"name": var, "present": bool((env.get(var) or "").strip())}
                for var in self.env_vars
            ],
            "setup_hint": self.setup_hint,
            "note": self.note,
            "actions": [a.public() for a in self.actions],
        }


def _a(name, risk, description, required=(), verification=False, implemented=False):
    return ActionSpec(name, risk, description, tuple(required), verification, implemented)


def _c(cid, name, category, auth, env_vars, hint, actions, note="",
       implemented_readonly=False):
    return ConnectorSpec(cid, name, category, auth, tuple(env_vars), hint,
                         tuple(actions), note, implemented_readonly)


CONNECTORS: Tuple[ConnectorSpec, ...] = (
    # ------------------------------------------------------------ email
    _c("gmail", "Gmail", "email", "oauth2",
       ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GMAIL_OAUTH_REFRESH_TOKEN"),
       "Create your own Google Cloud OAuth app, grant ONLY the gmail.readonly scope, put the refresh token in .env (shared GOOGLE_OAUTH_REFRESH_TOKEN also accepted). Then POST /connectors/gmail/verify for a live read-only check.",
       [_a("search_messages", RISK_READ, "Search messages (real, read-only)", implemented=True),
        _a("read_message", RISK_READ, "Read one message (real, read-only)", ("message_id",), implemented=True),
        _a("create_draft", RISK_WRITE, "Create a draft (not sent) — stub, not implemented", ("to", "subject", "body")),
        _a("send_message", RISK_SENSITIVE, "Send an email — stub, not implemented", ("to", "subject", "body"))],
       note="Read-only implemented (aura/google_connectors.py); unverified live until owner probe succeeds. No send/draft code path.",
       implemented_readonly=True),
    _c("outlook_mail", "Outlook / Microsoft 365 Mail", "email", "oauth2",
       ("MICROSOFT_OAUTH_CLIENT_ID", "MICROSOFT_OAUTH_CLIENT_SECRET", "OUTLOOK_OAUTH_REFRESH_TOKEN"),
       "Register your own Microsoft Entra app with Mail scopes; refresh token in .env.",
       [_a("search_messages", RISK_READ, "Search messages", ("query",)),
        _a("read_message", RISK_READ, "Read one message", ("message_id",)),
        _a("create_draft", RISK_WRITE, "Create a draft (not sent)", ("to", "subject", "body")),
        _a("send_message", RISK_SENSITIVE, "Send an email", ("to", "subject", "body"))]),
    _c("imap_smtp", "IMAP / SMTP (any mailbox)", "email", "app_password",
       ("IMAP_HOST", "IMAP_USERNAME", "IMAP_PASSWORD", "SMTP_HOST"),
       "Use an app password from your mail provider, never your main password; values only in .env.",
       [_a("search_messages", RISK_READ, "Search messages over IMAP", ("query",)),
        _a("read_message", RISK_READ, "Read one message", ("message_id",)),
        _a("send_message", RISK_SENSITIVE, "Send an email over SMTP", ("to", "subject", "body"))]),
    # --------------------------------------------------------- calendar
    _c("google_calendar", "Google Calendar", "calendar", "oauth2",
       ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GCAL_OAUTH_REFRESH_TOKEN"),
       "Same own Google OAuth app as Gmail, grant ONLY the calendar.readonly scope (shared GOOGLE_OAUTH_REFRESH_TOKEN also accepted). Then POST /connectors/google_calendar/verify for a live read-only check.",
       [_a("list_calendars", RISK_READ, "List calendars (real, read-only)", implemented=True),
        _a("list_events", RISK_READ, "List upcoming events (real, read-only)", implemented=True),
        _a("create_event", RISK_WRITE, "Create an event — stub, not implemented", ("title", "starts_at")),
        _a("delete_event", RISK_SENSITIVE, "Delete an event — stub, not implemented", ("event_id",))],
       note="Read-only implemented (aura/google_connectors.py); unverified live until owner probe succeeds. No create/delete code path.",
       implemented_readonly=True),
    _c("outlook_calendar", "Outlook Calendar", "calendar", "oauth2",
       ("MICROSOFT_OAUTH_CLIENT_ID", "MICROSOFT_OAUTH_CLIENT_SECRET", "OUTLOOK_OAUTH_REFRESH_TOKEN"),
       "Own Microsoft Entra app with Calendars scopes.",
       [_a("list_events", RISK_READ, "List upcoming events"),
        _a("create_event", RISK_WRITE, "Create an event", ("title", "starts_at")),
        _a("delete_event", RISK_SENSITIVE, "Delete an event", ("event_id",))]),
    _c("caldav", "CalDAV (generic calendar)", "calendar", "app_password",
       ("CALDAV_URL", "CALDAV_USERNAME", "CALDAV_PASSWORD"),
       "CalDAV server URL + app password in .env (e.g. Nextcloud, iCloud app password).",
       [_a("list_events", RISK_READ, "List upcoming events"),
        _a("create_event", RISK_WRITE, "Create an event", ("title", "starts_at")),
        _a("delete_event", RISK_SENSITIVE, "Delete an event", ("event_id",))]),
    # ------------------------------------------------------------ files
    _c("google_drive", "Google Drive", "files", "oauth2",
       ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GDRIVE_OAUTH_REFRESH_TOKEN"),
       "Own Google OAuth app with Drive scopes; least privilege (drive.file where possible).",
       [_a("search_files", RISK_READ, "Search files", ("query",)),
        _a("read_file", RISK_READ, "Read/download a file", ("file_id",)),
        _a("upload_file", RISK_WRITE, "Upload a file", ("name",)),
        _a("share_file", RISK_SENSITIVE, "Share a file with someone", ("file_id", "email")),
        _a("delete_file", RISK_SENSITIVE, "Delete a file", ("file_id",))]),
    _c("onedrive", "OneDrive", "files", "oauth2",
       ("MICROSOFT_OAUTH_CLIENT_ID", "MICROSOFT_OAUTH_CLIENT_SECRET", "ONEDRIVE_OAUTH_REFRESH_TOKEN"),
       "Own Microsoft Entra app with Files scopes.",
       [_a("search_files", RISK_READ, "Search files", ("query",)),
        _a("read_file", RISK_READ, "Read/download a file", ("file_id",)),
        _a("upload_file", RISK_WRITE, "Upload a file", ("name",)),
        _a("share_file", RISK_SENSITIVE, "Share a file with someone", ("file_id", "email")),
        _a("delete_file", RISK_SENSITIVE, "Delete a file", ("file_id",))]),
    _c("dropbox", "Dropbox", "files", "oauth2",
       ("DROPBOX_ACCESS_TOKEN",),
       "Create your own Dropbox app and a scoped access token; token in .env.",
       [_a("search_files", RISK_READ, "Search files", ("query",)),
        _a("read_file", RISK_READ, "Read/download a file", ("path",)),
        _a("upload_file", RISK_WRITE, "Upload a file", ("path",)),
        _a("share_file", RISK_SENSITIVE, "Create a shared link", ("path",)),
        _a("delete_file", RISK_SENSITIVE, "Delete a file", ("path",))]),
    _c("local_files", "Local files (owner folder)", "files", "owner_config",
       ("AURA_FILES_ROOT",),
       "Point AURA_FILES_ROOT at one folder Aura may use; nothing outside it.",
       [_a("list_files", RISK_READ, "List files in the owner folder"),
        _a("read_file", RISK_READ, "Read a file in the owner folder", ("path",)),
        _a("write_file", RISK_WRITE, "Write a file in the owner folder", ("path", "content")),
        _a("delete_file", RISK_SENSITIVE, "Delete a file in the owner folder", ("path",))],
       note="Path traversal outside AURA_FILES_ROOT must be refused by any real implementation."),
    # ------------------------------------------------------ docs / data
    _c("notion", "Notion", "productivity", "api_key",
       ("NOTION_API_KEY",),
       "Create your own Notion integration and share only chosen pages with it.",
       [_a("search_pages", RISK_READ, "Search pages", ("query",)),
        _a("read_page", RISK_READ, "Read a page", ("page_id",)),
        _a("create_page", RISK_WRITE, "Create a page", ("title",)),
        _a("update_page", RISK_WRITE, "Update a page", ("page_id",))]),
    _c("google_sheets", "Google Sheets", "productivity", "oauth2",
       ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GSHEETS_OAUTH_REFRESH_TOKEN"),
       "Own Google OAuth app with Sheets scopes.",
       [_a("read_range", RISK_READ, "Read a range", ("spreadsheet_id", "range")),
        _a("append_row", RISK_WRITE, "Append a row", ("spreadsheet_id", "range")),
        _a("update_range", RISK_WRITE, "Update a range", ("spreadsheet_id", "range"))]),
    _c("airtable", "Airtable", "productivity", "api_key",
       ("AIRTABLE_API_KEY",),
       "Your own Airtable personal access token, scoped to chosen bases.",
       [_a("list_records", RISK_READ, "List records", ("base_id", "table")),
        _a("create_record", RISK_WRITE, "Create a record", ("base_id", "table")),
        _a("update_record", RISK_WRITE, "Update a record", ("base_id", "table", "record_id")),
        _a("delete_record", RISK_SENSITIVE, "Delete a record", ("base_id", "table", "record_id"))]),
    _c("todoist", "Todoist", "productivity", "api_key",
       ("TODOIST_API_TOKEN",),
       "Your own Todoist API token from settings; token in .env.",
       [_a("list_tasks", RISK_READ, "List tasks"),
        _a("create_task", RISK_WRITE, "Create a task", ("content",)),
        _a("complete_task", RISK_WRITE, "Complete a task", ("task_id",)),
        _a("delete_task", RISK_SENSITIVE, "Delete a task", ("task_id",))]),
    _c("trello", "Trello", "productivity", "api_key",
       ("TRELLO_API_KEY", "TRELLO_TOKEN"),
       "Your own Trello API key + token; both in .env.",
       [_a("list_boards", RISK_READ, "List boards"),
        _a("list_cards", RISK_READ, "List cards", ("board_id",)),
        _a("create_card", RISK_WRITE, "Create a card", ("list_id", "name")),
        _a("move_card", RISK_WRITE, "Move a card", ("card_id", "list_id"))]),
    # ------------------------------------------------------------- code
    _c("github", "GitHub", "code", "api_key",
       ("GITHUB_TOKEN",),
       "Fine-grained personal access token limited to chosen repositories; token in .env.",
       [_a("search_repositories", RISK_READ, "Search repositories", ("query",)),
        _a("list_issues", RISK_READ, "List issues", ("repo",)),
        _a("create_issue", RISK_WRITE, "Create an issue", ("repo", "title")),
        _a("create_pull_request", RISK_WRITE, "Open a pull request", ("repo", "title", "head", "base")),
        _a("merge_pull_request", RISK_SENSITIVE, "Merge a pull request", ("repo", "pull_number"))]),
    _c("gitlab", "GitLab", "code", "api_key",
       ("GITLAB_TOKEN",),
       "Your own GitLab access token with minimal scopes; token in .env.",
       [_a("search_projects", RISK_READ, "Search projects", ("query",)),
        _a("list_issues", RISK_READ, "List issues", ("project",)),
        _a("create_issue", RISK_WRITE, "Create an issue", ("project", "title")),
        _a("merge_merge_request", RISK_SENSITIVE, "Merge a merge request", ("project", "merge_request_iid"))]),
    # -------------------------------------------------------- messaging
    _c("slack", "Slack", "messaging", "bot_token",
       ("SLACK_BOT_TOKEN",),
       "Your own Slack app/bot token for one workspace; token in .env.",
       [_a("list_channels", RISK_READ, "List channels"),
        _a("read_history", RISK_READ, "Read channel history", ("channel",)),
        _a("post_message", RISK_SENSITIVE, "Post a message", ("channel", "text"))]),
    _c("discord", "Discord", "messaging", "bot_token",
       ("DISCORD_BOT_TOKEN",),
       "Your own Discord bot token; the bot must be invited to the server.",
       [_a("list_channels", RISK_READ, "List channels", ("guild_id",)),
        _a("read_history", RISK_READ, "Read channel history", ("channel_id",)),
        _a("post_message", RISK_SENSITIVE, "Post a message", ("channel_id", "text"))]),
    _c("telegram", "Telegram Bot", "messaging", "bot_token",
       ("TELEGRAM_BOT_TOKEN",),
       "Create your own bot with BotFather; token in .env. Bots cannot read your personal chats.",
       [_a("get_updates", RISK_READ, "Read messages sent to the bot"),
        _a("send_message", RISK_SENSITIVE, "Send a message as the bot", ("chat_id", "text"))]),
    _c("whatsapp", "WhatsApp Business API", "messaging", "api_key",
       ("WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID"),
       "Official WhatsApp Business Platform only, with your own Meta app and number.",
       [_a("send_template_message", RISK_SENSITIVE, "Send an approved template message", ("to", "template"))],
       note="Personal WhatsApp accounts have no official API; unofficial automation risks a ban and is not offered."),
    # ----------------------------------------------------------- social
    _c("linkedin", "LinkedIn", "social", "oauth2",
       ("LINKEDIN_OAUTH_ACCESS_TOKEN",),
       "Your own LinkedIn developer app; posting needs the right product/permissions.",
       [_a("read_profile", RISK_READ, "Read own profile"),
        _a("publish_post", RISK_SENSITIVE, "Publish a post", ("text",))]),
    _c("x_twitter", "X (Twitter)", "social", "oauth2",
       ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"),
       "Your own X developer app; API access may be paid by X.",
       [_a("search_posts", RISK_READ, "Search posts", ("query",)),
        _a("publish_post", RISK_SENSITIVE, "Publish a post", ("text",)),
        _a("delete_post", RISK_SENSITIVE, "Delete a post", ("post_id",))]),
    _c("youtube", "YouTube", "social", "oauth2",
       ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "YOUTUBE_OAUTH_REFRESH_TOKEN"),
       "Own Google OAuth app with YouTube scopes.",
       [_a("list_videos", RISK_READ, "List own videos"),
        _a("upload_video", RISK_SENSITIVE, "Upload a video", ("title",)),
        _a("update_video", RISK_WRITE, "Update video metadata", ("video_id",))]),
    _c("meta_social", "Instagram / Facebook (Meta)", "social", "oauth2",
       ("META_ACCESS_TOKEN",),
       "Your own Meta app with Instagram/Facebook permissions; review may be required.",
       [_a("list_posts", RISK_READ, "List own posts"),
        _a("publish_post", RISK_SENSITIVE, "Publish a post", ("text",))]),
    _c("tiktok", "TikTok", "social", "oauth2",
       ("TIKTOK_OAUTH_ACCESS_TOKEN",),
       "Your own TikTok developer app with Content Posting API approval.",
       [_a("list_videos", RISK_READ, "List own videos"),
        _a("publish_video", RISK_SENSITIVE, "Publish a video", ("title",))]),
    # --------------------------------------------------------- commerce
    _c("stripe", "Stripe", "commerce", "api_key",
       ("STRIPE_SECRET_KEY",),
       "Restricted key with minimal permissions, never a full secret key if avoidable; key in .env.",
       [_a("list_payments", RISK_READ, "List payments"),
        _a("list_customers", RISK_READ, "List customers"),
        _a("create_payment_link", RISK_SENSITIVE, "Create a payment link", ("amount", "currency"), verification=True),
        _a("refund_payment", RISK_SENSITIVE, "Refund a payment", ("payment_id",), verification=True)]),
    _c("paypal", "PayPal", "commerce", "oauth2",
       ("PAYPAL_CLIENT_ID", "PAYPAL_CLIENT_SECRET"),
       "Your own PayPal developer app (live credentials only when you mean it).",
       [_a("list_transactions", RISK_READ, "List transactions"),
        _a("send_payout", RISK_SENSITIVE, "Send a payout", ("to", "amount", "currency"), verification=True)]),
    _c("gumroad", "Gumroad", "commerce", "api_key",
       ("GUMROAD_ACCESS_TOKEN",),
       "Your own Gumroad access token; token in .env.",
       [_a("list_products", RISK_READ, "List products"),
        _a("list_sales", RISK_READ, "List sales"),
        _a("publish_product", RISK_SENSITIVE, "Publish a product", ("product_id",))]),
    _c("shopify", "Shopify", "commerce", "api_key",
       ("SHOPIFY_STORE_DOMAIN", "SHOPIFY_ACCESS_TOKEN"),
       "Custom app in your own store with minimal scopes; token in .env.",
       [_a("list_products", RISK_READ, "List products"),
        _a("list_orders", RISK_READ, "List orders"),
        _a("update_product", RISK_WRITE, "Update a product", ("product_id",))]),
    # ------------------------------------------------- info / utilities
    _c("places_maps", "Places / Maps", "info", "api_key",
       ("GOOGLE_MAPS_API_KEY",),
       "Your own Google Maps Platform key, restricted to Places/Geocoding.",
       [_a("search_places", RISK_READ, "Search places", ("query",)),
        _a("place_details", RISK_READ, "Place details", ("place_id",))]),
    _c("weather", "Weather (OpenWeather)", "info", "api_key",
       ("OPENWEATHER_API_KEY",),
       "Your own OpenWeather API key; key in .env.",
       [_a("current_weather", RISK_READ, "Current weather", ("city",)),
        _a("forecast", RISK_READ, "Forecast", ("city",))]),
    _c("rss", "RSS / Atom feeds", "info", "owner_config",
       ("AURA_RSS_FEEDS",),
       "Comma-separated feed URLs you choose, in .env.",
       [_a("fetch_feeds", RISK_READ, "Fetch configured feeds")]),
    # ---------------------------------------------------------- generic
    _c("webhook_rest", "Generic REST / webhook", "generic", "owner_config",
       ("AURA_WEBHOOK_URL", "AURA_WEBHOOK_TOKEN"),
       "One owner-configured HTTPS endpoint + bearer token; never arbitrary URLs from chat.",
       [_a("call_webhook", RISK_SENSITIVE, "POST to the configured webhook", ("payload",))],
       note="Owner-configured endpoint only — arbitrary URL fetching would be an SSRF hole."),
    _c("mcp_server", "MCP server (generic tools)", "generic", "owner_config",
       ("MCP_SERVER_URL", "MCP_SERVER_TOKEN"),
       "Your own Model Context Protocol server; URL + token in .env.",
       [_a("list_tools", RISK_READ, "List tools the MCP server offers"),
        _a("call_tool", RISK_SENSITIVE, "Call an MCP tool", ("tool",))],
       note="Every MCP tool call is treated as sensitive until individually classified."),
)

_BY_ID: Dict[str, ConnectorSpec] = {c.id: c for c in CONNECTORS}
assert len(_BY_ID) == len(CONNECTORS), "duplicate connector id"


def get_connector(connector_id: str) -> ConnectorSpec:
    spec = _BY_ID.get((connector_id or "").strip().lower())
    if spec is None:
        raise ValueError(f"Unknown connector: {connector_id!r}. Use list_connectors.")
    return spec


def list_connectors(env: Optional[Mapping[str, str]] = None) -> List[Dict[str, Any]]:
    """Public registry with honest status; no credential values, ever."""
    env = os.environ if env is None else env
    return [spec.public(env) for spec in CONNECTORS]


def connector_summary(env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    env = os.environ if env is None else env
    statuses = [spec.status(env) for spec in CONNECTORS]
    return {
        "total": len(CONNECTORS),
        # Honestly zero as a standing claim: only an explicit live
        # probe proves connection, and it is not persisted.
        "connected": 0,
        "implemented_readonly": sum(1 for c in CONNECTORS if c.implemented_readonly),
        "stubs": sum(1 for c in CONNECTORS if not c.implemented_readonly),
        "not_connected": statuses.count(STATUS_NOT_CONNECTED),
        "credentials_present_unverified": statuses.count(STATUS_CREDENTIALS_UNVERIFIED),
        "categories": sorted({spec.category for spec in CONNECTORS}),
    }


# Params must never carry credentials: BYOK values live in .env only.
_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|access[_-]?token|refresh[_-]?token|auth|bearer|"
    r"password|passwd|secret|credential|private[_-]?key|session|cookie)",
    re.IGNORECASE,
)
MAX_PARAM_CHARS = 2000
MAX_PARAMS = 20


def sanitize_params(params: Any) -> Dict[str, Any]:
    """Validate action params: plain data, capped, no credential fields."""
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError("Connector action params must be an object.")
    if len(params) > MAX_PARAMS:
        raise ValueError(f"Too many params (max {MAX_PARAMS}).")
    clean: Dict[str, Any] = {}
    for key, value in params.items():
        key = str(key).strip()
        if not key:
            continue
        if _SECRET_KEY_RE.search(key):
            raise ValueError(
                f"Refusing param {key!r}: credentials belong in backend .env "
                "(BYOK), never in chat, UI or action params."
            )
        clean[key] = _sanitize_value(key, value)
    return clean


def _sanitize_value(key: str, value: Any) -> Any:
    if isinstance(value, dict):
        return sanitize_params(value)
    if isinstance(value, (list, tuple)):
        if len(value) > 50:
            raise ValueError(f"Param {key!r}: list too long (max 50).")
        return [_sanitize_value(key, item) for item in value]
    if isinstance(value, str):
        return value.strip()[:MAX_PARAM_CHARS]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    raise ValueError(f"Param {key!r}: unsupported value type {type(value).__name__}.")


def validate_action(connector_id: str, action_name: str, params: Any) -> Dict[str, Any]:
    """Resolve connector+action and validate params; returns a plan dict.

    The plan is what an approval card shows. It never contains
    credentials and it never claims the action can run: stubs cannot.
    """
    spec = get_connector(connector_id)
    action = spec.action((action_name or "").strip())
    if action is None:
        known = ", ".join(a.name for a in spec.actions)
        raise ValueError(f"Unknown action {action_name!r} for {spec.id}. Known: {known}.")
    clean = sanitize_params(params)
    missing = [p for p in action.required_params if clean.get(p) in (None, "")]
    if missing:
        raise ValueError(
            f"Missing required param(s) for {spec.id}.{action.name}: {', '.join(missing)}."
        )
    return {
        "connector_id": spec.id,
        "connector_name": spec.name,
        "category": spec.category,
        "action": action.name,
        "risk": action.risk,
        "description": action.description,
        "params": clean,
        "approval_required": True,  # every proposed action gets a card
        "requires_verification": action.requires_verification,
        "implemented": action.implemented,
        "connected": False,  # unverified until owner's live probe
    }


class ConnectorNotConnected(RuntimeError):
    """Raised when an action cannot run: stub, or BYOK env missing."""


def execute_connector_action(connector_id: str, action_name: str, params: Any = None,
                             env: Optional[Mapping[str, str]] = None,
                             transport: Any = None) -> Dict[str, Any]:
    """Execute an implemented read-only action; refuse everything else.

    Gmail search/read and Calendar list really call Google with the
    owner's BYOK OAuth credentials (read-only scopes). Write/sensitive
    actions and all other connectors raise ConnectorNotConnected —
    approval cards for them record decisions only. ``transport`` is
    injectable so tests run fully mocked, with no network/credentials.
    """
    plan = validate_action(connector_id, action_name, params)
    env = os.environ if env is None else env
    if plan["implemented"]:
        from aura.google_connectors import (
            GoogleConnectorError,
            execute_readonly,
        )

        try:
            result = execute_readonly(
                plan["connector_id"], plan["action"], plan["params"],
                env=env, transport=transport)
        except GoogleConnectorError as exc:
            raise ConnectorNotConnected(str(exc)) from None
        result = dict(result)
        result["executed"] = True
        result["live_verified_by_this_call"] = True
        return result
    status = get_connector(connector_id).status(env)
    raise ConnectorNotConnected(
        f"{plan['connector_name']}.{plan['action']} is not implemented "
        f"in this edition (status: {status}; BYOK stub). Nothing was "
        "executed. Approval only records your decision."
    )


def verify_connector(connector_id: str,
                     env: Optional[Mapping[str, str]] = None,
                     transport: Any = None) -> Dict[str, Any]:
    """Explicit live read-only probe (Gmail/Calendar only).

    Success proves the owner's BYOK credentials work right now; the
    result is returned to the caller and deliberately NOT persisted,
    so the registry never carries a stale "connected" claim.
    """
    spec = get_connector(connector_id)
    if not spec.implemented_readonly:
        raise ConnectorNotConnected(
            f"{spec.name} is a BYOK stub in this edition; there is "
            "nothing to verify and it is not connected."
        )
    from aura.google_connectors import GoogleConnectorError, verify_readonly

    try:
        return verify_readonly(spec.id, env=env, transport=transport)
    except GoogleConnectorError as exc:
        raise ConnectorNotConnected(str(exc)) from None
