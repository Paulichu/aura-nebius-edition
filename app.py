"""Aura — Nebius Edition: a small personal AI agent you run yourself.

Inference core: Nebius Token Factory API, called directly through its
OpenAI-compatible endpoint (no third-party router), running an NVIDIA
Nemotron model by default. Bring your own Nebius API key via the
NEBIUS_API_KEY environment variable; it stays on your machine and is
never sent to the browser.

Honest scope: approving an action only records your decision in the
log. This edition does NOT send email, book anything or make payments.
Gmail/Google Calendar read-only actions are really implemented behind
BYOK OAuth (unverified live until the owner probes them); the other
33 connectors and all write/sensitive actions are BYOK stubs with
approval cards, never executed here. Voice (female/male profiles,
TTS/STT) is browser-only Web Speech API — no audio reaches this
backend. Schedules (reminders / subagent approval cards) fire only
while this server process runs.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAI
from pydantic import BaseModel

from aura.config import BASE_DIR, load_config
from aura.core import SYSTEM_PROMPT, TOOLS, Store, execute_tool, run_subagent, web_search
from aura.connectors import (
    ConnectorNotConnected,
    connector_summary,
    execute_connector_action,
    get_connector,
    list_connectors,
    verify_connector,
)
from aura.accelerator import Accelerator
from aura.verification import VerificationGate, reject_biometric_payload
from aura.voice import public_voice_info

load_dotenv()

CONFIG = load_config()
STORE = Store(CONFIG.data_file)
CHAT_HISTORY: List[Dict[str, str]] = []  # session only, not persisted
# IrisVerify-style verification challenges: RAM only, single-use, and no
# biometric data is ever received or stored (concept only, no camera).
VERIFICATION = VerificationGate()
# Accelerator mode: parallel read-only subagents/tool rounds, labelled
# web-search cache, measured in-process performance metrics.
ACCELERATOR = Accelerator(
    enabled=CONFIG.accelerator_enabled,
    max_parallel=CONFIG.accelerator_max_parallel,
    cache_ttl_s=CONFIG.search_cache_ttl_s,
    cache_max_entries=CONFIG.search_cache_max_entries,
)


def _search_fn(use_cache: bool = True):
    return ACCELERATOR.search_fn(
        lambda q: web_search(q, CONFIG.tavily_api_key), use_cache=use_cache
    )

app = FastAPI(title="Aura — Nebius Edition")


def _schedule_ticker() -> None:
    """Fire due schedules every 20 s while the server runs.

    Reminder events wait in the store for the UI to poll
    (GET /schedule-events); subagent jobs only create approval
    cards. Jobs that came due while the server was off are marked
    missed (or fired late when the owner opted in).
    """
    while True:
        try:
            STORE.tick_schedules()
        except Exception:
            pass  # a tick failure must never kill the server
        threading.Event().wait(20)


threading.Thread(target=_schedule_ticker, name="aura-scheduler", daemon=True).start()

_client: OpenAI | None = None


def get_client() -> OpenAI | None:
    global _client
    if _client is None and CONFIG.api_key:
        _client = OpenAI(api_key=CONFIG.api_key, base_url=CONFIG.base_url)
    return _client


class ChatRequest(BaseModel):
    message: str
    lang: str = "pl"
    accelerator: Optional[bool] = None  # None = server default


class ApproveRequest(BaseModel):
    task_id: str
    decision: str  # "approved" or "rejected"
    verification_id: str = ""  # required to approve a payment proposal


class ScheduleRequest(BaseModel):
    text: str
    kind: str = "reminder"  # reminder | subagent
    repeat: str = "once"  # once | daily | weekdays | weekly | interval
    time: Optional[str] = None  # HH:MM local
    weekday: Optional[int] = None  # 0=Mon .. 6=Sun (weekly)
    run_at: Optional[str] = None  # ISO datetime (once)
    interval_minutes: Optional[int] = None
    timezone: str = "Europe/Berlin"
    fire_late: bool = False


class ConnectorActionRequest(BaseModel):
    params: Dict[str, Any] = {}


class VerifyStartRequest(BaseModel):
    purpose: str
    consent: bool = False
    model_config = {"extra": "allow"}


class VerifyConfirmRequest(BaseModel):
    challenge_id: str
    consent: bool = False
    presence_attested: bool = False
    model_config = {"extra": "allow"}


@app.get("/")
async def root():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/health")
async def health():
    return CONFIG.public_health()


@app.post("/chat")
async def chat(req: ChatRequest):
    client = get_client()
    if client is None:
        return {
            "error": (
                "NEBIUS_API_KEY is not set. Copy .env.example to .env, paste "
                "your own Nebius Token Factory key, and restart the server."
            )
        }
    message = req.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Empty message.")
    if len(message) > 4000:
        raise HTTPException(status_code=413, detail="Message too long (max 4000 characters).")

    messages: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(CHAT_HISTORY[-10:])
    messages.append({"role": "user", "content": message})

    approval_data = None
    reply = ""
    tools_used: List[str] = []
    tool_execution: Dict[str, Any] = {"mode": "none", "tasks": 0, "measured": True}
    use_accelerator = CONFIG.accelerator_enabled and req.accelerator is not False
    started = time.monotonic()
    try:
        for _ in range(4):  # bounded tool loop
            response = ACCELERATOR.metrics.timed(
                "model_call",
                lambda: client.chat.completions.create(
                    model=CONFIG.model,
                    messages=messages,
                    tools=TOOLS,
                    tool_choice="auto",
                    temperature=0.7,
                ),
            )
            msg = response.choices[0].message
            if not msg.tool_calls:
                reply = msg.content or ""
                break
            # The assistant message carrying the tool calls MUST precede
            # the tool results, otherwise the API rejects the request.
            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in msg.tool_calls
                    ],
                }
            )
            calls = []
            for tc in msg.tool_calls:
                tools_used.append(tc.function.name)
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                calls.append((tc, args))
            # Accelerator: a round of purely read-only tools runs in
            # parallel; any write/proposal keeps the round sequential.
            results, tool_execution = ACCELERATOR.execute_tools(
                [(tc.function.name, args) for tc, args in calls],
                lambda name, args: execute_tool(
                    STORE, name, args, search_fn=_search_fn(use_accelerator)
                ),
                use_accelerator=use_accelerator,
            )
            for (tc, _args), result in zip(calls, results):
                if tc.function.name in (
                    "propose_action", "delegate_subagent",
                    "delegate_parallel_subagents", "propose_connector_action",
                ):
                    try:
                        approval_data = json.loads(result)["pending_approval"]
                    except (json.JSONDecodeError, KeyError):
                        approval_data = None
                    result = (
                        "Proposed and waiting for the user's decision in the UI. "
                        "Nothing has been executed or delegated yet."
                        if approval_data
                        else result
                    )
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
        else:
            reply = "Tool loop limit reached. Please rephrase or split the request."
    except Exception as exc:
        return {"error": f"Model request failed: {type(exc).__name__}: {exc}"}

    ACCELERATOR.metrics.record(
        "chat_total", (time.monotonic() - started) * 1000, ok=True
    )
    CHAT_HISTORY.append({"role": "user", "content": message})
    CHAT_HISTORY.append({"role": "assistant", "content": reply})
    return {
        "reply": reply,
        "model": CONFIG.model,
        "provider": CONFIG.provider,
        "tools_used": tools_used,
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "approval_needed": approval_data is not None,
        "approval_data": approval_data,
        "accelerator": {
            "enabled": use_accelerator,
            "max_parallel": CONFIG.accelerator_max_parallel,
            "tool_execution": tool_execution,
            "cache": ACCELERATOR.cache.stats(),
        },
        "memory": STORE.data["memory"][-5:],
        "tasks": STORE.data["tasks"][-5:],
        "subagents": STORE.data["subagents"][-5:],
        "subagent_batches": STORE.data["subagent_batches"][-5:],
        "connector_actions": STORE.data["connector_actions"][-5:],
    }


def _subagent_runner(subagent: Dict[str, Any]) -> Dict[str, Any]:
    """Run an approved subagent on the same Nebius model, read-only tools."""
    client = get_client()
    if client is None:
        raise RuntimeError(
            "NEBIUS_API_KEY is not set, so the subagent cannot run. "
            "Set your own key in .env and restart the server."
        )

    def complete(messages, tools):
        response = client.chat.completions.create(
            model=CONFIG.model,
            messages=messages,
            tools=tools,
            tool_choice="auto",
            temperature=0.7,
        )
        msg = response.choices[0].message
        calls = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append({"id": tc.id, "name": tc.function.name, "arguments": args})
        return {"content": msg.content or "", "tool_calls": calls}

    return run_subagent(
        STORE,
        subagent,
        complete,
        search_fn=_search_fn(True),
    )


def _batch_runner(children: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Run approved batch children concurrently (read-only each).

    Returns per-child outcomes plus measured batch metrics (wall vs
    sum of individual times) from the accelerator.
    """
    outcome = ACCELERATOR.run_parallel(
        children, _subagent_runner, operation="subagent"
    )
    outcomes = []
    for child, result in zip(children, outcome["results"]):
        if result["ok"]:
            value = result["value"] or {}
            outcomes.append(
                {
                    "id": child["id"],
                    "result": value.get("result", ""),
                    "tools_used": value.get("tools_used", []),
                    "error": "",
                    "elapsed_ms": result["elapsed_ms"],
                }
            )
        else:
            outcomes.append(
                {
                    "id": child["id"],
                    "result": "",
                    "tools_used": [],
                    "error": result["error"],
                    "elapsed_ms": result["elapsed_ms"],
                }
            )
    return {"outcomes": outcomes, "metrics": outcome["metrics"]}


