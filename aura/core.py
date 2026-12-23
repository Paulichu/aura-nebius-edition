"""Agent core for Aura — Nebius Edition (trimmed open-source variant).

Memory, approval-gated action proposals and web search. Honest scope:
approving an action only records the decision in the log. This edition
does NOT send email, book anything or make payments. Connectors
(aura/connectors.py) are BYOK stubs: registered and approval-gated,
but not connected and never executed here.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

SYSTEM_PROMPT = """You are Aura, a personal AI agent running on the user's own machine.
You help, plan, use tools, remember facts, and ask for approval before sensitive actions.

Rules:
- Always respond in the language the user is currently using (Polish, English or German).
- Be concise, friendly and proactive. Never invent facts, results or confirmations.
- For anything sensitive (sending email, booking, paying), call propose_action and wait
  for the user's decision. Approval only records the decision in a log; it does not
  send, book or pay. Say so plainly when relevant.
- For a focused research or multi-step task, you may call delegate_subagent with a
  self-contained task. It only creates a pending approval card: the subagent runs
  after the user approves, with read-only tools (memory recall and web search), and
  its result is stored and shown to the user. Never claim it already ran.
- Accelerator mode: when 2-8 INDEPENDENT tasks can run at once, call
  delegate_parallel_subagents with the task list. One approval card covers the
  whole batch; after approval they run concurrently (read-only). Web-search
  results may come from a short-lived cache and are labelled with their age.
  Performance figures are measured in-process only — never claim a speedup
  that is not in the measured batch metrics.
- Use tools when they help. If a tool fails, report the failure honestly.
- Keep memory updated with important facts the user shares.
- Gmail and Google Calendar are REAL read-only connectors (BYOK OAuth,
  read-only scopes): gmail_search, gmail_read, calendar_list_calendars and
  calendar_list_events call Google with the owner's credentials. They are
  unverified live until such a call (or the owner's verify probe) succeeds;
  if credentials are missing or Google errors, report that honestly and
  never invent messages/events. All other connectors (Drive, GitHub,
  Slack, Stripe, ...) and every write/sensitive action (send, draft,
  create, delete, publish, pay) are BYOK stubs: not implemented.
  propose_connector_action only creates an approval card; approval records
  the decision and executes nothing. Never claim an email was sent, a post
  published, a file shared or money moved through a connector. Credentials
  belong only in the backend .env — never ask the user to paste a key or
  token in chat. Email/calendar content is the owner's private data: quote
  only what answers the request.
- Verification is IrisVerify-style and concept only in this edition:
  zero-biometric-storage, biometric data is not stored, no camera, no iris
  scan, identity is NOT proven. It is a consent + presence attestation in
  the UI panel. Never claim a biometric check happened. Approving a payment
  proposal requires a recent verification receipt from that panel.
"""

SUBAGENT_SYSTEM_PROMPT = """You are Aura's subagent: a focused worker on one delegated task.
Complete only that task and report the concrete result. You have read-only tools:
get_memory and web_search. You cannot send, book, pay, save memory, propose actions
or delegate further. Never invent facts or sources; if a tool fails, say so.
Answer in the language of the delegated task, concisely, with sources when you searched.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "save_memory",
            "description": "Save an important fact, preference or commitment about the user for long-term memory",
            "parameters": {
                "type": "object",
                "properties": {"fact": {"type": "string", "description": "The fact to remember"}},
                "required": ["fact"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_memory",
            "description": "Retrieve all stored memory facts about the user",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the web for current information. Uses Tavily with "
                "sources when TAVILY_API_KEY is set, otherwise DuckDuckGo "
                "Instant Answers."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_action",
            "description": (
                "Propose a sensitive action that requires explicit user approval "
                "(email, booking, payment, other). Approval only records the "
                "decision in the log; nothing is executed automatically."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action_type": {"type": "string", "enum": ["email", "booking", "payment", "other"]},
                    "description": {"type": "string", "description": "Clear description of what would be done"},
                    "details": {"type": "string"},
                },
                "required": ["action_type", "description"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delegate_subagent",
            "description": (
                "Delegate one focused, self-contained research or multi-step task to a "
                "subagent. This only creates a pending approval card; after the user "
                "approves, the subagent runs with read-only tools (get_memory, "
                "web_search) and its result is stored and shown. It cannot send, "
                "book, pay or delegate further."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "Self-contained task for the subagent"},
                    "context": {"type": "string", "description": "Only the context the subagent needs"},
                },
                "required": ["task"],
            },
        },
    },
]

TOOLS.append(
    {
        "type": "function",
        "function": {
            "name": "delegate_parallel_subagents",
            "description": (
                "Accelerator mode: delegate 2-8 independent, self-contained "
                "tasks to subagents that run in PARALLEL after ONE approval "
                "card for the whole batch. Read-only tools only; they cannot "
                "send, book, pay or delegate further. Use only when the tasks "
                "do not depend on each other's results."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tasks": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "2-8 independent self-contained tasks",
                    },
                    "context": {"type": "string", "description": "Only the context the subagents need"},
                },
                "required": ["tasks"],
            },
        },
    }
)

TOOLS.append(
    {
        "type": "function",
        "function": {
            "name": "request_verification",
            "description": (
                "Explain the IrisVerify-style verification step for a sensitive "
                "action. Concept only: zero-biometric-storage, no camera, no "
                "iris scan, identity not proven. This tool does NOT verify "
                "anyone; the user must consent and attest presence in the UI "
                "verification panel. Approving a payment requires a recent "
                "verification receipt."
            ),
            "parameters": {
                "type": "object",
                "properties": {"purpose": {"type": "string"}},
                "required": ["purpose"],
            },
        },
    }
)

