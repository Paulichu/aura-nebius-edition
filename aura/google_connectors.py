"""Real, read-only Gmail + Google Calendar connectors (BYOK OAuth).

This is the first real implementation behind the connector registry in
``aura/connectors.py``. Honest scope:

- READ-ONLY only. Gmail: ``search_messages`` / ``read_message``.
  Calendar: ``list_calendars`` / ``list_events``. There is no send,
  draft, create, update or delete code path here at all — write and
  sensitive actions stay approval-card stubs in the registry.
- BYOK: the owner creates their OWN Google Cloud OAuth app, grants
  only read-only scopes (``gmail.readonly`` / ``calendar.readonly``),
  and puts client id/secret + refresh token(s) in backend ``.env``:
  ``GOOGLE_OAUTH_CLIENT_ID``, ``GOOGLE_OAUTH_CLIENT_SECRET``,
  ``GMAIL_OAUTH_REFRESH_TOKEN``, ``GCAL_OAUTH_REFRESH_TOKEN``
  (a shared ``GOOGLE_OAUTH_REFRESH_TOKEN`` is accepted as fallback
  when one consent covered both scopes). Values are read from the
  environment on the backend only, never accepted from chat/UI/params,
  never stored in ``data.json`` and never included in results/errors.
- Access tokens are obtained from the refresh token, cached in RAM
  only (per client instance), and never persisted or returned.
- ``connected`` is never claimed from credential presence. Only a
  successful live probe (``verify()``: Gmail ``getProfile`` / Calendar
  ``calendarList``) proves the credentials work, and that result is
  returned to the caller who explicitly asked — it is not persisted
  as a standing "connected" claim. Until the owner runs it with real
  credentials, status stays ``credentials_present_unverified``.
- All HTTP goes through an injectable transport so tests run fully
  mocked (no network, no real credentials). The default transport is
  stdlib ``urllib`` against Google's official endpoints only; URLs
  are built here, never taken from user input (no SSRF surface).
- Results are minimised and capped: message metadata + plain-text
  body excerpt (no attachment download), event summary/time/place
  (attendee e-mails are counted, not returned).
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_API = "https://www.googleapis.com/calendar/v3"

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"

ENV_CLIENT_ID = "GOOGLE_OAUTH_CLIENT_ID"
ENV_CLIENT_SECRET = "GOOGLE_OAUTH_CLIENT_SECRET"
ENV_SHARED_REFRESH = "GOOGLE_OAUTH_REFRESH_TOKEN"
ENV_REFRESH = {"gmail": "GMAIL_OAUTH_REFRESH_TOKEN",
               "google_calendar": "GCAL_OAUTH_REFRESH_TOKEN"}

MAX_RESULTS_CAP = 20
MAX_QUERY_CHARS = 500
MAX_BODY_CHARS = 8000
MAX_SNIPPET_CHARS = 500
HTTP_TIMEOUT = 15

# Transport: (method, url, headers, body_bytes|None) -> (status, json)
Transport = Callable[[str, str, Dict[str, str], Optional[bytes]], Tuple[int, Dict[str, Any]]]


class GoogleConnectorError(RuntimeError):
    """Honest connector failure. Messages never contain credentials."""


class GoogleNotConfigured(GoogleConnectorError):
    """BYOK env vars missing — nothing was attempted."""


def _urllib_transport(method: str, url: str, headers: Dict[str, str],
                      body: Optional[bytes]) -> Tuple[int, Dict[str, Any]]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            raw = response.read().decode("utf-8", "replace")
            return response.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace") if exc.fp else ""
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            payload = {}
        return exc.code, payload


def missing_env(connector_id: str, env: Mapping[str, str]) -> List[str]:
    """Names (never values) of BYOK vars still missing for a connector."""
    if connector_id not in ENV_REFRESH:
        raise ValueError(f"Not a Google read-only connector: {connector_id!r}.")
    missing = [v for v in (ENV_CLIENT_ID, ENV_CLIENT_SECRET)
               if not (env.get(v) or "").strip()]
    specific = ENV_REFRESH[connector_id]
    if not (env.get(specific) or "").strip() and not (env.get(ENV_SHARED_REFRESH) or "").strip():
        missing.append(specific)
    return missing


def is_configured(connector_id: str, env: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if env is None else env
    return not missing_env(connector_id, env)


class GoogleOAuthClient:
    """Refresh-token OAuth for one Google service, read-only scopes.

    The access token is cached in RAM until shortly before expiry.
    ``transport`` and ``clock`` are injectable for mocked tests.
    """

    def __init__(self, connector_id: str, env: Optional[Mapping[str, str]] = None,
                 transport: Optional[Transport] = None,
                 clock: Callable[[], float] = time.time):
        if connector_id not in ENV_REFRESH:
            raise ValueError(f"Not a Google read-only connector: {connector_id!r}.")
        self.connector_id = connector_id
        self._env = os.environ if env is None else env
        self._transport = transport or _urllib_transport
        self._clock = clock
        self._access_token = ""
        self._expires_at = 0.0

    # ------------------------------------------------------------- auth
    def _credentials(self) -> Tuple[str, str, str]:
        missing = missing_env(self.connector_id, self._env)
        if missing:
            raise GoogleNotConfigured(
                f"{self.connector_id} is not configured: missing BYOK env "
                f"var(s) {', '.join(missing)} in backend .env. Nothing was "
                "attempted. Create your own Google OAuth app with read-only "
                "scopes; never paste credentials in chat or the UI."
            )
        refresh = ((self._env.get(ENV_REFRESH[self.connector_id]) or "").strip()
                   or (self._env.get(ENV_SHARED_REFRESH) or "").strip())
        return ((self._env.get(ENV_CLIENT_ID) or "").strip(),
                (self._env.get(ENV_CLIENT_SECRET) or "").strip(), refresh)

    def access_token(self) -> str:
        if self._access_token and self._clock() < self._expires_at - 60:
            return self._access_token
        client_id, client_secret, refresh = self._credentials()
        body = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        status, payload = self._call(
            "POST", TOKEN_URL,
            {"Content-Type": "application/x-www-form-urlencoded"}, body)
        token = str(payload.get("access_token") or "")
        if status != 200 or not token:
            raise GoogleConnectorError(
                f"Google token refresh failed for {self.connector_id} "
                f"(HTTP {status}: {_google_error(payload)}). Check the BYOK "
                "refresh token/scopes in .env. Nothing was executed."
            )
        try:
            expires_in = int(payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        self._access_token = token
        self._expires_at = self._clock() + max(60, expires_in)
        return token

    # ------------------------------------------------------------- http
    def _call(self, method: str, url: str, headers: Dict[str, str],
              body: Optional[bytes]) -> Tuple[int, Dict[str, Any]]:
        try:
            status, payload = self._transport(method, url, headers, body)
        except GoogleConnectorError:
            raise
        except Exception as exc:  # network/DNS/timeout: honest, no secrets
            raise GoogleConnectorError(
                f"Google API request failed for {self.connector_id}: "
                f"{type(exc).__name__}. No result was retrieved."
            ) from None
        if not isinstance(payload, dict):
            payload = {}
        return int(status), payload

    def get_json(self, url: str) -> Dict[str, Any]:
        """Authenticated GET against a URL built by this module only."""
        status, payload = self._call(
            "GET", url,
            {"Authorization": f"Bearer {self.access_token()}",
             "Accept": "application/json"}, None)
        if status == 401:
            # Cached token may have been revoked early: refresh once.
            self._access_token = ""
            status, payload = self._call(
                "GET", url,
                {"Authorization": f"Bearer {self.access_token()}",
                 "Accept": "application/json"}, None)
        if status != 200:
            raise GoogleConnectorError(
                f"Google API GET failed for {self.connector_id} "
                f"(HTTP {status}: {_google_error(payload)}). "
                "No result was retrieved; nothing was changed."
            )
        return payload


def _google_error(payload: Mapping[str, Any]) -> str:
    """Short, secret-free summary of a Google error payload."""
    err = payload.get("error")
    if isinstance(err, dict):
        text = str(err.get("message") or err.get("status") or "error")
    elif err:
        text = str(payload.get("error_description") or err)
    else:
        text = "unexpected response"
    # Defence in depth: never echo anything token-shaped back.
    text = re.sub(r"[A-Za-z0-9_\-]{24,}", "[redacted]", text)
    return text.strip()[:200] or "error"


def _cap_results(value: Any, default: int = 10) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(1, min(MAX_RESULTS_CAP, n))


# ------------------------------------------------------------------ Gmail
_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")


def _headers_dict(message: Mapping[str, Any]) -> Dict[str, str]:
    payload = message.get("payload") or {}
    out: Dict[str, str] = {}
    for header in payload.get("headers") or []:
        if isinstance(header, dict):
            name = str(header.get("name") or "").strip().lower()
            if name and name not in out:
                out[name] = str(header.get("value") or "").strip()[:500]
    return out


def _message_summary(message: Mapping[str, Any]) -> Dict[str, Any]:
    headers = _headers_dict(message)
    return {
        "id": str(message.get("id") or ""),
        "thread_id": str(message.get("threadId") or ""),
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "subject": headers.get("subject", ""),
        "date": headers.get("date", ""),
        "snippet": str(message.get("snippet") or "")[:MAX_SNIPPET_CHARS],
        "label_ids": [str(x) for x in (message.get("labelIds") or [])][:20],
        "unread": "UNREAD" in (message.get("labelIds") or []),
    }


def _extract_text(payload: Mapping[str, Any]) -> str:
    """Plain-text body from a Gmail payload tree; attachments skipped."""
    mime = str(payload.get("mimeType") or "")
    body = payload.get("body") or {}
    data = body.get("data") if isinstance(body, dict) else None
    if mime == "text/plain" and data:
        try:
            raw = base64.urlsafe_b64decode(str(data) + "=" * (-len(str(data)) % 4))
            return raw.decode("utf-8", "replace")
        except Exception:
            return ""
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            text = _extract_text(part)
            if text:
                return text
    return ""


class GmailReadOnly:
    """Gmail search/read. No send/draft/modify code exists here."""

    connector_id = "gmail"
    scope = GMAIL_SCOPE

    def __init__(self, env: Optional[Mapping[str, str]] = None,
                 transport: Optional[Transport] = None,
                 clock: Callable[[], float] = time.time):
        self._client = GoogleOAuthClient("gmail", env=env, transport=transport, clock=clock)

    def verify(self) -> Dict[str, Any]:
        """Live read-only probe. Success is the only proof of connection."""
        profile = self._client.get_json(f"{GMAIL_API}/profile")
        return {
            "connector_id": "gmail",
            "verified_live": True,
            "read_only": True,
            "scope": GMAIL_SCOPE,
            "messages_total": profile.get("messagesTotal"),
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "note": ("Live Gmail getProfile succeeded with your BYOK "
                     "credentials. Account address is not returned/stored."),
        }

    def search_messages(self, query: str = "", max_results: Any = 10) -> Dict[str, Any]:
        query = str(query or "").strip()[:MAX_QUERY_CHARS]
        params = {"maxResults": _cap_results(max_results)}
        if query:
            params["q"] = query
        listing = self._client.get_json(
            f"{GMAIL_API}/messages?{urllib.parse.urlencode(params)}")
        messages: List[Dict[str, Any]] = []
        for stub in listing.get("messages") or []:
            if not isinstance(stub, dict) or not _MESSAGE_ID_RE.match(str(stub.get("id") or "")):
                continue
            meta_params = urllib.parse.urlencode(
                [("format", "metadata")]
                + [("metadataHeaders", h) for h in ("From", "To", "Subject", "Date")])
            full = self._client.get_json(
                f"{GMAIL_API}/messages/{urllib.parse.quote(str(stub['id']), safe='')}"
                f"?{meta_params}")
            messages.append(_message_summary(full))
        return {
            "connector_id": "gmail",
            "action": "search_messages",
            "read_only": True,
            "query": query,
            "result_count": len(messages),
            "result_size_estimate": listing.get("resultSizeEstimate"),
            "messages": messages,
        }

    def read_message(self, message_id: str) -> Dict[str, Any]:
        message_id = str(message_id or "").strip()
        if not _MESSAGE_ID_RE.match(message_id):
            raise ValueError("Invalid Gmail message_id.")
        message = self._client.get_json(
            f"{GMAIL_API}/messages/{urllib.parse.quote(message_id, safe='')}"
            "?format=full")
        summary = _message_summary(message)
        body = _extract_text(message.get("payload") or {})
        summary.update({
            "connector_id": "gmail",
            "action": "read_message",
            "read_only": True,
            "body_text": body[:MAX_BODY_CHARS],
            "body_truncated": len(body) > MAX_BODY_CHARS,
            "attachments_downloaded": False,
        })
        return summary


# --------------------------------------------------------------- Calendar
_CALENDAR_ID_RE = re.compile(r"^[A-Za-z0-9_\-\.@]{1,256}$")


def _event_summary(event: Mapping[str, Any]) -> Dict[str, Any]:
    def when(key: str) -> str:
        node = event.get(key) or {}
        if isinstance(node, dict):
            return str(node.get("dateTime") or node.get("date") or "")[:64]
        return ""

    attendees = event.get("attendees") or []
    return {
        "id": str(event.get("id") or "")[:256],
        "summary": str(event.get("summary") or "(no title)")[:500],
        "starts_at": when("start"),
        "ends_at": when("end"),
        "location": str(event.get("location") or "")[:500],
        "status": str(event.get("status") or "")[:64],
        "attendee_count": len(attendees) if isinstance(attendees, list) else 0,
        "html_link": str(event.get("htmlLink") or "")[:500],
    }


def _rfc3339(value: Any, fallback: datetime) -> str:
    text = str(value or "").strip()[:64]
    if not text:
        return fallback.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"Invalid ISO datetime: {text!r}.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class GoogleCalendarReadOnly:
    """Calendar list/read. No create/update/delete code exists here."""

    connector_id = "google_calendar"
    scope = CALENDAR_SCOPE

    def __init__(self, env: Optional[Mapping[str, str]] = None,
                 transport: Optional[Transport] = None,
                 clock: Callable[[], float] = time.time):
        self._client = GoogleOAuthClient(
            "google_calendar", env=env, transport=transport, clock=clock)

    def verify(self) -> Dict[str, Any]:
        """Live read-only probe. Success is the only proof of connection."""
        listing = self._client.get_json(
            f"{CALENDAR_API}/users/me/calendarList?"
            + urllib.parse.urlencode({"maxResults": 1}))
        return {
            "connector_id": "google_calendar",
            "verified_live": True,
            "read_only": True,
            "scope": CALENDAR_SCOPE,
            "calendars_visible_at_least": len(listing.get("items") or []),
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "note": ("Live Calendar calendarList succeeded with your BYOK "
                     "credentials. Calendar names/ids are not stored."),
        }

    def list_calendars(self, max_results: Any = 20) -> Dict[str, Any]:
        listing = self._client.get_json(
            f"{CALENDAR_API}/users/me/calendarList?"
            + urllib.parse.urlencode({"maxResults": _cap_results(max_results)}))
        calendars = []
        for item in listing.get("items") or []:
            if not isinstance(item, dict):
                continue
            calendars.append({
                "id": str(item.get("id") or "")[:256],
                "summary": str(item.get("summary") or "")[:500],
                "primary": bool(item.get("primary")),
                "access_role": str(item.get("accessRole") or "")[:64],
                "time_zone": str(item.get("timeZone") or "")[:64],
            })
        return {"connector_id": "google_calendar", "action": "list_calendars",
                "read_only": True, "result_count": len(calendars),
                "calendars": calendars}

    def list_events(self, calendar_id: str = "primary", time_min: Any = "",
                    time_max: Any = "", max_results: Any = 10,
                    query: str = "") -> Dict[str, Any]:
        calendar_id = str(calendar_id or "primary").strip()
        if not _CALENDAR_ID_RE.match(calendar_id):
            raise ValueError("Invalid calendar_id.")
        now = datetime.now(timezone.utc)
        params: Dict[str, Any] = {
            "timeMin": _rfc3339(time_min, now),
            "maxResults": _cap_results(max_results),
            "singleEvents": "true",
            "orderBy": "startTime",
        }
        if str(time_max or "").strip():
            params["timeMax"] = _rfc3339(time_max, now + timedelta(days=30))
        query = str(query or "").strip()[:MAX_QUERY_CHARS]
        if query:
            params["q"] = query
        listing = self._client.get_json(
            f"{CALENDAR_API}/calendars/{urllib.parse.quote(calendar_id, safe='')}"
            f"/events?{urllib.parse.urlencode(params)}")
        events = [_event_summary(e) for e in (listing.get("items") or [])
                  if isinstance(e, dict)]
        return {"connector_id": "google_calendar", "action": "list_events",
                "read_only": True, "calendar_id": calendar_id,
                "result_count": len(events), "events": events}


READONLY_CONNECTORS = ("gmail", "google_calendar")


def make_readonly(connector_id: str, env: Optional[Mapping[str, str]] = None,
                  transport: Optional[Transport] = None):
    if connector_id == "gmail":
        return GmailReadOnly(env=env, transport=transport)
    if connector_id == "google_calendar":
        return GoogleCalendarReadOnly(env=env, transport=transport)
    raise ValueError(f"Not a Google read-only connector: {connector_id!r}.")


def execute_readonly(connector_id: str, action: str, params: Optional[Mapping[str, Any]] = None,
                     env: Optional[Mapping[str, str]] = None,
                     transport: Optional[Transport] = None) -> Dict[str, Any]:
    """Dispatch one implemented read-only action; refuse everything else."""
    params = dict(params or {})
    client = make_readonly(connector_id, env=env, transport=transport)
    if connector_id == "gmail" and action == "search_messages":
        return client.search_messages(params.get("query", ""), params.get("max_results", 10))
    if connector_id == "gmail" and action == "read_message":
        return client.read_message(params.get("message_id", ""))
    if connector_id == "google_calendar" and action == "list_calendars":
        return client.list_calendars(params.get("max_results", 20))
    if connector_id == "google_calendar" and action == "list_events":
        return client.list_events(
            params.get("calendar_id", "primary"), params.get("time_min", ""),
            params.get("time_max", ""), params.get("max_results", 10),
            params.get("query", ""))
    raise ValueError(
        f"{connector_id}.{action} is not an implemented read-only action. "
        "Write/sensitive actions remain approval-card stubs; nothing executed."
    )


def verify_readonly(connector_id: str, env: Optional[Mapping[str, str]] = None,
                    transport: Optional[Transport] = None) -> Dict[str, Any]:
    """Explicit live probe; the only route to a 'verified' claim."""
    return make_readonly(connector_id, env=env, transport=transport).verify()