@app.post("/approve")
async def approve(req: ApproveRequest):
    """Record the user's decision. This never sends, books or pays.

    Approving a subagent delegation is the one case that runs something:
    the read-only subagent itself, whose result is stored and returned.
    """
    if STORE.get_subagent_batch(req.task_id) is not None:
        try:
            batch = STORE.decide_subagent_batch(
                req.task_id, req.decision, batch_runner=_batch_runner
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Unknown task_id.")
        except ValueError as exc:
            detail = str(exc)
            status = 409 if "already decided" in detail else 400
            raise HTTPException(status_code=status, detail=detail)
        metrics = batch.get("metrics") or {}
        if batch["status"] in ("completed", "partially_failed"):
            note = (
                f"Accelerator batch finished ({batch['status']}): "
                f"{metrics.get('succeeded', '?')}/{metrics.get('tasks', '?')} "
                f"subagents, measured wall time {metrics.get('wall_ms', '?')} ms"
            )
            if metrics.get("speedup_vs_sum"):
                note += (
                    f", sum of individual times {metrics.get('sum_ms')} ms "
                    f"(speedup vs sum x{metrics['speedup_vs_sum']}, measured "
                    "this run)."
                )
            else:
                note += "."
        elif batch["status"] == "failed":
            note = "Accelerator batch failed honestly; see per-subagent errors below."
        else:
            note = "Batch delegation rejected and recorded. No subagent ran."
        return {"ok": True, "task": batch, "note": note}
    if STORE.get_subagent(req.task_id) is not None:
        try:
            sub = STORE.decide_subagent(req.task_id, req.decision, runner=_subagent_runner)
        except KeyError:
            raise HTTPException(status_code=404, detail="Unknown task_id.")
        except ValueError as exc:
            detail = str(exc)
            status = 409 if "already decided" in detail else 400
            raise HTTPException(status_code=status, detail=detail)
        if sub["status"] == "completed":
            note = "Subagent finished. Its result is below and saved in the log."
        elif sub["status"] == "failed":
            note = f"Subagent failed honestly: {sub['error']}"
        else:
            note = "Delegation rejected and recorded. The subagent did not run."
        return {"ok": True, "task": sub, "note": note}
    # Connector actions: approval records the decision only — status
    # becomes approved_not_executed, nothing runs from a card (even
    # implemented read-only actions run via their tool/endpoint).
    # Money-movement actions need the same verification receipt as
    # payment proposals. Rejecting never needs verification.
    connector_card = STORE.get_connector_action(req.task_id)
    if connector_card is not None:
        if (
            connector_card.get("requires_verification")
            and req.decision == "approved"
            and not STORE.has_current_verification(req.verification_id)
        ):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Approving this money-movement connector action requires "
                    "a recent IrisVerify-style verification (consent + "
                    "presence, concept only, zero biometric storage). "
                    "Note: approval cards never execute, so even "
                    "approved, nothing would be executed."
                ),
            )
        try:
            card = STORE.decide_connector_action(req.task_id, req.decision)
        except KeyError:
            raise HTTPException(status_code=404, detail="Unknown task_id.")
        except ValueError as exc:
            detail = str(exc)
            status = 409 if "already decided" in detail else 400
            raise HTTPException(status_code=status, detail=detail)
        note = (
            "Decision recorded; nothing was executed from this card — "
            "no email sent, no post published, no money moved. "
            "Implemented Gmail/Calendar reads run only via their "
            "dedicated read-only tool/endpoint."
            if req.decision == "approved"
            else "Rejected and recorded. Nothing was executed."
        )
        return {"ok": True, "task": card, "note": note}
    # IrisVerify-style gate: approving a payment needs a recent
    # consent + presence verification receipt (zero biometric storage,
    # concept only). Rejecting never needs verification.
    pending = next((t for t in STORE.data["tasks"] if t["id"] == req.task_id), None)
    if (
        pending is not None
        and pending.get("type") == "payment"
        and req.decision == "approved"
        and not STORE.has_current_verification(req.verification_id)
    ):
        raise HTTPException(
            status_code=403,
            detail=(
                "Payment approval requires a recent IrisVerify-style "
                "verification. Use the verification panel: explicit consent "
                "+ presence attestation. Concept only — zero-biometric-"
                "storage, no camera, no iris scan, identity not proven."
            ),
        )
    try:
        task = STORE.decide(req.task_id, req.decision)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown task_id.")
    except ValueError as exc:
        detail = str(exc)
        status = 409 if "already decided" in detail else 400
        raise HTTPException(status_code=status, detail=detail)
    note = (
        "Decision recorded in the approval log. Nothing was sent, booked "
        "or paid — connect your own tool behind this step to execute "
        "approved actions."
        if req.decision == "approved"
        else "Rejected and recorded in the approval log. Nothing was executed."
    )
    return {"ok": True, "task": task, "note": note}