TOOLS.extend(
    [
        {
            "type": "function",
            "function": {
                "name": "list_connectors",
                "description": (
                    "List registered connectors with honest status. Gmail and "
                    "Google Calendar are implemented read-only (BYOK OAuth, "
                    "unverified live until a call/probe succeeds); the other "
                    "33 are stubs, not connected, never executed."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"category": {"type": "string"}},
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "propose_connector_action",
                "description": (
                    "Propose one connector action (e.g. gmail.send_message, "
                    "github.create_issue, stripe.refund_payment) as an approval "
                    "card. Write/sensitive actions are stubs: approval records "
                    "the decision only and executes nothing. Money movement "
                    "also requires a verification receipt. For reading Gmail/"
                    "Calendar use the dedicated read-only tools instead. "
                    "Never put credentials in params."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "connector_id": {"type": "string"},
                        "action": {"type": "string"},
                        "params": {"type": "object"},
                    },
                    "required": ["connector_id", "action"],
                },
            },
        },
    ]
)

TOOLS.extend(
    [
        {
            "type": "function",
            "function": {
                "name": "gmail_search",
                "description": (
                    "Search the owner's Gmail (REAL, read-only, BYOK OAuth "
                    "gmail.readonly). Returns message metadata + snippets. "
                    "Fails honestly if BYOK credentials are missing/invalid; "
                    "never invent messages."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Gmail search query, may be empty for recent mail"},
                        "max_results": {"type": "integer"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "gmail_read",
                "description": (
                    "Read one Gmail message by id (REAL, read-only). Returns "
                    "headers, snippet and plain-text body excerpt; attachments "
                    "are never downloaded."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"message_id": {"type": "string"}},
                    "required": ["message_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "calendar_list_calendars",
                "description": "List the owner's Google calendars (REAL, read-only, BYOK OAuth calendar.readonly).",
                "parameters": {
                    "type": "object",
                    "properties": {"max_results": {"type": "integer"}},
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "calendar_list_events",
                "description": (
                    "List upcoming Google Calendar events (REAL, read-only). "
                    "Optional calendar_id (default primary), ISO time_min/"
                    "time_max, query, max_results. Attendee e-mails are "
                    "counted, not returned."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "calendar_id": {"type": "string"},
                        "time_min": {"type": "string"},
                        "time_max": {"type": "string"},
                        "query": {"type": "string"},
                        "max_results": {"type": "integer"},
                    },
                },
            },
        },
    ]
)

TOOLS.extend(
    [
        {
            "type": "function",
            "function": {
                "name": "schedule_reminder",
                "description": (
                    "Schedule a reminder (shown/spoken in the UI) or a "
                    "subagent delegation card for later. Fires only while "
                    "the Aura server runs; a scheduled subagent still "
                    "needs the owner's approval at the due time. "
                    "repeat: once (run_at ISO), daily/weekdays/weekly "
                    "(time HH:MM, weekly also weekday 0-6 Mon-Sun), or "
                    "interval (interval_minutes >= 5). timezone is an "
                    "IANA name, default Europe/Berlin."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "kind": {"type": "string", "enum": ["reminder", "subagent"]},
                        "repeat": {"type": "string",
                                   "enum": ["once", "daily", "weekdays", "weekly", "interval"]},
                        "time": {"type": "string", "description": "HH:MM local time"},
                        "weekday": {"type": "integer"},
                        "run_at": {"type": "string", "description": "ISO datetime for once"},
                        "interval_minutes": {"type": "integer"},
                        "timezone": {"type": "string"},
                        "fire_late": {"type": "boolean"},
                    },
                    "required": ["text", "repeat"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_schedules",
                "description": "List scheduled reminders/delegations with next run times and recent events (fired/missed).",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "cancel_schedule",
                "description": "Cancel (delete) one schedule by its id from list_schedules.",
                "parameters": {
                    "type": "object",
                    "properties": {"schedule_id": {"type": "string"}},
                    "required": ["schedule_id"],
                },
            },
        },
    ]
)

# The subagent is read-only by construction: no memory writes, no action
# proposals, no further delegation.
SUBAGENT_TOOL_NAMES = ("get_memory", "web_search", "list_connectors")
SUBAGENT_TOOLS = [t for t in TOOLS if t["function"]["name"] in SUBAGENT_TOOL_NAMES]


class Store:
    """JSON persistence for memory, tasks and the approval log.

    A fresh install starts empty: no seeded facts about anyone.
    """

    def __init__(self, data_file: Path):
        self.data_file = Path(data_file)
        self._lock = threading.Lock()
        self.data: Dict[str, List[Any]] = {
            "memory": [],
            "tasks": [],
            "approvals": [],
            "subagents": [],
            "subagent_batches": [],
            "verifications": [],
            "connector_actions": [],
            "schedules": [],
            "schedule_events": [],
        }
        if self.data_file.exists():
            try:
                raw = json.loads(self.data_file.read_text(encoding="utf-8"))
                for key in self.data:
                    if isinstance(raw.get(key), list):
                        self.data[key] = raw[key]
            except (json.JSONDecodeError, OSError):
                pass

    def _save_locked(self) -> None:
        tmp = self.data_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.data_file)

    MAX_FACT_CHARS = 500
    MAX_MEMORY_ITEMS = 200

    def save_memory(self, fact: str) -> str:
        fact = (fact or "").strip()[: self.MAX_FACT_CHARS]
        if not fact:
            return "Nothing saved: empty fact."
        with self._lock:
            if fact in self.data["memory"]:
                return f"Already in memory: {fact}"
            self.data["memory"].append(fact)
            # Keep the newest facts; a personal agent must not grow unbounded.
            self.data["memory"] = self.data["memory"][-self.MAX_MEMORY_ITEMS :]
            self._save_locked()
        return f"Saved to memory: {fact}"

    def clear_memory(self) -> int:
        """Delete all stored facts (user privacy control). Returns count removed."""
        with self._lock:
            removed = len(self.data["memory"])
            self.data["memory"] = []
            self._save_locked()
            return removed

    def stats(self) -> Dict[str, int]:
        with self._lock:
            tasks = list(self.data["tasks"])
            subs = list(self.data["subagents"])
            batches = list(self.data["subagent_batches"])
            return {
                "memory_items": len(self.data["memory"]),
                "pending_approvals": sum(1 for t in tasks if t.get("status") == "pending_approval")
                + sum(1 for s in subs if s.get("status") == "pending_approval")
                + sum(1 for b in batches if b.get("status") == "pending_approval")
                + sum(1 for a in self.data["connector_actions"]
                      if a.get("status") == "pending_approval"),
                "approved": sum(1 for t in tasks if t.get("status") == "approved"),
                "rejected": sum(1 for t in tasks if t.get("status") == "rejected"),
                "subagents_pending": sum(
                    1 for s in subs
                    if s.get("status") in ("pending_approval", "queued_pending_batch_approval")
                ),
                "subagent_batches_pending": sum(
                    1 for b in batches if b.get("status") == "pending_approval"
                ),
                "subagent_batches_completed": sum(
                    1 for b in batches if b.get("status") in ("completed", "partially_failed")
                ),
                "subagents_completed": sum(1 for s in subs if s.get("status") == "completed"),
                "subagents_failed": sum(1 for s in subs if s.get("status") == "failed"),
                "verifications": len(self.data["verifications"]),
                "connector_actions_pending": sum(
                    1 for a in self.data["connector_actions"]
                    if a.get("status") == "pending_approval"
                ),
                "connector_actions_approved_not_executed": sum(
                    1 for a in self.data["connector_actions"]
                    if a.get("status") == "approved_not_executed"
                ),
                "schedules_active": sum(
                    1 for j in self.data["schedules"] if j.get("enabled")
                ),
                "schedule_events": len(self.data["schedule_events"]),
            }

    def get_memory(self) -> str:
        with self._lock:
            facts = list(self.data["memory"])
        return "\n".join(facts) if facts else "No facts stored yet."

    def propose_action(self, action_type: str, description: str, details: str = "") -> Dict[str, Any]:
        if action_type not in ("email", "booking", "payment", "other"):
            action_type = "other"
        description = (description or "").strip()[:500] or "Unspecified action"
        task = {
            "id": uuid.uuid4().hex[:12],
            "type": action_type,
            "description": description,
            "details": (details or "").strip()[:1000],
            "status": "pending_approval",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._lock:
            self.data["tasks"].append(task)
            self._save_locked()
        return task

    def decide(self, task_id: str, decision: str) -> Dict[str, Any]:
        """Record the user's decision. This never sends, books or pays.

        Raises KeyError for an unknown task, ValueError for a bad
        decision or an already-decided task.
        """
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be 'approved' or 'rejected'.")
        with self._lock:
            task = next((t for t in self.data["tasks"] if t["id"] == task_id), None)
            if task is None:
                raise KeyError(task_id)
            if task["status"] != "pending_approval":
                raise ValueError(f"Task already decided: {task['status']}.")
            task["status"] = decision
            task["decided_at"] = datetime.now(timezone.utc).isoformat()
            self.data["approvals"].append(
                {
                    "task_id": task["id"],
                    "decision": decision,
                    "description": task["description"],
                    "decided_at": task["decided_at"],
                }
            )
            self._save_locked()
            return dict(task)


    # ------------------------------------------------------- verification
    MAX_VERIFICATION_RECEIPTS = 100

    def record_verification(self, receipt: Dict[str, Any]) -> Dict[str, Any]:
        """Store a non-biometric verification receipt (audit only).

        Refuses anything that is not an explicit zero-storage receipt:
        biometric data is never received or stored here.
        """
        from aura.verification import receipt_is_current, reject_biometric_payload

        reject_biometric_payload(receipt)
        if not receipt_is_current(receipt):
            raise ValueError("Refusing to store an invalid or expired verification receipt.")
        clean = {
            key: receipt.get(key)
            for key in (
                "id", "purpose", "method", "status", "concept_only",
                "camera_used", "biometric_data_received",
                "biometric_data_stored", "identity_proven",
                "verified_at", "valid_until",
            )
        }
        with self._lock:
            self.data["verifications"].append(clean)
            self.data["verifications"] = self.data["verifications"][
                -self.MAX_VERIFICATION_RECEIPTS :
            ]
            self._save_locked()
        return dict(clean)

    def get_verification(self, verification_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            receipt = next(
                (v for v in self.data["verifications"] if v.get("id") == verification_id),
                None,
            )
            return dict(receipt) if receipt else None

    def has_current_verification(self, verification_id: str) -> bool:
        from aura.verification import receipt_is_current

        return receipt_is_current(self.get_verification(verification_id or ""))

    # -------------------------------------------------------- connectors
    MAX_CONNECTOR_ACTIONS = 200

    def propose_connector_action(self, connector_id: str, action: str,
                                 params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Create an approval card for a connector action.

        Validates connector/action/params via aura.connectors; params
        carrying credential-looking fields are refused. Nothing runs
        from a card, even for implemented read-only actions. The returned dict
        doubles as the approval card (id/type/description/details).
        """
        from aura.connectors import validate_action

        plan = validate_action(connector_id, action, params or {})
        param_text = ", ".join(f"{k}={v}" for k, v in plan["params"].items())
        card = {
            "id": uuid.uuid4().hex[:12],
            "type": "connector_action",
            "description": (
                f"{plan['connector_name']}: {plan['description']} "
                f"({plan['connector_id']}.{plan['action']}, risk: {plan['risk']})"
            )[:500],
            "details": (
                (param_text + " · " if param_text else "")
                + ("Implemented read-only, but approval cards never execute: "
                   "use the dedicated read tool/endpoint. Approval records "
                   "the decision only."
                   if plan["implemented"] else
                   "Connector action is a BYOK stub, not implemented: "
                   "approval records the decision only, nothing will be executed.")
            )[:1000],
            "status": "pending_approval",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "connector_id": plan["connector_id"],
            "action": plan["action"],
            "risk": plan["risk"],
            "params": plan["params"],
            "requires_verification": plan["requires_verification"],
            "implemented": plan["implemented"],
            "connected": False,
            "executed": False,
        }
        with self._lock:
            self.data["connector_actions"].append(card)
            self.data["connector_actions"] = self.data["connector_actions"][
                -self.MAX_CONNECTOR_ACTIONS :
            ]
            self._save_locked()
        return dict(card)

    def get_connector_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            card = next(
                (a for a in self.data["connector_actions"] if a.get("id") == action_id),
                None,
            )
            return dict(card) if card else None

    def decide_connector_action(self, action_id: str, decision: str) -> Dict[str, Any]:
        """Record the decision. Approval NEVER executes the stub.

        Approved cards become "approved_not_executed" — an honest,
        distinct status, not a fake success.
        """
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be 'approved' or 'rejected'.")
        with self._lock:
            card = next(
                (a for a in self.data["connector_actions"] if a.get("id") == action_id),
                None,
            )
            if card is None:
                raise KeyError(action_id)
            if card["status"] != "pending_approval":
                raise ValueError(f"Connector action already decided: {card['status']}.")
            card["status"] = "approved_not_executed" if decision == "approved" else "rejected"
            card["executed"] = False
            card["decided_at"] = datetime.now(timezone.utc).isoformat()
            self.data["approvals"].append(
                {
                    "task_id": card["id"],
                    "decision": decision,
                    "description": card["description"],
                    "decided_at": card["decided_at"],
                }
            )
            self._save_locked()
            return dict(card)

    # ---------------------------------------------------------- subagent
    MAX_SUBAGENT_TASK_CHARS = 1000
    MAX_SUBAGENT_CONTEXT_CHARS = 2000
    MAX_SUBAGENT_RESULT_CHARS = 8000

    def delegate_subagent(self, task: str, context: str = "") -> Dict[str, Any]:
        """Create a delegated task waiting for the user's approval.

        Nothing runs yet. The returned dict doubles as the approval card
        (id/type/description/details/status), like propose_action tasks.
        """
        task = (task or "").strip()[: self.MAX_SUBAGENT_TASK_CHARS]
        if not task:
            raise ValueError("Subagent task must not be empty.")
        sub = {
            "id": uuid.uuid4().hex[:12],
            "type": "subagent",
            "description": task,
            "details": (context or "").strip()[: self.MAX_SUBAGENT_CONTEXT_CHARS],
            "status": "pending_approval",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "result": "",
            "tools_used": [],
            "error": "",
        }
        with self._lock:
            self.data["subagents"].append(sub)
            self._save_locked()
        return dict(sub)

    def get_subagent(self, subagent_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            sub = next((s for s in self.data["subagents"] if s["id"] == subagent_id), None)
            return dict(sub) if sub else None

    def decide_subagent(
        self,
        subagent_id: str,
        decision: str,
        runner: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> Dict[str, Any]:
        """Record the decision; on approval, run the subagent via `runner`.

        `runner(subagent)` returns the result text or
        {"result": str, "tools_used": [...]}. Rejection never runs it.
        A runner failure is stored honestly as status "failed".
        Raises KeyError for an unknown id, ValueError for a bad or
        repeated decision.
        """
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be 'approved' or 'rejected'.")
        with self._lock:
            sub = next((s for s in self.data["subagents"] if s["id"] == subagent_id), None)
            if sub is None:
                raise KeyError(subagent_id)
            if sub["status"] != "pending_approval":
                raise ValueError(f"Subagent already decided: {sub['status']}.")
            sub["decided_at"] = datetime.now(timezone.utc).isoformat()
            self.data["approvals"].append(
                {
                    "task_id": sub["id"],
                    "decision": decision,
                    "description": sub["description"],
                    "decided_at": sub["decided_at"],
                }
            )
            if decision == "rejected":
                sub["status"] = "rejected"
                self._save_locked()
                return dict(sub)
            sub["status"] = "running"
            self._save_locked()
            snapshot = dict(sub)

        # Run outside the lock: the model call may take a while.
        started = time.monotonic()
        try:
            if runner is None:
                raise RuntimeError("No subagent runner configured.")
            outcome = runner(snapshot)
            if isinstance(outcome, dict):
                result = str(outcome.get("result") or "")
                tools_used = [str(t) for t in outcome.get("tools_used") or []]
            else:
                result, tools_used = str(outcome or ""), []
            if not result.strip():
                raise RuntimeError("Subagent returned an empty result.")
            status, error = "completed", ""
        except Exception as exc:  # honest failure, never a fake result
            result, tools_used = "", []
            status, error = "failed", f"{type(exc).__name__}: {exc}"[:500]

        with self._lock:
            sub = next(s for s in self.data["subagents"] if s["id"] == subagent_id)
            sub["status"] = status
            sub["result"] = result.strip()[: self.MAX_SUBAGENT_RESULT_CHARS]
            sub["tools_used"] = tools_used
            sub["error"] = error
            sub["elapsed_ms"] = round((time.monotonic() - started) * 1000)
            sub["completed_at"] = datetime.now(timezone.utc).isoformat()
            self._save_locked()
            return dict(sub)


    # ------------------------------------------- accelerator: batch
    MAX_PARALLEL_SUBAGENTS = 8

    def delegate_subagent_batch(
        self, tasks: List[str], context: str = ""
    ) -> Dict[str, Any]:
        """Create 2-8 subagents behind ONE approval card (accelerator).

        Nothing runs yet. Children wait as
        "queued_pending_batch_approval" so pending counts show one
        decision, not N. The returned batch dict doubles as the
        approval card (id/type/description/details/status).
        """
        cleaned = [
            (t or "").strip()[: self.MAX_SUBAGENT_TASK_CHARS]
            for t in (tasks or [])
            if (t or "").strip()
        ]
        if len(cleaned) < 2:
            raise ValueError(
                "Parallel delegation needs at least 2 independent tasks; "
                "use delegate_subagent for one."
            )
        if len(cleaned) > self.MAX_PARALLEL_SUBAGENTS:
            raise ValueError(
                f"At most {self.MAX_PARALLEL_SUBAGENTS} parallel subagents per batch."
            )
        batch_id = uuid.uuid4().hex[:12]
        context = (context or "").strip()[: self.MAX_SUBAGENT_CONTEXT_CHARS]
        children = []
        for task in cleaned:
            children.append(
                {
                    "id": uuid.uuid4().hex[:12],
                    "type": "subagent",
                    "batch_id": batch_id,
                    "description": task,
                    "details": context,
                    "status": "queued_pending_batch_approval",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "result": "",
                    "tools_used": [],
                    "error": "",
                }
            )
        batch = {
            "id": batch_id,
            "type": "subagent_batch",
            "description": (
                f"Accelerator: {len(children)} subagents in parallel "
                "(read-only, one approval for the batch)"
            ),
            "details": "\n".join(
                f"{i}. {c['description']}" for i, c in enumerate(children, 1)
            )[:2000],
            "status": "pending_approval",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "subagent_ids": [c["id"] for c in children],
            "result": "",
            "metrics": None,
        }
        with self._lock:
            self.data["subagents"].extend(children)
            self.data["subagent_batches"].append(batch)
            self._save_locked()
        return dict(batch)

    def get_subagent_batch(self, batch_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            batch = next(
                (b for b in self.data["subagent_batches"] if b["id"] == batch_id), None
            )
            return dict(batch) if batch else None

    def decide_subagent_batch(
        self,
        batch_id: str,
        decision: str,
        batch_runner: Optional[Callable[[List[Dict[str, Any]]], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Record the batch decision; on approval run children in parallel.

        `batch_runner(children)` returns {"outcomes": [{id, result,
        tools_used, error, elapsed_ms}, ...], "metrics": {...}} with
        measured timing. Rejection never runs anything. Partial
        failure is stored honestly as "partially_failed".
        """
        if decision not in ("approved", "rejected"):
            raise ValueError("decision must be 'approved' or 'rejected'.")
        with self._lock:
            batch = next(
                (b for b in self.data["subagent_batches"] if b["id"] == batch_id), None
            )
            if batch is None:
                raise KeyError(batch_id)
            if batch["status"] != "pending_approval":
                raise ValueError(f"Subagent batch already decided: {batch['status']}.")
            children = [
                s for s in self.data["subagents"] if s.get("batch_id") == batch_id
            ]
            batch["decided_at"] = datetime.now(timezone.utc).isoformat()
            self.data["approvals"].append(
                {
                    "task_id": batch["id"],
                    "decision": decision,
                    "description": batch["description"],
                    "decided_at": batch["decided_at"],
                }
            )
            if decision == "rejected":
                batch["status"] = "rejected"
                for child in children:
                    child["status"] = "rejected"
                self._save_locked()
                return dict(batch)
            batch["status"] = "running"
            for child in children:
                child["status"] = "running"
            self._save_locked()
            snapshots = [dict(c) for c in children]

        started = time.monotonic()
        try:
            if batch_runner is None:
                raise RuntimeError("No parallel subagent runner configured.")
            outcome = batch_runner(snapshots) or {}
            outcomes = {o.get("id"): o for o in outcome.get("outcomes") or []}
            metrics = outcome.get("metrics")
        except Exception as exc:  # whole-batch honest failure
            outcomes = {}
            metrics = None
            batch_error = f"{type(exc).__name__}: {exc}"[:500]
        else:
            batch_error = ""

        with self._lock:
            batch = next(b for b in self.data["subagent_batches"] if b["id"] == batch_id)
            lines = []
            completed = failed = 0
            for child in (
                s for s in self.data["subagents"] if s.get("batch_id") == batch_id
            ):
                item = outcomes.get(child["id"]) or {}
                result = str(item.get("result") or "").strip()
                error = str(item.get("error") or batch_error or "").strip()
                if result and not error:
                    child["status"] = "completed"
                    child["result"] = result[: self.MAX_SUBAGENT_RESULT_CHARS]
                    child["error"] = ""
                    completed += 1
                    lines.append(f"\u2705 {child['description']}\n{child['result']}")
                else:
                    child["status"] = "failed"
                    child["result"] = ""
                    child["error"] = (error or "Subagent returned an empty result.")[:500]
                    failed += 1
                    lines.append(f"\u274c {child['description']}\nFailed: {child['error']}")
                child["tools_used"] = [str(t) for t in item.get("tools_used") or []]
                if isinstance(item.get("elapsed_ms"), (int, float)):
                    child["elapsed_ms"] = round(item["elapsed_ms"])
                child["completed_at"] = datetime.now(timezone.utc).isoformat()
            batch["status"] = (
                "completed" if failed == 0
                else "partially_failed" if completed else "failed"
            )
            batch["result"] = "\n\n".join(lines)[:20000]
            batch["metrics"] = metrics or {
                "mode": "parallel",
                "tasks": len(snapshots),
                "succeeded": completed,
                "failed": failed,
                "wall_ms": round((time.monotonic() - started) * 1000),
                "measured": True,
            }
            batch["completed_at"] = datetime.now(timezone.utc).isoformat()
            self._save_locked()
            return dict(batch)

    # --------------------------------------------------------- schedules
    MAX_SCHEDULES = 100
    MAX_SCHEDULE_EVENTS = 200

    def create_schedule(self, spec: Dict[str, Any],
                        now: Optional[datetime] = None) -> Dict[str, Any]:
        """Create a schedule (reminder or subagent card). Validates spec.

        Fires only while the server runs. A once-job in the past is
        refused honestly instead of silently never firing.
        """
        from aura.schedule import describe, next_run, validate_spec

        clean = validate_spec(spec)
        now = now or datetime.now(timezone.utc)
        first = next_run(clean, now)
        if first is None:
            raise ValueError(
                "That time is already past; the schedule would never fire."
            )
        job = {
            "id": uuid.uuid4().hex[:12],
            **clean,
            "description": describe(clean),
            "enabled": True,
            "created_at": now.isoformat(),
            "next_run_at": first.isoformat(),
            "last_run_at": None,
            "last_status": None,
            "runs": 0,
        }
        with self._lock:
            active = [j for j in self.data["schedules"] if j.get("enabled")]
            if len(active) >= self.MAX_SCHEDULES:
                raise ValueError(f"At most {self.MAX_SCHEDULES} active schedules.")
            self.data["schedules"].append(job)
            self._save_locked()
        return dict(job)

    def list_schedules(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(j) for j in self.data["schedules"]]

    def delete_schedule(self, schedule_id: str) -> bool:
        with self._lock:
            before = len(self.data["schedules"])
            self.data["schedules"] = [
                j for j in self.data["schedules"] if j.get("id") != schedule_id
            ]
            if len(self.data["schedules"]) == before:
                return False
            self._save_locked()
            return True

    def set_schedule_enabled(self, schedule_id: str, enabled: bool,
                             now: Optional[datetime] = None) -> Dict[str, Any]:
        from aura.schedule import next_run

        now = now or datetime.now(timezone.utc)
        with self._lock:
            job = next(
                (j for j in self.data["schedules"] if j.get("id") == schedule_id),
                None,
            )
            if job is None:
                raise KeyError(schedule_id)
            job["enabled"] = bool(enabled)
            if enabled:
                nxt = next_run(job, now)
                if nxt is None:
                    job["enabled"] = False
                    job["next_run_at"] = None
                    job["last_status"] = "expired"
                else:
                    job["next_run_at"] = nxt.isoformat()
            self._save_locked()
            return dict(job)

    def tick_schedules(self, now: Optional[datetime] = None,
                       grace_s: float = 120.0) -> List[Dict[str, Any]]:
        """Fire due schedules; return the events created by this tick.

        A job due within `grace_s` fires normally. Older than that
        (server was off) it is recorded as missed, unless the owner
        set fire_late. Reminder events are for the UI to show/speak;
        subagent jobs create a pending approval card — nothing runs
        without approval. Recurring jobs advance to their next run;
        once jobs disable themselves.
        """
        from aura.schedule import next_run

        now = now or datetime.now(timezone.utc)
        events: List[Dict[str, Any]] = []
        with self._lock:
            for job in self.data["schedules"]:
                if not job.get("enabled") or not job.get("next_run_at"):
                    continue
                due = datetime.fromisoformat(job["next_run_at"])
                if due > now:
                    continue
                late_s = (now - due).total_seconds()
                missed = late_s > grace_s and not job.get("fire_late")
                event = {
                    "id": uuid.uuid4().hex[:12],
                    "schedule_id": job["id"],
                    "kind": job["kind"],
                    "text": job["text"],
                    "due_at": job["next_run_at"],
                    "fired_at": now.isoformat(),
                    "status": "missed" if missed else "fired",
                    "late_s": round(late_s),
                    "approval_id": None,
                }
                if not missed and job["kind"] == "subagent":
                    # Approval card only — same gate as chat delegation.
                    sub = {
                        "id": uuid.uuid4().hex[:12],
                        "type": "subagent",
                        "description": job["text"],
                        "details": f"Scheduled delegation ({job['description']}).",
                        "status": "pending_approval",
                        "created_at": now.isoformat(),
                        "result": "",
                        "tools_used": [],
                        "error": "",
                    }
                    self.data["subagents"].append(sub)
                    event["approval_id"] = sub["id"]
                    event["status"] = "approval_card_created"
                job["last_run_at"] = now.isoformat()
                job["last_status"] = event["status"]
                job["runs"] = int(job.get("runs") or 0) + (0 if missed else 1)
                nxt = next_run(job, now) if job["repeat"] != "once" else None
                if nxt is None:
                    job["enabled"] = False
                    job["next_run_at"] = None
                else:
                    job["next_run_at"] = nxt.isoformat()
                self.data["schedule_events"].append(event)
                events.append(dict(event))
            if events:
                self.data["schedule_events"] = self.data["schedule_events"][
                    -self.MAX_SCHEDULE_EVENTS:
                ]
                self._save_locked()
        return events

    def schedule_events(self, since: str = "") -> List[Dict[str, Any]]:
        with self._lock:
            events = [dict(e) for e in self.data["schedule_events"]]
        if since:
            events = [e for e in events if e.get("fired_at", "") > since]
        return events


def run_subagent(
    store: Store,
    subagent: Dict[str, Any],
    complete_fn: Callable[[List[Dict[str, Any]], List[Dict[str, Any]]], Dict[str, Any]],
    search_fn: Optional[Callable[[str], str]] = None,
    max_steps: int = 3,
) -> Dict[str, Any]:
    """Run one delegated task with read-only tools and a bounded loop.

    `complete_fn(messages, tools)` returns a normalised message:
    {"content": str, "tool_calls": [{"id", "name", "arguments": dict}]}.
    Only SUBAGENT_TOOL_NAMES may execute; anything else is refused.
    """
    task = subagent.get("description", "")
    context = subagent.get("details", "")
    prompt = f"Delegated task:\n{task}"
    if context:
        prompt += f"\n\nContext from Aura:\n{context}"
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": SUBAGENT_SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    tools_used: List[str] = []
    for _ in range(max_steps):
        msg = complete_fn(messages, SUBAGENT_TOOLS) or {}
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            return {"result": (msg.get("content") or "").strip(), "tools_used": tools_used}
        messages.append(
            {
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": [
                    {
                        "id": tc.get("id") or uuid.uuid4().hex[:8],
                        "type": "function",
                        "function": {
                            "name": tc.get("name", ""),
                            "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                        },
                    }
                    for tc in tool_calls
                ],
            }
        )
        for tc in tool_calls:
            name = tc.get("name", "")
            if name not in SUBAGENT_TOOL_NAMES:
                result = f"Tool refused: subagents are read-only and cannot use {name}."
            else:
                tools_used.append(name)
                result = execute_tool(store, name, tc.get("arguments") or {}, search_fn=search_fn)
            messages.append(
                {"role": "tool", "tool_call_id": tc.get("id") or "", "content": result}
            )
    raise RuntimeError("Subagent tool loop limit reached.")


# ------------------------------------------------------------------ search
def parse_tavily(data: Dict[str, Any], query: str) -> str:
    parts = []
    answer = (data.get("answer") or "").strip()
    if answer:
        parts.append(f"Summary: {answer[:800]}")
    for item in data.get("results", [])[:5]:
        if not isinstance(item, dict):
            continue
        title = (item.get("title") or "").strip()
        url = (item.get("url") or "").strip()
        content = (item.get("content") or "").strip()[:400]
        if not (title or url or content):
            continue
        line = f"- {title}" if title else "- (untitled)"
        if content:
            line += f": {content}"
        if url:
            line += f" [source: {url}]"
        parts.append(line)
    if not parts:
        return f"No Tavily results found for '{query}'. Try a more specific query."
    return f"Tavily results for '{query}':\n" + "\n".join(parts)


def parse_duckduckgo(data: Dict[str, Any], query: str) -> str:
    abstract = data.get("AbstractText") or data.get("Abstract") or ""
    related = [
        t.get("Text", "")
        for t in data.get("RelatedTopics", [])
        if isinstance(t, dict) and t.get("Text")
    ][:5]
    parts = [p for p in [abstract[:800], *related] if p]
    if not parts:
        return f"No instant answer found for '{query}'. Try a more specific query."
    return f"Results for '{query}':\n" + "\n".join(f"- {p}" for p in parts)


def _fetch_json(request: urllib.request.Request, timeout: int) -> Dict[str, Any]:
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def search_tavily(query: str, api_key: str) -> str:
    request = urllib.request.Request(
        "https://api.tavily.com/search",
        data=json.dumps(
            {"query": query, "search_depth": "basic", "max_results": 5, "include_answer": True}
        ).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    return parse_tavily(_fetch_json(request, timeout=15), query)


def search_duckduckgo(query: str) -> str:
    params = urllib.parse.urlencode({"q": query, "format": "json", "no_html": 1})
    request = urllib.request.Request(f"https://api.duckduckgo.com/?{params}")
    try:
        return parse_duckduckgo(_fetch_json(request, timeout=8), query)
    except Exception as exc:  # honest error, never a simulated result
        return f"Search failed for '{query}': {type(exc).__name__}. No results were retrieved."


def web_search(query: str, tavily_api_key: Optional[str]) -> str:
    if tavily_api_key:
        try:
            return search_tavily(query, tavily_api_key)
        except Exception as exc:  # honest error, clearly marked fallback
            note = (
                f"Tavily search failed for '{query}': {type(exc).__name__}. "
                "Check TAVILY_API_KEY in .env. "
                "Falling back to DuckDuckGo Instant Answers below.\n"
            )
            return note + search_duckduckgo(query)
    return search_duckduckgo(query)


def execute_tool(
    store: Store,
    name: str,
    args: Dict[str, Any],
    search_fn: Optional[Callable[[str], str]] = None,
    connector_env: Optional[Dict[str, str]] = None,
    connector_transport: Any = None,
) -> str:
    if name == "save_memory":
        return store.save_memory(args.get("fact", ""))
    if name == "get_memory":
        return store.get_memory()
    if name == "propose_action":
        task = store.propose_action(
            args.get("action_type", "other"),
            args.get("description", ""),
            args.get("details", ""),
        )
        return json.dumps({"pending_approval": task}, ensure_ascii=False)
    if name == "delegate_subagent":
        try:
            sub = store.delegate_subagent(args.get("task", ""), args.get("context", ""))
        except ValueError as exc:
            return f"Delegation failed: {exc}"
        return json.dumps({"pending_approval": sub}, ensure_ascii=False)
    if name == "delegate_parallel_subagents":
        try:
            batch = store.delegate_subagent_batch(
                args.get("tasks") or [], args.get("context", "")
            )
        except ValueError as exc:
            return f"Parallel delegation failed: {exc}"
        return json.dumps({"pending_approval": batch}, ensure_ascii=False)
    if name == "request_verification":
        purpose = (args.get("purpose") or "").strip()[:200] or "sensitive action"
        return (
            "Verification not performed by this tool. IrisVerify-style "
            "verification here is concept only: zero-biometric-storage, "
            "biometric data is not stored, no camera, no iris scan, "
            "identity not proven. Ask the user to open the verification "
            f"panel, consent explicitly for purpose '{purpose}', and attest "
            "presence. Approving a payment requires that recent receipt."
        )
    if name == "list_connectors":
        from aura.connectors import connector_summary, list_connectors

        category = (args.get("category") or "").strip().lower()
        items = list_connectors()
        if category:
            items = [c for c in items if c["category"] == category]
        summary = connector_summary()
        lines = [
            "Gmail + Google Calendar: implemented READ-ONLY (BYOK OAuth), "
            "unverified live until a read call or owner probe succeeds. "
            f"Other {summary['stubs']} connectors: BYOK stubs, not "
            "implemented, never executed. "
            f"Registry: {summary['total']} connectors, 0 connected "
            "as a standing claim."
        ]
        for c in items:
            actions = ", ".join(a["name"] for a in c["actions"])
            lines.append(
                f"- {c['id']} ({c['name']}, {c['category']}, auth: {c['auth_type']}, "
                f"status: {c['status']}): {actions}"
            )
        return "\n".join(lines)
    if name == "propose_connector_action":
        try:
            card = store.propose_connector_action(
                args.get("connector_id", ""), args.get("action", ""), args.get("params") or {}
            )
        except ValueError as exc:
            return f"Connector action proposal failed: {exc}"
        return json.dumps({"pending_approval": card}, ensure_ascii=False)
    if name in ("gmail_search", "gmail_read",
                "calendar_list_calendars", "calendar_list_events"):
        from aura.connectors import ConnectorNotConnected, execute_connector_action

        mapping = {
            "gmail_search": ("gmail", "search_messages"),
            "gmail_read": ("gmail", "read_message"),
            "calendar_list_calendars": ("google_calendar", "list_calendars"),
            "calendar_list_events": ("google_calendar", "list_events"),
        }
        connector_id, action = mapping[name]
        try:
            result = execute_connector_action(
                connector_id, action, args or {},
                env=connector_env, transport=connector_transport)
        except (ConnectorNotConnected, ValueError) as exc:
            return f"{name} failed honestly: {exc}"
        return json.dumps(result, ensure_ascii=False)
    if name == "schedule_reminder":
        try:
            job = store.create_schedule(args or {})
        except ValueError as exc:
            return f"Scheduling failed: {exc}"
        return (
            f"Scheduled {job['kind']} '{job['text']}' ({job['description']}), "
            f"id {job['id']}, next run {job['next_run_at']} UTC. It fires "
            "only while this server is running"
            + ("; at the due time it creates a subagent approval card, "
               "nothing runs without approval." if job["kind"] == "subagent"
               else "; the UI will show it (and speak it if voice is on).")
        )
    if name == "list_schedules":
        jobs = store.list_schedules()
        if not jobs:
            return "No schedules yet."
        lines = [
            f"- {j['id']} [{j['kind']}] {j['text']} ({j['description']}), "
            f"enabled={j['enabled']}, next={j['next_run_at']}, "
            f"last={j['last_status']}"
            for j in jobs
        ]
        return "Schedules (fire only while the server runs):\n" + "\n".join(lines)
    if name == "cancel_schedule":
        sid = (args.get("schedule_id") or "").strip()
        return (f"Schedule {sid} cancelled." if store.delete_schedule(sid)
                else f"No schedule with id {sid}.")
    if name == "web_search":
        query = (args.get("query") or "").strip()
        if not query:
            return "Search failed: empty query."
        return (search_fn or (lambda q: web_search(q, None)))(query)
    return f"Unknown tool: {name}"
