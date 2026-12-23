# Aura — Nebius Edition

A small, self-hosted personal AI agent (PL / EN / DE) whose inference
core runs on the **Nebius Token Factory** API, called directly through
its OpenAI-compatible endpoint — no third-party router — with an
**NVIDIA Nemotron** model by default.

Built for the Nebius AI Builder Hackathon. This is a trimmed
open-source edition of the Aura agent: chat with tool calling, local
memory, web search with sources, approval cards for sensitive
actions, a read-only subagent Aura can delegate tasks to,
**Accelerator mode** (parallel subagents, labelled search cache,
measured performance metrics), an
IrisVerify-style verification gate (concept only, see below), and a
connector framework with 35 registered BYOK connectors — Gmail and
Google Calendar really implemented read-only, the other 33 honest
stubs, none claimed connected (see below).

## How it uses Nebius

- `aura/config.py` points the OpenAI client at the Nebius Token
  Factory endpoint `https://api.tokenfactory.nebius.com/v1`.
- The default model is `nvidia/Nemotron-3.5-Super-VL` (NVIDIA
  Nemotron served by Token Factory). Model IDs are case-sensitive —
  verify the exact ID available to your account in the Token Factory
  console or via `GET /v1/models`, and override it with `MODEL` in
  `.env` if needed.
- Your key is read from the `NEBIUS_API_KEY` environment variable on
  the backend only. It is never sent to the browser and never stored
  in this repository. `GET /health` reports only whether a key is set.

## Quick start

1. Get a Nebius Token Factory API key (Nebius Builder Program credits
   may apply): https://tokenfactory.nebius.com/