@app.get("/stats")
async def get_stats():
    return {**STORE.stats(), **CONFIG.public_health(), "accelerator": ACCELERATOR.status()}


@app.get("/accelerator")
async def get_accelerator():
    """Accelerator status: parallelism, search cache, measured metrics.

    All figures are measured in this process and reset on restart;
    no speedup is claimed beyond the measured batch ratio.
    """
    return ACCELERATOR.status()


@app.get("/metrics")
async def get_metrics():
    """Measured performance metrics + cache stats (in-process only)."""
    return {
        "metrics": ACCELERATOR.metrics.snapshot(),
        "cache": ACCELERATOR.cache.stats(),
        "last_batch": ACCELERATOR.last_batch,
    }


@app.post("/accelerator/cache/clear")
async def clear_search_cache():
    """Drop cached web-search results (privacy/freshness control)."""
    return {"ok": True, "removed": ACCELERATOR.cache.clear()}


@app.delete("/memory")
async def clear_memory():
    """Privacy control: erase every stored fact. Approvals log is kept."""
    return {"ok": True, "removed": STORE.clear_memory()}


@app.get("/memory")
async def get_memory():
    return {"memory": STORE.data["memory"]}


@app.get("/tasks")
async def get_tasks():
    return {"tasks": STORE.data["tasks"], "approvals": STORE.data["approvals"]}