2. Copy `.env.example` to `.env` and paste your key (`NEBIUS_API_KEY=`).
   Optional: `TAVILY_API_KEY=` for stronger web search with source
   links (free plan at https://tavily.com). Without it, search uses
   DuckDuckGo Instant Answers.
3. Install and run:

```bash
cd aura-nebius-edition
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open http://localhost:8000

## What it does

- Real LLM chat with tool calling on Nebius Token Factory.
- Tools: `save_memory`, `get_memory`, `web_search`, `propose_action`,
  `delegate_subagent`, `delegate_parallel_subagents`,
  `request_verification`, `list_connectors`,
  `propose_connector_action`, `schedule_reminder`, `list_schedules`,
  `cancel_schedule`, plus real read-only `gmail_search`,
  `gmail_read`, `calendar_list_calendars`, `calendar_list_events`
  (BYOK OAuth, see Connectors).
  `web_search` uses Tavily (real results with source URLs) when your
  own `TAVILY_API_KEY` is set, otherwise DuckDuckGo Instant Answers
  (limited, no key needed). If Tavily fails, the agent says so and
  falls back, clearly marked. Results are never simulated.
- Memory, tasks and the approval log persist in `data.json` next to
  `app.py`. A fresh install starts **empty** — no seeded facts.
- Interface in Polish, English and German; the agent replies in the
  language you write in.
- Approval flow: sensitive actions (email, booking, payment) are
  proposed as a card with Approve / Reject.
- **Subagent:** Aura can delegate one focused, self-contained task
  (e.g. research) via `delegate_subagent`. Delegation first appears as
  an approval card — nothing runs until you approve. The approved
  subagent runs on the same Nebius model with **read-only tools only**
  (`get_memory`, `web_search`, max 3 tool steps): it cannot send, book,
  pay, write memory or delegate further. Its result (or honest failure)
  is stored in `data.json`, shown in the UI, and listed at
  `GET /subagents`. Rejecting the card means it never runs.

## Voice 🎙️ (female + male, browser-only)

Two voice profiles — **female** and **male** — in the UI panel,
running entirely in the browser via the Web Speech API:

- **Text-to-speech** (`speechSynthesis`): pick ♀/♂, optionally a
  specific installed voice, speed/pitch sliders, test + stop buttons,
  and an "read replies aloud" toggle. Browsers expose no voice
  gender, so the profile pick is a name heuristic (common female/male
  voice names in PL/EN/DE + keywords) with pitch/rate defaults —
  language always outranks gender, and the chosen voice name is shown.
- **Speech-to-text** (`SpeechRecognition`, 🎤 button): fills the
  message box in the UI language; you review and press Send yourself.
- **No audio reaches the backend** and nothing is recorded or stored
  server-side; no key needed. Honest limits: recognition exists in
  Chrome/Edge (and may use the browser vendor's service — the panel
  says so), Firefox typically has synthesis only; unsupported
  features are reported, not faked. `GET /voice` describes the
  profiles; `aura/voice.py` holds the tested picking logic the UI
  mirrors.

## Schedule ⏰ (reminders + delegations)

`schedule_reminder` (chat) or the UI panel create jobs:
`once` (ISO time), `daily` / `weekdays` / `weekly` (HH:MM in your
IANA timezone, DST-safe wall clock), or `interval` (every N ≥ 5
minutes). Two kinds:

- **reminder** — at the due time it appears in the chat and is spoken
  aloud when voice output is on;
- **subagent** — at the due time it creates a **pending approval
  card** for a read-only delegation. Nothing runs without approval,
  exactly like a chat delegation.

Honest scope: jobs fire **only while the Aura server process runs**
(in-process 20 s tick). A job that came due while the server was off
is recorded as `missed` (shown in the UI), unless you opted into
`fire_late`. Schedules/events persist in `data.json`;
`GET/POST/DELETE /schedules`, enable/disable and
`GET /schedule-events` manage them.

## Accelerator mode ⚡

Three honest speed-ups, toggleable in the UI panel and via
`AURA_ACCELERATOR=0` (defaults on):

- **Parallel subagents:** `delegate_parallel_subagents` takes 2–8
  independent tasks behind **one** approval card; after approval they
  run concurrently (bounded thread pool, `AURA_ACCELERATOR_MAX_PARALLEL`,
  default 4, max 8), each still read-only. One failing subagent does
  not sink the batch — partial failure is stored as
  `partially_failed` with per-subagent results/errors
  (`GET /subagent-batches`). A chat round of purely read-only tools
  (search, memory, connector reads) also runs in parallel; any
  write/proposal in the round keeps it sequential, so ordering and
  approval semantics never change.
- **Search cache:** web-search results are cached in RAM
  (TTL `AURA_SEARCH_CACHE_TTL_S`, default 300 s; LRU
  `AURA_SEARCH_CACHE_MAX_ENTRIES`, default 128; concurrent identical
  queries share one fetch). Hits are **labelled in the result with
  their age** — never passed off as fresh. Failures are not cached,
  and LLM replies are deliberately never cached.
  `POST /accelerator/cache/clear` drops the cache.
- **Measured metrics only:** `GET /accelerator` and `GET /metrics`
  report in-process measurements (monotonic clock): per-operation
  count/errors/avg/p50/p95 latency (`model_call`, `chat_total`,
  `tool:*`, `web_search`, `web_search_cache_hit`, `subagent`, ...),
  cache hits/misses/hit-rate, and for each parallel batch the
  measured wall time vs the sum of individual times
  (`speedup_vs_sum` = that run's ratio, nothing more). Metrics reset
  on restart and describe this process only — no benchmark claims.

## Connectors (Gmail/Calendar real read-only; 33 BYOK stubs)

`aura/connectors.py` registers **35 connectors** in one uniform
framework, each with its BYOK auth type, the exact `.env` variable
names the owner would fill, a setup hint, and its actions classified
by risk (`read` / `write` / `sensitive`):

| Category | Connectors |
|---|---|
| Email | Gmail, Outlook/Microsoft 365, IMAP/SMTP |
| Calendar | Google Calendar, Outlook Calendar, CalDAV |
| Files | Google Drive, OneDrive, Dropbox, local owner folder |
| Productivity | Notion, Google Sheets, Airtable, Todoist, Trello |
| Code | GitHub, GitLab |
| Messaging | Slack, Discord, Telegram Bot, WhatsApp Business API |
| Social | LinkedIn, X, YouTube, Instagram/Facebook, TikTok |
| Commerce | Stripe, PayPal, Gumroad, Shopify |
| Info | Places/Maps, Weather, RSS |
| Generic | REST/webhook (owner endpoint only), MCP server |

Honest status, always:

- **Gmail + Google Calendar are real, read-only implementations**
  (`aura/google_connectors.py`, stdlib only): `search_messages` /
  `read_message` and `list_calendars` / `list_events`, called by Aura
  via `gmail_search`, `gmail_read`, `calendar_list_calendars`,
  `calendar_list_events` or `POST /connectors/{id}/actions/{action}/execute`.
  There is no send/draft/create/delete code path — those actions stay
  approval-card stubs, as do the other **33 connectors**. Nothing is
  sent, published, uploaded, shared or paid through any connector.
- **BYOK OAuth setup (owner):** create your own Google Cloud OAuth
  app, grant ONLY `gmail.readonly` and/or `calendar.readonly`, and put
  `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`,
  `GMAIL_OAUTH_REFRESH_TOKEN`, `GCAL_OAUTH_REFRESH_TOKEN` in backend
  `.env` (one shared `GOOGLE_OAUTH_REFRESH_TOKEN` is accepted when a
  single consent covered both scopes). Access tokens are refreshed
  server-side and cached in RAM only, never persisted or returned.
- **Unverified until you probe it.** With no credentials, status is
  `not_connected`; with keys in `.env` it is
  `credentials_present_unverified`. Only a successful live probe —
  `POST /connectors/gmail/verify` or
  `POST /connectors/google_calendar/verify` (Gmail `getProfile` /
  Calendar `calendarList`), or a successful read call — proves the
  credentials work. That proof is returned to the caller, not stored
  as a standing claim, so `GET /connectors` still reports
  `connected: 0`, `live_verified: false`. This codebase was tested
  with mocked Google responses only; no real account was connected
  during development.
- Results are minimised/capped: message metadata + plain-text excerpt
  (attachments never downloaded), event summary/time/place with
  attendee e-mails counted, not returned. Mail/calendar tools are
  main-agent only — delegated subagents cannot use them.
- **BYOK only:** credentials live in backend `.env`, never in chat,
  the UI, action params or `data.json`. Params with credential-looking
  fields (`api_key`, `access_token`, `password`, ...) are refused.
  Public status shows variable names + present/absent, never values.
- `propose_connector_action` creates an **approval card** (every
  proposed action gets one). Approving records
  `approved_not_executed` and executes nothing — even implemented
  reads run only via their dedicated tool/endpoint, never from a card. Money movement (Stripe payment links/refunds, PayPal
  payouts) additionally requires a recent IrisVerify-style
  verification receipt, same gate as payment proposals.
- The panel in the UI lists every connector with its status in
  PL/EN/DE. There are deliberately no key input fields anywhere.
- The same rules bind future implementations behind the remaining
  stubs: live read-only verification before claiming "connected",
  approval card (and verification for money), least-privilege scopes,
  real result or real error — never simulated.

## IrisVerify-style verification (concept only)

Canonical IrisVerify principle: **zero-biometric-storage, biometric
data is not stored.**

This edition implements the consent-first *shape* of that flow, not a
biometric check:

- No camera access, no iris scan, no biometric matching, and no
  identity is proven. The UI says so in PL/EN/DE.
- Verification = explicit consent for a stated purpose + an ephemeral,
  single-use challenge (RAM only, 5-minute expiry) + presence
  attestation. The receipt stored in `data.json` is non-biometric audit
  only (purpose, timestamps, method, result, and explicit
  `biometric_data_received/stored: false` flags).
- Any biometric-looking payload field (image, iris/face template,
  embedding, ...) sent to the verification endpoints is **refused** —
  zero storage starts with never receiving it.
- Approving a **payment** proposal requires a verification receipt
  from the last 10 minutes (`POST /approve` returns 403 without one).
  Rejecting never requires verification.
- A real IrisVerify integration would check on-device and return only
  yes/no. That part is not in this edition and is not claimed.

## Honest limits

- **Approval only records your decision** in `data.json`. This edition
  does **not** send email, book anything or make payments, and never
  claims it did. The same applies to connector approval cards
  (`approved_not_executed`). Gmail/Calendar reads are the implemented
  exception — read-only, BYOK, unverified live until probed; the
  other 33 connectors are stubs. Connect your own tools behind `POST /approve` to
  execute approved actions. The single exception is an approved
  subagent delegation, which runs the read-only subagent described
  above — still no sending, booking or paying.
- No user accounts or login. It binds to `127.0.0.1` by default — do
  not expose it to the internet as-is.
- Chat history is session-only (last 10 messages, in RAM).
- Voice is browser-only: quality/voices depend on the device, and
  speech recognition may use the browser vendor's service. Schedules
  fire only while the server runs; missed jobs are reported, not
  silently dropped or backdated.
- Model quality, speed and cost depend on the Nebius model and your
  credits. AI output can be wrong; check important facts.

## Tests

```bash
python -m unittest discover -s tests -v
```

Core and config tests use only the standard library (no network, no
key). They cover configuration defaults (Nebius endpoint + Nemotron
model, key never exposed), memory persistence, the approval log,
search-result parsing, the connector registry (35 connectors, honest
not-connected status, credential params refused, approval never
executes, money actions need verification), Gmail/Calendar read-only
connectors against a mocked Google transport (refresh-token OAuth,
Bearer use, GET-only, secrets never in results/errors, honest
missing-credential/token/API failures), IrisVerify-style
accelerator (cache hit/expiry/LRU/singleflight, failures not cached,
measured percentiles, real concurrency with order preserved, parallel
only for all-read-only tool rounds, batch card = one decision,
rejection never runs, partial failure honest, config clamps),
verification (consent required,
biometric payloads refused, single-use/expiring challenge, zero-storage
receipt), voice (female/male profiles, name-heuristic gender hints
with word-boundary keywords, language-over-gender voice picking),
schedule (daily/weekdays/weekly/once/interval next-run maths incl.
DST wall clock, validation, firing, missed-vs-fire-late honesty,
scheduled subagent = approval card only), and the subagent (delegation card, approval
before running, rejection never runs, read-only tool refusal, loop
limit, honest failure).

## Files

- `app.py` — FastAPI backend, Nebius client, chat/approval endpoints
- `aura/config.py` — environment configuration (Nebius defaults)
- `aura/core.py` — store, tools, search parsing
- `aura/connectors.py` — connector registry (35 BYOK, risk/approval policy)
- `aura/google_connectors.py` — real Gmail/Calendar read-only (BYOK OAuth)
- `aura/verification.py` — IrisVerify-style gate (concept only)
- `aura/accelerator.py` — parallel subagents/tool rounds, search cache, measured metrics
- `aura/voice.py` — female/male voice profiles + browser voice picking (TTS/STT in UI)
- `aura/schedule.py` — schedule specs, timezone/DST-safe next-run maths
- `static/index.html` — frontend (no build step)
- `tests/` — unit tests
- `requirements.txt`, `.env.example`, `.gitignore`
- `data.json` — created on first use (your data; git-ignored)

## Licence

MIT — see [LICENSE](LICENSE).

## Why this design (hackathon notes)

Most personal agents run on someone else's cloud, remember you on
someone else's terms, and act before you can stop them. Aura is the
opposite: **sovereign by default**.

| Principle | How Aura does it |
|---|---|
| Your machine, your data | Memory/tasks/approvals in one local `data.json`; one-click erase in the UI (`DELETE /memory`) |
| No silent actions | Email/booking/payment stop at an approval card; approval only logs the decision. Delegated subagent work also waits for approval, then runs read-only |
| No fake results | Search shows sources or an honest failure; fallbacks are labelled |
| Provenance on every reply | UI shows model, provider, tools used and latency (`tools_used`, `elapsed_ms`) |
| Speed without fiction | Accelerator parallelism + labelled cache; metrics are measured in-process, speedup is the measured wall-vs-sum ratio of that run |
| Keys stay server-side | `NEBIUS_API_KEY` / `TAVILY_API_KEY` only in backend env; `/health` reports presence, never values |

## Architecture

```mermaid
flowchart LR
  UI[Browser UI PL/EN/DE] -->|POST /chat| API[FastAPI app.py]
  API -->|OpenAI-compatible, direct| TF[Nebius Token Factory<br/>NVIDIA Nemotron]
  API --> Tools{Tool loop ≤4}
  Tools --> Mem[(data.json<br/>memory · tasks · approvals)]
  Tools --> Tav[Tavily search<br/>with sources]
  Tools --> DDG[DuckDuckGo fallback<br/>labelled]
  Tools --> Card[Approval card<br/>log-only decision]
  Tools --> Sub[Subagent after approval<br/>read-only: memory + search]
  Tools --> Acc[Accelerator ⚡<br/>parallel batch · search cache · measured metrics]
  Tools --> Conn[Gmail/Calendar read-only BYOK<br/>unverified live · 33 stubs, approval card only]
  UI --> Verify[IrisVerify-style gate<br/>consent + presence, concept only<br/>zero biometric storage]
  UI --> Voice[Voice ♀/♂ browser-only<br/>TTS + STT, no server audio]
  API --> Sched[Scheduler tick 20 s<br/>reminder shown/spoken · subagent = approval card]
```

## 3-minute demo script

1. **Memory (0:00)** — Click *"Remember: I like the colour cobalt"*.
   Watch the panel counter and the `save_memory` tool trace.
2. **Recall (0:40)** — *"What do you remember about me?"* → `get_memory`.
3. **Search with sources (1:20)** — *"Search: what is Nebius Token
   Factory?"* → Tavily results with source URLs (or labelled fallback).
4. **Approval card (2:10)** — *"Propose sending a thank-you email"* →
   card appears; Approve → honest note: decision logged, nothing sent.
   Then *"Delegate to a subagent: research Nebius Token Factory"* →
   approve the delegation card → subagent searches read-only and its
   sourced result appears in the chat. Accelerator variant: *"Delegate
   in parallel to 3 subagents: ..."* → one card → three read-only
   subagents at once, with measured wall-vs-sum timing in the panel.
5. **Sovereignty (2:45)** — Show `/health` (no key value), then
   *Clear memory* in the panel.

## API

| Endpoint | Purpose |
|---|---|
| `GET /health` | Provider, model, whether a key is set (never the key) |
| `GET /stats` | Memory/approval counts + health |
| `POST /chat` | `{message, lang}` → reply, `tools_used`, `elapsed_ms`, optional approval card |
| `POST /approve` | Record approve/reject (409 on double decision); approving a delegation runs the read-only subagent and returns its result |
| `GET /memory` · `DELETE /memory` | List facts · erase all facts |
| `GET /tasks` | Tasks + approval log |
| `GET /subagents` | Delegated subagent tasks, statuses and results |
| `GET /subagent-batches` | Accelerator parallel batches, per-subagent outcomes, measured batch metrics |
| `GET /accelerator` | Accelerator status: parallelism, cache stats, measured metrics |
| `GET /metrics` | Measured per-operation latency (avg/p50/p95) + cache stats; resets on restart |
| `POST /accelerator/cache/clear` | Drop cached web-search results |
| `POST /verify/start` | Start IrisVerify-style verification `{purpose, consent}` — concept only, biometric payloads refused |
| `POST /verify/confirm` | Confirm `{challenge_id, consent, presence_attested}` → non-biometric receipt |
| `GET /verifications` | Verification receipts (audit; no biometric data exists) |
| `GET /connectors` | 35 BYOK connectors, honest status (0 connected standing; Gmail/Calendar implemented read-only, unverified live; env names only) |
| `GET /connectors/{id}` | One connector: auth, BYOK env vars, actions with risk/approval policy |
| `POST /connectors/{id}/verify` | Live read-only probe (Gmail/Calendar only); success proves BYOK credentials now, not persisted |
| `POST /connectors/{id}/actions/{action}/execute` | Execute an implemented read-only action (Gmail/Calendar); write/sensitive/stub refused |
| `POST /connectors/{id}/actions/{action}/propose` | Create an approval card for a connector action; executes nothing |
| `GET /connector-actions` | Connector action cards and their statuses |
| `GET /voice` | Female/male voice profiles; TTS/STT are browser-only, no server audio |
| `GET /schedules` · `POST /schedules` | List / create reminders or subagent-card jobs (fire only while server runs) |
| `DELETE /schedules/{id}` | Delete a schedule |
| `POST /schedules/{id}/enable` · `/disable` | Enable (recomputes next run) / disable a schedule |
| `GET /schedule-events?since=` | Fired/missed events for the UI to show/speak |

## Security notes

- Binds to `127.0.0.1`; no auth — do not expose publicly as-is. For a
  hosted demo, put it behind your platform's auth/rate limits and keep
  keys in backend secrets only.
- Inputs are capped (message 4000 chars, fact 500, description 500);
  memory is deduped and capped at 200 facts.
- `data.json` writes are atomic (tmp file + replace) and lock-guarded.

## Roadmap

- Hosted demo on Nebius credits
- More real implementations behind the remaining connector stubs,
  one at a time, each verified live (read-only check first); write
  actions only after explicit approval
- Per-user memory files and export/import