@app.get("/subagents")
async def get_subagents():
    return {"subagents": STORE.data["subagents"]}


@app.get("/subagent-batches")
async def get_subagent_batches():
    return {"subagent_batches": STORE.data["subagent_batches"]}


@app.post("/verify/start")
async def verify_start(req: VerifyStartRequest):
    """Start IrisVerify-style verification. Consent required, no biometrics."""
    try:
        reject_biometric_payload(req.model_dump())
        return VERIFICATION.start(req.purpose, req.consent, payload=req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/verify/confirm")
async def verify_confirm(req: VerifyConfirmRequest):
    """Confirm presence + consent; store only the non-biometric receipt."""
    try:
        reject_biometric_payload(req.model_dump())
        receipt = VERIFICATION.confirm(
            req.challenge_id,
            req.consent,
            req.presence_attested,
            payload=req.model_dump(),
        )
        return {"ok": True, "verification": STORE.record_verification(receipt)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/verifications")
async def get_verifications():
    """Non-biometric verification receipts (audit). No biometric data exists."""
    return {"verifications": STORE.data["verifications"]}


@app.get("/connectors")
async def get_connectors():
    """Connector registry with honest status (0 connected standing).

    Gmail/Calendar are implemented read-only but unverified live until
    the owner probes them; the rest are stubs. BYOK credentials live
    only in backend .env; this payload contains variable names and
    present/absent flags, never values.
    """
    return {"summary": connector_summary(), "connectors": list_connectors()}


@app.get("/connectors/{connector_id}")
async def get_one_connector(connector_id: str):
    try:
        return get_connector(connector_id).public(os.environ)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/connectors/{connector_id}/actions/{action}/propose")
async def propose_connector(connector_id: str, action: str, req: ConnectorActionRequest):
    """Create an approval card for a connector action. Executes nothing."""
    try:
        card = STORE.propose_connector_action(connector_id, action, req.params)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ok": True,
        "approval_data": card,
        "note": (
            "Approval card created. Approving records the decision "
            "only and executes nothing; implemented Gmail/Calendar "
            "reads run via the execute endpoint / read tools."
        ),
    }


@app.post("/connectors/{connector_id}/verify")
async def verify_one_connector(connector_id: str):
    """Live read-only probe (Gmail/Calendar). Owner-triggered only.

    Success proves the BYOK credentials work right now; it is returned
    here and not persisted as a standing "connected" claim. Missing
    credentials or a Google error is reported honestly (409/502).
    """
    try:
        return {"ok": True, "verification": verify_connector(connector_id)}
    except ConnectorNotConnected as exc:
        detail = str(exc)
        status = 409 if "not configured" in detail or "stub" in detail else 502
        raise HTTPException(status_code=status, detail=detail)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/connectors/{connector_id}/actions/{action}/execute")
async def execute_connector(connector_id: str, action: str, req: ConnectorActionRequest):
    """Execute an implemented READ-ONLY action (Gmail/Calendar only).

    Write/sensitive actions and stub connectors are refused (501):
    they exist only as approval cards. Params carrying credentials
    are refused (400); BYOK values come from backend .env only.
    """
    try:
        result = execute_connector_action(connector_id, action, req.params)
    except ConnectorNotConnected as exc:
        detail = str(exc)
        status = 409 if "not configured" in detail else 501
        if "Google" in detail and "not configured" not in detail:
            status = 502
        raise HTTPException(status_code=status, detail=detail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "result": result}


@app.get("/connector-actions")
async def get_connector_actions():
    return {"connector_actions": STORE.data["connector_actions"]}


@app.get("/voice")
async def get_voice():
    """Female/male voice profiles. TTS/STT run in the browser only;
    no audio reaches this backend and nothing is recorded here."""
    return public_voice_info()


@app.get("/schedules")
async def get_schedules():
    """Scheduled reminders/delegations. Fire only while server runs."""
    return {
        "schedules": STORE.list_schedules(),
        "note": (
            "Schedules fire only while this server process is running. "
            "Missed jobs are reported honestly; a scheduled subagent "
            "only creates an approval card at the due time."
        ),
    }


@app.post("/schedules")
async def create_schedule(req: ScheduleRequest):
    try:
        job = STORE.create_schedule(req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "schedule": job}


@app.delete("/schedules/{schedule_id}")
async def delete_schedule(schedule_id: str):
    if not STORE.delete_schedule(schedule_id):
        raise HTTPException(status_code=404, detail="Unknown schedule_id.")
    return {"ok": True, "deleted": schedule_id}


@app.post("/schedules/{schedule_id}/enable")
async def enable_schedule(schedule_id: str):
    try:
        return {"ok": True, "schedule": STORE.set_schedule_enabled(schedule_id, True)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown schedule_id.")


@app.post("/schedules/{schedule_id}/disable")
async def disable_schedule(schedule_id: str):
    try:
        return {"ok": True, "schedule": STORE.set_schedule_enabled(schedule_id, False)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown schedule_id.")


@app.get("/schedule-events")
async def get_schedule_events(since: str = ""):
    """Fired/missed schedule events for the UI to show/speak."""
    return {"events": STORE.schedule_events(since)}


app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=CONFIG.port)
