---
generated-by: pa-skills:pa-architect
date: 2026-12-22T04:28Z
model: claude-sonnet-4-6
revision: 3
team_id: home-lab
feature_id: FINANCE-001
jira_validated: false
stage_started: 2026-12-22T04:13Z
stage_finished: 2026-12-22T04:15Z
quality_score:
  overall: 4.1
  dimensions:
    coverage: 4
    soundness: 5
    nfr: 4
    standards: 4
  rubric_version: 1.0
revision-history:
  - rev: 1
    date: 2026-12-22
    by: pa-skills:pa-architect
    summary: Initial spec — full finance-agent v2 architecture
  - rev: 2
    date: 2026-12-22T04:17Z
    by: pa-skills:pa-architect
    model: claude-sonnet-4-6
  - rev: 3
    date: 2026-12-22T04:28Z
    by: pa-skills:pa-architect
    model: claude-sonnet-4-6
---

# Finance Agent v2 — Full Specification

**Team:** home-lab
**Feature ID:** FINANCE-001

## Table of Contents

- [Overview](#overview)
- [Requirements](#requirements)
- [Architecture Decision](#architecture-decision)
- [Platform Recommendation: Telegram](#platform-recommendation-telegram)
- [Plain Logic Solution](#plain-logic-solution)
- [Technical Design](#technical-design)
  - [System Architecture Diagram](#system-architecture-diagram)
  - [Data Model](#data-model)
  - [Data Flow Diagram](#data-flow-diagram)
  - [Data Flow — Each Pipeline Stage](#data-flow--each-pipeline-stage)
  - [New Modules](#new-modules)
  - [50/30/20 Budget Engine](#503020-budget-engine)
  - [Telegram Bot Integration](#telegram-bot-integration)
  - [Streamlit Dashboard Upgrade](#streamlit-dashboard-upgrade)
  - [Error Handling](#error-handling)
- [Mock UI Design](#mock-ui-design)
  - [Dashboard Layout](#dashboard-layout)
  - [50/30/20 Panel](#503020-panel)
  - [Transactions Table](#transactions-table)
  - [Pending Review Banner](#pending-review-banner)
- [Implementation Plan](#implementation-plan)
- [Home Server Deployment Guide](#home-server-deployment-guide)
- [Testing Strategy](#testing-strategy)
- [Self-Critique Results](#self-critique-results)
- [Open Questions](#open-questions)

---

## Overview

Extend the existing `finance-agent` home-server project to:

1. **Scan Gmail** for transactional emails from VIB and MB banks (already works in `pipeline.py` via IMAP + Qwen 2.5B).
2. **Classify transactions into the 50/30/20 budget rule** (Needs → Wants → Savings/Debt).
3. **Integrate a Telegram bot** for HITL (human-in-the-loop) category confirmation before committing ambiguous classifications to the database.
4. **Display an upgraded Streamlit dashboard** with 50/30/20 analytics, trend charts, and pending-review workflow.
5. **Run automatically every 24 hours** via the existing `systemctl` timer — no changes needed to the timer itself.

**Constraints:**
- All models must be open-source and run locally (Qwen 2.5B via Ollama). No paid APIs.
- Home server is behind **Tailscale** (mesh VPN proxy) — no public IP. Services are reachable only via Tailscale IP (`<hostname>.ts.net`). Do NOT use Telegram webhooks or any feature requiring a public-facing URL unless Tailscale Funnel is explicitly enabled.

---

## Requirements

### User Story

As the owner of VIB and MB bank accounts, I want the finance-agent to automatically scan my Gmail daily,
classify all spending into Needs/Wants/Savings-Debt categories (50/30/20 rule), ask me via Telegram before
storing uncertain categories, and show me a clean dashboard so I can track my budget health without
manual bookkeeping.

### Specific Requirements

| # | Requirement | Acceptance Criterion |
|---|-------------|----------------------|
| R1 | Scan Gmail INBOX via IMAP for VIB and MB transactional emails | Pipeline fetches emails SINCE last run date; subject/body keyword filter for VIB/MB |
| R2 | Filter transactional vs non-transactional emails using Qwen 2.5B | Email is classified as `transactional=true/false` before regex parsing; non-transactional emails are skipped |
| R3 | Parse transaction fields (amount, merchant, timestamp, bank, currency) | Existing VIB/MB regex parsers produce correct structured dicts |
| R4 | Auto-categorize into 10 sub-categories (Food & Drink, Shopping, etc.) | LLM assigns sub-category with confidence ≥ 0.75 → committed; < 0.75 → queued |
| R5 | Map sub-categories to 50/30/20 buckets (Needs/Wants/Savings-Debt) | Deterministic mapping table in `budget.py`; always computable from sub-category |
| R6 | Present unresolved transactions to user via Telegram with inline buttons | Bot sends a card per pending transaction; user taps a button to confirm bucket assignment |
| R7 | Commit confirmed categories to DB within 60 seconds of user tap | Telegram callback handler updates `transactions` table and resolves `pending_categorizations` row |
| R8 | Dashboard shows 50/30/20 ring chart, monthly trend, and top-10 merchants | Streamlit page renders correct aggregations from SQLite in < 2 seconds |
| R9 | Pipeline runs every 24 hours via existing systemctl timer | No timer changes needed; pipeline exits cleanly; logs written to journal |
| R10 | All models open-source; no paid API calls | Only Ollama (Qwen 2.5B) used for classification; Telegram uses python-telegram-bot |

---

## Architecture Decision

### Chosen Approach: Extend-in-place with a sidecar Telegram bot process

The existing pipeline (`pipeline.py`) + dashboard (`app.py`) + DB (`db.py`) architecture is extended rather than rewritten:

- **`pipeline.py`** gains a new upstream node (`node_classify_transactional`) and a downstream integration node (`node_notify_telegram`).
- **`budget.py`** (new) owns the 50/30/20 mapping and aggregation queries.
- **`telegram_bot.py`** (new) is a long-running async process that handles Telegram callbacks. It runs as a **second systemctl service** alongside the dashboard.
- **`app.py`** gains new Streamlit pages/panels using `budget.py` aggregation functions.
- **`db.py`** gains two new tables: `budget_buckets` (mapping) and `monthly_summary` (pre-aggregated cache).

**Why this approach:**

- Avoids rewriting working VIB/MB parsers and LangGraph pipeline.
- `pipeline.py` and `telegram_bot.py` share the same SQLite DB file — no IPC needed.
- Telegram's python-telegram-bot library supports webhooks or long-polling; long-polling works without a public IP (ideal for a home server behind NAT).
- systemctl already manages process lifecycle; a second service unit is the simplest addition.

### Alternatives Considered

| Alternative | Rejected Because |
|-------------|-----------------|
| WhatsApp (via Twilio or unofficial API) | Requires paid Twilio account or violates WhatsApp ToS; no free self-hostable option |
| Zalo (Zalo OA API) | Requires a registered Vietnamese business OA; not suitable for personal use; API has strict approval process |
| Email reply loop | Latency is too high (email polling is 24h); no inline buttons; UX is poor for binary category confirmation |
| Discord | No mobile inline buttons API without workarounds; heavier runtime for a home server |
| Single monolithic process | Blocking Telegram long-polling inside the 24h cron job would hold the pipeline process open indefinitely; better as a separate always-on service |

---

## Platform Recommendation: Telegram

**Telegram is recommended** for the following reasons:

| Criterion | Telegram | Zalo | WhatsApp |
|-----------|----------|------|---------|
| Free self-hosted API | ✅ BotFather → free token forever | ❌ Requires business OA approval | ❌ Requires paid Twilio or unofficial lib |
| Inline keyboard buttons | ✅ `InlineKeyboardMarkup` | ⚠️ Limited | ✅ via Twilio |
| Works behind NAT/no public IP | ✅ Long-polling | ❌ Needs webhook | ❌ Needs webhook |
| Python SDK | ✅ `python-telegram-bot` (async, well maintained) | ⚠️ Unofficial libs only | ⚠️ Unofficial libs only |
| Vietnamese language support | ✅ | ✅ | ✅ |
| Home server suitability | ✅ Excellent | ❌ Poor | ❌ Poor |

**Setup steps (one-time, on the home server):**

1. Chat with `@BotFather` on Telegram → `/newbot` → copy the token.
2. Add `TELEGRAM_TOKEN=<token>` and `TELEGRAM_CHAT_ID=<your_chat_id>` to `.env`.
3. Run `python telegram_bot.py` once to verify → then enable the new systemctl service.

> **Tailscale note:** The bot uses long-polling — it initiates outbound HTTPS connections to Telegram's servers. This works fine through Tailscale (or any NAT) because no inbound port needs to be opened. Do NOT configure a webhook URL.

---

## Plain Logic Solution

**Problem statement:** Emails arrive daily; some are bank transaction alerts, some are not. Transactions need to be bucketed into Needs/Wants/Savings-Debt so the user can track the 50/30/20 budget rule. Ambiguous buckets need human confirmation.

**Inputs:**
- **Email stream** — IMAP INBOX messages SINCE last run date (available at pipeline start)
- **LLM classifier** — Qwen 2.5B via Ollama (available on home server, started before pipeline)
- **Merchant cache** — SQLite `merchant_cache` table (available at categorization step)
- **User input** — Telegram inline button tap (available within minutes to hours after pipeline run)

**Output:**
- **`transactions` rows** with `budget_bucket` column set (`Needs` / `Wants` / `Savings-Debt`)
- **`pending_categorizations` rows** cleared as user confirms via Telegram
- **Streamlit dashboard** showing 50/30/20 ring chart and monthly trend

**Transformation:**

1. Fetch all emails SINCE last sync date → list of `{subject, body}` dicts
2. For each email: LLM classifies `is_transactional` (true/false) → skip non-transactional
3. For each transactional email: regex parser extracts `{bank, amount, merchant_raw, timestamp}`
4. Dedup against existing `dedup_key` in `transactions` table → skip duplicates
5. For each new transaction: check `merchant_cache` for known merchant → assign sub-category
6. If not in cache: LLM assigns sub-category + confidence; if confidence < threshold → queue for review
7. Map sub-category → budget bucket using deterministic lookup table
8. Insert transaction row with `budget_bucket`; queue pending rows with `budget_bucket = 'Pending'`
9. Telegram bot (running 24/7) detects new `pending_categorizations` rows → sends user a message with inline buttons `[Needs] [Wants] [Savings/Debt]`
10. User taps button → bot callback updates `transactions.budget_bucket` and clears `pending_categorizations`

**Conditions:**
- If Ollama is not running: pipeline logs error, exits with code 1; systemctl restarts after 5 minutes (configure in service unit)
- If Telegram bot is not running: pending rows accumulate in DB; bot processes backlog when restarted
- If email fetch fails (IMAP auth error): pipeline logs error, exits with code 1; next run retries

---

## Technical Design

### System Architecture Diagram

```
┌──────────────────────────────────────────────────────────────────┐
│  Home Server (Raspberry Pi / Linux Box)                          │
│                                                                  │
│  ┌─────────────────┐   every 24h    ┌────────────────────────┐  │
│  │  systemctl timer│ ─────────────► │  pipeline.py           │  │
│  └─────────────────┘                │  (LangGraph DAG)        │  │
│                                     │                          │  │
│  ┌─────────────────┐  always-on     │  ① fetch_imap_emails   │  │
│  │  systemctl svc  │ ─────────────► │  ② classify_transact.  │  │
│  │  (dashboard)    │                │  ③ parse_and_dedup     │  │
│  └─────────────────┘                │  ④ categorize_store    │  │
│                                     │  ⑤ notify_telegram     │  │
│  ┌─────────────────┐  always-on     └────────────┬───────────┘  │
│  │  systemctl svc  │                             │               │
│  │  (telegram bot) │◄────── pending rows ────────┘               │
│  └────────┬────────┘                                             │
│           │ Telegram                             ┌────────────┐  │
│           │ long-poll    ┌───────────────────┐   │  SQLite DB │  │
│           │◄────────────►│  Telegram servers │   │  finance.db│  │
│           │              └───────────────────┘   └─────┬──────┘  │
│           │ user tap                                    │         │
│           └─────── UPDATE budget_bucket ───────────────┘         │
│                                                                  │
│  ┌─────────────────┐  always-on                                  │
│  │  Streamlit app  │◄──────── queries ──────────────────────────  │
│  │  (app.py)       │  (READ-ONLY from SQLite)                    │
│  └─────────────────┘                                             │
│                                                                  │
│  ┌─────────────────┐                                             │
│  │  Ollama         │◄──── pipeline calls LLM ──────────────────  │
│  │  (Qwen 2.5B)    │                                             │
│  └─────────────────┘                                             │
└──────────────────────────────────────────────────────────────────┘
```

### Data Model

#### SQLite Schema Changes (additive — no breaking changes to existing tables)

```sql
-- EXISTING tables: transactions, merchant_cache, pending_categorizations, sync_state
-- (no schema changes to existing tables — only additive columns)

-- New column on transactions (migration: idempotent — wrapped in try/except in db.py)
-- ALTER TABLE transactions ADD COLUMN budget_bucket TEXT NOT NULL DEFAULT 'Pending';
-- Values: 'Needs' | 'Wants' | 'Savings-Debt' | 'Pending'

-- New table: budget bucket mapping (seed data at startup)
CREATE TABLE IF NOT EXISTS budget_bucket_map (
    sub_category  TEXT PRIMARY KEY,
    budget_bucket TEXT NOT NULL  -- 'Needs' | 'Wants' | 'Savings-Debt'
);

-- New table: monthly pre-aggregated summary (refreshed by pipeline after each run)
CREATE TABLE IF NOT EXISTS monthly_summary (
    month         TEXT NOT NULL,    -- 'YYYY-MM'
    budget_bucket TEXT NOT NULL,    -- 'Needs' | 'Wants' | 'Savings-Debt'
    currency      TEXT NOT NULL DEFAULT 'VND',  -- guards against mixed-currency totals
    total_amount  REAL NOT NULL DEFAULT 0,
    tx_count      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (month, budget_bucket, currency)
);
```

> **Migration safety (item 1):** `ALTER TABLE ... ADD COLUMN` raises `sqlite3.OperationalError` if the column already exists. Wrap in `get_conn()` with:
> ```python
> try:
>     conn.execute("ALTER TABLE transactions ADD COLUMN budget_bucket TEXT NOT NULL DEFAULT 'Pending'")
> except sqlite3.OperationalError:
>     pass  # column already exists — idempotent
> ```

> **Currency safety (item 13):** `monthly_summary` includes `currency` in its PRIMARY KEY. All aggregations filter `WHERE currency = 'VND'` by default; international transactions (USD, etc.) are stored separately and shown with a currency label in the dashboard.

#### Budget Bucket Mapping Table (seed data)

| sub_category | budget_bucket |
|---|---|
| Food & Drink | Needs |
| Groceries | Needs |
| Transport | Needs |
| Utilities | Needs |
| Health | Needs |
| Shopping | Wants |
| Entertainment | Wants |
| Subscriptions | Wants |
| Travel | Wants |
| Other | Wants |
| Savings | Savings-Debt |
| Debt Payment | Savings-Debt |

> Note: `Savings` and `Debt Payment` are new sub-categories added to `CATEGORIES` list in `pipeline.py`.

#### Questions the System Must Answer

| # | Question | Required For |
|---|---|---|
| Q1 | What is total spend per budget bucket this month? | 50/30/20 ring chart |
| Q2 | What is my spending trend per bucket over last 6 months? | Monthly trend line chart |
| Q3 | Which transactions are still pending budget bucket confirmation? | Pending review banner |
| Q4 | What are the top 10 merchants by total spend this month? | Merchant leaderboard |
| Q5 | What is my actual 50/30/20 split vs target? | Compliance indicator |

#### Query Validation

**Q1: Total spend per bucket this month**
```sql
SELECT budget_bucket, SUM(amount) AS total
FROM transactions
WHERE occurred_at >= date('now', 'start of month')
  AND is_refund = 0
  AND budget_bucket != 'Pending'
GROUP BY budget_bucket;
```
- ✅ Deterministic: `budget_bucket` is an enum-constrained TEXT; `occurred_at` is ISO-8601 sortable.
- ✅ Complete: covers all committed transactions in the current calendar month.

**Q2: Monthly trend per bucket (last 6 months)**
```sql
SELECT month, budget_bucket, total_amount
FROM monthly_summary
WHERE month >= strftime('%Y-%m', date('now', '-5 months'))
ORDER BY month ASC, budget_bucket ASC;
```
- ✅ Deterministic: pre-aggregated by pipeline; PRIMARY KEY ensures one row per (month, bucket).

**Q3: Pending transactions awaiting confirmation**
```sql
SELECT p.*, t.budget_bucket
FROM pending_categorizations p
JOIN transactions t ON t.dedup_key = p.tx_dedup_key
WHERE p.status = 'pending';
```
- ✅ Complete: covers all rows not yet confirmed by user.

---

### Data Flow Diagram

```
Gmail INBOX (IMAP)
        │  raw RFC822 messages (SINCE last_since_date)
        ▼
┌───────────────────────────────┐
│ node_fetch_imap               │
│ Input:  IMAP credentials      │
│ Output: list[{subject, body}] │
└───────────────┬───────────────┘
                │ raw email dicts
                ▼
┌───────────────────────────────┐
│ node_classify_transactional   │  ← NEW NODE
│ Input:  {subject, body}       │
│ Model:  Qwen 2.5B via Ollama  │
│ Output: list[{..., is_tx}]    │
│ Filters: drops is_tx=False    │
└───────────────┬───────────────┘
                │ transactional email dicts only
                ▼
┌───────────────────────────────┐
│ node_parse_and_dedup          │  ← EXISTING (unchanged)
│ Input:  transactional emails  │
│ Parsers: VIB regex / MB regex │
│ Output: list[tx dicts]        │
│ Filters: drops known dedup_key│
└───────────────┬───────────────┘
                │ new, parsed transaction dicts
                ▼
┌───────────────────────────────┐
│ node_categorize_and_store     │  ← EXISTING + budget_bucket column
│ Input:  tx dicts              │
│ Cache:  merchant_cache table  │
│ LLM:    Qwen 2.5B (fallback)  │
│ Budget: budget_bucket_map     │
│ Output: transactions INSERT   │
│         pending_categorizat.  │
└───────────────┬───────────────┘
                │ pending rows inserted to DB
                ▼
┌───────────────────────────────┐
│ node_notify_telegram          │  ← NEW NODE
│ Input:  pending tx rows       │
│ Action: send Telegram message │
│         with InlineKeyboard   │
│ Output: Telegram message sent │
└───────────────────────────────┘

─── async, separate process ────────────────────────────────────────

Telegram servers
        │  CallbackQuery (button tap)
        ▼
┌───────────────────────────────┐
│ telegram_bot.py               │  ← NEW SERVICE
│ Handler: callback_query       │
│ Action: UPDATE transactions   │
│         SET budget_bucket=?   │
│         UPDATE pending → done │
│ Action: refresh monthly_summ. │
└───────────────────────────────┘

─── read-only queries ──────────────────────────────────────────────

┌───────────────────────────────┐
│ app.py (Streamlit)            │  ← UPGRADED
│ Reads: transactions           │
│        monthly_summary        │
│        pending_categorizations│
│ Renders: 50/30/20 ring chart  │
│          monthly trend chart  │
│          merchant leaderboard │
│          pending review banner│
└───────────────────────────────┘
```

---

### Data Flow — Each Pipeline Stage

**Data Point: `is_transactional` classification**
- **Origin**: Qwen 2.5B prompt given `{subject, body}` of each email
- **Transformations**: Raw email → LLM binary classification (`true`/`false`) → filter step drops `false`
- **Destination**: In-memory filter; not persisted (stateless classification)
- **Failure Handling**: If Ollama unavailable → catch `httpx.ConnectError` → log error, raise to pipeline → systemctl restarts pipeline after 5 min

**Data Point: `budget_bucket`**
- **Origin**: Deterministic lookup in `budget_bucket_map` table using `sub_category` as key
- **Transformations**: `sub_category` (from LLM or cache) → `SELECT budget_bucket FROM budget_bucket_map WHERE sub_category = ?`
- **Destination**: `transactions.budget_bucket` column; also `pending_categorizations` rows for unconfirmed
- **Failure Handling**: If `sub_category` not in map → default to `'Wants'` and log warning

**Data Point: Telegram notification**
- **Origin**: `pending_categorizations` rows inserted in current pipeline run
- **Transformations**: Row dict → Python dict → Telegram `send_message` with `InlineKeyboardMarkup`
- **Destination**: Telegram chat (user's phone); no DB write at this step
- **Failure Handling**: If Telegram API unreachable → log warning, skip notification; bot will process backlog on restart

**Data Point: User-confirmed `budget_bucket`**
- **Origin**: Telegram `CallbackQuery.data` (button tap by user)
- **Transformations**: `callback_data` string (e.g. `"confirm:dedup_key:Needs"`) → parse dedup_key + bucket → SQL UPDATE
- **Destination**: `transactions.budget_bucket` updated; `pending_categorizations.status = 'resolved'`; `monthly_summary` refreshed
- **Failure Handling**: If DB write fails → bot answers callback with error message; row remains pending

---

### New Modules

#### `budget.py` — Budget Engine

**Purpose:** Owns 50/30/20 mapping, aggregation queries, and `monthly_summary` refresh. Imported by both `pipeline.py` and `app.py`.

```python
BUCKET_MAP: dict[str, str] = {
    "Food & Drink": "Needs",
    "Groceries": "Needs",
    "Transport": "Needs",
    "Utilities": "Needs",
    "Health": "Needs",
    "Shopping": "Wants",
    "Entertainment": "Wants",
    "Subscriptions": "Wants",
    "Travel": "Wants",
    "Other": "Wants",
    "Savings": "Savings-Debt",
    "Debt Payment": "Savings-Debt",
}

def get_bucket(sub_category: str) -> str:
    """Return budget bucket for a sub_category; defaults to 'Wants' if unknown."""
    return BUCKET_MAP.get(sub_category, "Wants")

def seed_bucket_map(conn: sqlite3.Connection) -> None:
    """Idempotently seed budget_bucket_map table from BUCKET_MAP."""

def refresh_monthly_summary(conn: sqlite3.Connection) -> None:
    """Recompute monthly_summary for the current month from transactions table."""

def get_monthly_buckets(conn: sqlite3.Connection, months: int = 6) -> pd.DataFrame:
    """Return monthly_summary for the last N months as a DataFrame."""

def get_current_month_split(conn: sqlite3.Connection) -> dict[str, float]:
    """Return {'Needs': X, 'Wants': Y, 'Savings-Debt': Z} for current month."""

def get_top_merchants(conn: sqlite3.Connection, limit: int = 10) -> pd.DataFrame:
    """Return top N merchants by total spend this month."""
```

#### `telegram_bot.py` — Telegram Bot Service

**Purpose:** Long-polling Telegram bot that (1) is woken by `pipeline.py` writing pending rows, (2) sends Telegram messages with inline buttons, (3) handles callback queries to confirm categories.

> **Circular import guard (item 4):** `pipeline.py` must NOT import `telegram_bot.py`'s `Application` or long-polling runtime — that would start the event loop inside the pipeline process. Instead, `telegram_bot.py` exposes a **standalone `notify_pending(pending_rows)`** function that creates a short-lived `Bot` instance (no `Application`) for fire-and-forget sends. `pipeline.py` imports only this function.
>
> ```python
> # telegram_bot.py exposes two entry points:
> # 1. notify_pending(rows) — used by pipeline.py (no event loop, no long-polling)
> # 2. main() — starts the full Application with long-polling (used by telegram_bot.service)
> ```

```python
# Key dependencies:
# pip install python-telegram-bot[job-queue]

from telegram import Bot, InlineKeyboardMarkup, InlineKeyboardButton, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes

BUCKETS = ["Needs", "Wants", "Savings-Debt"]
BUCKET_ABBREV = {"Needs": "N", "Wants": "W", "Savings-Debt": "S"}
ABBREV_BUCKET = {v: k for k, v in BUCKET_ABBREV.items()}

async def notify_pending(pending_rows: list[dict]) -> None:
    """
    Standalone fire-and-forget send. Called by pipeline.py after inserting pending rows.
    Creates a short-lived Bot instance; does NOT start long-polling.
    Records sent message IDs in telegram_sent table to prevent duplicate sends.
    callback_data format: "c:{pending_id}:{bucket_abbrev}" (max 11 bytes, within 64-byte Telegram limit)
    """

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Parse callback_data ("c:{pending_id}:{abbrev}"), expand abbrev → full bucket name,
    update transactions.budget_bucket, resolve pending_categorizations row,
    refresh monthly_summary (BEGIN IMMEDIATE transaction to avoid race with pipeline),
    answer the callback query with a confirmation message, remove inline buttons.
    """

async def poll_pending(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    JobQueue job run every 5 minutes. Checks pending_categorizations LEFT JOIN telegram_sent
    WHERE telegram_sent.pending_id IS NULL — sends only rows not yet notified.
    Prevents double-sends when pipeline already called notify_pending() in the same run.
    """

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /status command: replies with pending count + last pipeline run timestamp from sync_state.
    """

async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    /skip <id> command: marks pending_categorizations row as 'skipped';
    removes from future Telegram sends without assigning a bucket.
    Use when a transaction is a known duplicate or test entry.
    """

def main() -> None:
    """Entry point for telegram_bot.service. Starts Application with long-polling."""
```

#### `telegram_sent` table (new, in `db.py`)

```sql
CREATE TABLE IF NOT EXISTS telegram_sent (
    pending_id   INTEGER PRIMARY KEY,  -- FK to pending_categorizations.id (short surrogate key)
    sent_at      TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    message_id   INTEGER
);
```

> **Dedup logic (item 7):** `poll_pending` checks `telegram_sent.pending_id` before sending each message. If a row exists, it is skipped. `node_notify_telegram` in the pipeline also inserts into `telegram_sent` immediately after sending, so the bot's 5-minute poll never re-sends a message already dispatched by the pipeline run.

> **`callback_data` length (item 2):** Telegram's `callback_data` is capped at **64 bytes**. The SHA-256 `dedup_key` is 64 hex characters alone — it cannot be used directly. Use `pending_categorizations.id` (a short integer) as the surrogate:
> ```python
> # Format: "c:{pending_id}:{bucket_abbrev}"
> # e.g. "c:42:N" = Needs, "c:42:W" = Wants, "c:42:S" = Savings-Debt
> # Longest possible: "c:9999999:S" = 11 bytes ✅ (well within 64-byte limit)
> BUCKET_ABBREV = {"Needs": "N", "Wants": "W", "Savings-Debt": "S"}
> ABBREV_BUCKET = {v: k for k, v in BUCKET_ABBREV.items()}
> ```
> The callback handler reverses the abbreviation back to the full bucket name before the DB write.

---

### 50/30/20 Budget Engine

**Target split:** 50% Needs, 30% Wants, 20% Savings-Debt (of monthly income or monthly spend total).

**Compliance calculation (spend-based, since income is not tracked):**

```python
def compute_compliance(split: dict[str, float]) -> dict[str, dict]:
    """
    Given current month's spend per bucket, compute:
    - actual % of total spend
    - target %
    - over/under delta
    """
    total = sum(split.values()) or 1.0
    targets = {"Needs": 0.50, "Wants": 0.30, "Savings-Debt": 0.20}
    return {
        bucket: {
            "actual_pct": split.get(bucket, 0) / total,
            "target_pct": targets[bucket],
            "delta_pct": (split.get(bucket, 0) / total) - targets[bucket],
            "amount": split.get(bucket, 0),
        }
        for bucket in targets
    }
```

---

### Telegram Bot Integration

#### Message Format (sent per pending transaction)

```
💳 New Transaction — Needs your category:

🏦 Bank:    VIB
🛍️  Merchant: PHE LA GOLDVIEW
💰 Amount:  203,000 VND
📅 Date:    21/12/2026 18:15
🤔 Suggested: Food & Drink (68% confidence)

Which budget bucket does this belong to?
```

**Inline keyboard:**
```
[ ✅ Needs ]  [ 🛍️ Wants ]  [ 💰 Savings/Debt ]
```

#### Callback Flow

```
User taps "✅ Needs"
   → callback_data = "c:42:N"   (pending_id=42, bucket_abbrev="N")
   → bot parses: pending_id=42, bucket="Needs"
   → SELECT tx_dedup_key FROM pending_categorizations WHERE id=42
   → UPDATE transactions SET budget_bucket='Needs' WHERE dedup_key=?
   → UPDATE pending_categorizations SET status='resolved' WHERE id=42
   → BEGIN IMMEDIATE; refresh monthly_summary for current month; COMMIT
   → bot.answer_callback_query("✅ Saved as Needs!")
   → bot.edit_message_reply_markup(reply_markup=None)  # remove buttons
```

#### Bot Commands

| Command | Description |
|---|---|
| `/status` | Replies with pending count + last pipeline run timestamp from `sync_state` |
| `/skip <id>` | Marks a `pending_categorizations` row as `'skipped'` — won't be re-sent; use for test/duplicate entries |

These are registered with `@BotFather` via `/setcommands` for autocomplete in the chat.

```
TELEGRAM_TOKEN=<BotFather token>
TELEGRAM_CHAT_ID=<your personal chat ID — get with @userinfobot>
```

---

### Streamlit Dashboard Upgrade

The existing `app.py` is restructured into pages using `st.sidebar` navigation.

> **Tailscale access:** The dashboard runs on the home server at port 8501. Access it from any device on your tailnet at `http://<hostname>.ts.net:8501` or the Tailscale IP. No port forwarding or public exposure needed.

| Page | Contents |
|---|---|
| **Overview** | KPI tiles + 50/30/20 ring chart + compliance bar |
| **Transactions** | Full transaction table with filter + pending review banner |
| **Budget Trend** | Monthly stacked bar chart (last 6 months) |
| **Merchants** | Top 10 merchant leaderboard + spend breakdown |

---

### Error Handling

| Scenario | Detection | Recovery | User Impact |
|---|---|---|---|
| Ollama not running | `httpx.ConnectError` on LLM call | Log error, pipeline exits code 1, systemctl restart after 5 min | Pipeline skips that run; retries next day |
| IMAP auth failure | `imaplib.IMAP4.error` | Log error, raise exception, pipeline exits | Next 24h run retries |
| Telegram API down | `telegram.error.NetworkError` | Log warning, skip notification; `poll_pending` retries in 5 min | User gets notification later |
| Duplicate email | Dedup key already in DB | Skip silently, increment `skipped_dupes` counter | No impact |
| Unknown sub_category in bucket map | `get_bucket()` falls back to `'Wants'` | Log warning | Transaction classified as Wants |
| DB locked (concurrent writes) | `sqlite3.OperationalError: database is locked` | Retry up to 3x with 1s delay | Rare; at most 1s delay |

**Retry Strategy:**
- Telegram callbacks: retry up to 3 times on network errors with exponential backoff (1s, 2s, 4s).
- DB writes: retry up to 3 times on lock errors with 1s sleep.

---

## Mock UI Design

> **Rendering note:** The SVG diagrams below render in GitHub, GitLab, and VS Code Markdown preview. If your viewer shows raw XML, open the file in a browser or VS Code with the Markdown preview pane.

---

### Overview Page — Full Dashboard

<!-- SVG: Overview page — KPI tiles, donut chart, compliance meter, sidebar nav -->
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 580" width="960" height="580" font-family="'Segoe UI',Arial,sans-serif">
  <!-- Background -->
  <rect width="960" height="580" fill="#0f172a"/>

  <!-- ── Topbar ── -->
  <rect x="0" y="0" width="960" height="52" fill="#1e293b"/>
  <text x="20" y="34" fill="#f8fafc" font-size="20" font-weight="700">💰 Finance Dashboard</text>
  <text x="700" y="34" fill="#94a3b8" font-size="13">🔄 Last pipeline run: 04:00  •  Dec 2026</text>

  <!-- ── Sidebar ── -->
  <rect x="0" y="52" width="190" height="528" fill="#1e293b"/>
  <!-- Active nav item -->
  <rect x="0" y="90" width="190" height="40" fill="#334155" rx="0"/>
  <rect x="0" y="90" width="4" height="40" fill="#38bdf8"/>
  <text x="20" y="116" fill="#f8fafc" font-size="14" font-weight="600">📊  Overview</text>
  <text x="20" y="156" fill="#94a3b8" font-size="14">📋  Transactions</text>
  <text x="20" y="196" fill="#94a3b8" font-size="14">📈  Budget Trend</text>
  <text x="20" y="236" fill="#94a3b8" font-size="14">🏪  Merchants</text>
  <!-- Sidebar divider -->
  <line x1="10" y1="258" x2="180" y2="258" stroke="#334155" stroke-width="1"/>
  <text x="20" y="285" fill="#64748b" font-size="11">MONTH</text>
  <text x="20" y="308" fill="#f8fafc" font-size="13">December 2026</text>
  <text x="20" y="340" fill="#64748b" font-size="11">MODEL</text>
  <text x="20" y="363" fill="#f8fafc" font-size="13">Qwen 2.5B (local)</text>

  <!-- ── Main content area ── -->

  <!-- KPI Tile 1: Transactions -->
  <rect x="208" y="68" width="168" height="82" rx="10" fill="#1e293b"/>
  <text x="224" y="90" fill="#94a3b8" font-size="12">Transactions</text>
  <text x="224" y="122" fill="#f8fafc" font-size="30" font-weight="700">127</text>
  <text x="224" y="142" fill="#4ade80" font-size="12">↑ 14 this week</text>

  <!-- KPI Tile 2: Total Spend -->
  <rect x="388" y="68" width="168" height="82" rx="10" fill="#1e293b"/>
  <text x="404" y="90" fill="#94a3b8" font-size="12">Total Spend</text>
  <text x="404" y="122" fill="#f8fafc" font-size="22" font-weight="700">8,420,000</text>
  <text x="404" y="142" fill="#94a3b8" font-size="12">VND this month</text>

  <!-- KPI Tile 3: Pending Review -->
  <rect x="568" y="68" width="168" height="82" rx="10" fill="#1e293b"/>
  <rect x="568" y="68" width="168" height="82" rx="10" fill="none" stroke="#f59e0b" stroke-width="1.5"/>
  <text x="584" y="90" fill="#94a3b8" font-size="12">Pending Review</text>
  <text x="584" y="122" fill="#f59e0b" font-size="30" font-weight="700">3</text>
  <text x="584" y="142" fill="#f59e0b" font-size="12">⚠ awaiting confirmation</text>

  <!-- KPI Tile 4: Savings -->
  <rect x="748" y="68" width="168" height="82" rx="10" fill="#1e293b"/>
  <text x="764" y="90" fill="#94a3b8" font-size="12">Savings-Debt</text>
  <text x="764" y="122" fill="#f8fafc" font-size="22" font-weight="700">1,432,000</text>
  <text x="764" y="142" fill="#f87171" font-size="12">↓ 3% under target</text>

  <!-- ── Donut Chart (50/30/20) ── -->
  <rect x="208" y="166" width="310" height="260" rx="10" fill="#1e293b"/>
  <text x="224" y="190" fill="#f8fafc" font-size="14" font-weight="600">50/30/20 Budget Split</text>

  <!-- Donut — drawn as stacked arcs approximated by paths -->
  <!-- Needs 52% → 187.2° of 360°  (from -90° to 97.2°) -->
  <!-- Wants 31% → 111.6°  (97.2° to 208.8°) -->
  <!-- Savings 17% → 61.2°  (208.8° to 270°) -->
  <!-- Center 363,296 radius outer=90 inner=58 -->

  <!-- Needs arc (teal/green) ~187° clockwise from top -->
  <path d="M363,206 A90,90 0 0,1 452.7,311.4 L419.5,294.6 A58,58 0 0,0 363,238 Z" fill="#4ade80"/>
  <!-- continue needs arc second half -->
  <path d="M452.7,311.4 A90,90 0 0,1 300.6,338.3 L317.5,310.3 A58,58 0 0,0 419.5,294.6 Z" fill="#4ade80"/>
  <!-- Wants arc (blue) ~112° -->
  <path d="M300.6,338.3 A90,90 0 0,1 273.1,282.0 L305.2,282.0 A58,58 0 0,0 317.5,310.3 Z" fill="#38bdf8"/>
  <!-- continue wants -->
  <path d="M273.1,282.0 A90,90 0 0,1 303.5,217.6 L322.5,239.3 A58,58 0 0,0 305.2,282.0 Z" fill="#38bdf8"/>
  <!-- Savings arc (red/amber) ~61° -->
  <path d="M303.5,217.6 A90,90 0 0,1 363,206 L363,238 A58,58 0 0,0 322.5,239.3 Z" fill="#f87171"/>
  <!-- Center hole fill -->
  <circle cx="363" cy="296" r="57" fill="#1e293b"/>
  <!-- Center label -->
  <text x="363" y="289" text-anchor="middle" fill="#f8fafc" font-size="18" font-weight="700">8.4M</text>
  <text x="363" y="308" text-anchor="middle" fill="#94a3b8" font-size="11">VND total</text>

  <!-- Legend -->
  <rect x="230" y="390" width="12" height="12" rx="3" fill="#4ade80"/>
  <text x="248" y="401" fill="#f8fafc" font-size="12">Needs  52%</text>
  <rect x="320" y="390" width="12" height="12" rx="3" fill="#38bdf8"/>
  <text x="338" y="401" fill="#f8fafc" font-size="12">Wants  31%</text>
  <rect x="410" y="390" width="12" height="12" rx="3" fill="#f87171"/>
  <text x="428" y="401" fill="#f8fafc" font-size="12">Savings  17%</text>

  <!-- ── Compliance Meter ── -->
  <rect x="530" y="166" width="386" height="260" rx="10" fill="#1e293b"/>
  <text x="546" y="190" fill="#f8fafc" font-size="14" font-weight="600">Compliance Meter</text>

  <!-- Needs row -->
  <text x="546" y="224" fill="#94a3b8" font-size="12">Needs</text>
  <text x="800" y="224" fill="#4ade80" font-size="12" text-anchor="end">52%  +2%  🟡</text>
  <!-- track bg -->
  <rect x="546" y="230" width="354" height="10" rx="5" fill="#334155"/>
  <!-- actual fill 52% -->
  <rect x="546" y="230" width="184" height="10" rx="5" fill="#4ade80"/>
  <!-- target marker 50% -->
  <rect x="723" y="226" width="2" height="18" fill="#f8fafc" opacity="0.6"/>
  <text x="725" y="260" fill="#64748b" font-size="10">target 50%</text>

  <!-- Wants row -->
  <text x="546" y="286" fill="#94a3b8" font-size="12">Wants</text>
  <text x="800" y="286" fill="#fbbf24" font-size="12" text-anchor="end">31%  +1%  🟡</text>
  <rect x="546" y="292" width="354" height="10" rx="5" fill="#334155"/>
  <rect x="546" y="292" width="110" height="10" rx="5" fill="#38bdf8"/>
  <rect x="652" y="288" width="2" height="18" fill="#f8fafc" opacity="0.6"/>
  <text x="654" y="322" fill="#64748b" font-size="10">target 30%</text>

  <!-- Savings row -->
  <text x="546" y="348" fill="#94a3b8" font-size="12">Savings-Debt</text>
  <text x="800" y="348" fill="#f87171" font-size="12" text-anchor="end">17%  -3%  🔴</text>
  <rect x="546" y="354" width="354" height="10" rx="5" fill="#334155"/>
  <rect x="546" y="354" width="60" height="10" rx="5" fill="#f87171"/>
  <rect x="617" y="350" width="2" height="18" fill="#f8fafc" opacity="0.6"/>
  <text x="619" y="380" fill="#64748b" font-size="10">target 20%</text>

  <!-- Advice callout -->
  <rect x="546" y="398" width="354" height="22" rx="6" fill="#1c2a1a"/>
  <text x="556" y="413" fill="#4ade80" font-size="11">💡 Tip: Move 25,260 VND/day from Wants to Savings to hit 20% target</text>

  <!-- ── Bottom: Recent Transactions strip ── -->
  <rect x="208" y="440" width="728" height="118" rx="10" fill="#1e293b"/>
  <text x="224" y="462" fill="#f8fafc" font-size="13" font-weight="600">Recent Transactions</text>
  <text x="860" y="462" fill="#38bdf8" font-size="12" text-anchor="end">View all →</text>

  <!-- Table header -->
  <rect x="208" y="468" width="728" height="20" fill="#0f172a"/>
  <text x="224" y="482" fill="#64748b" font-size="11">DATE</text>
  <text x="330" y="482" fill="#64748b" font-size="11">MERCHANT</text>
  <text x="570" y="482" fill="#64748b" font-size="11">AMOUNT (VND)</text>
  <text x="720" y="482" fill="#64748b" font-size="11">BUCKET</text>
  <text x="840" y="482" fill="#64748b" font-size="11">BANK</text>

  <!-- Row 1 -->
  <text x="224" y="505" fill="#94a3b8" font-size="12">21/12</text>
  <text x="330" y="505" fill="#f8fafc" font-size="12">Phe La Goldview</text>
  <text x="570" y="505" fill="#f8fafc" font-size="12">203,000</text>
  <rect x="718" y="493" width="58" height="18" rx="9" fill="#14532d"/>
  <text x="747" y="506" text-anchor="middle" fill="#4ade80" font-size="11">Needs</text>
  <text x="840" y="505" fill="#94a3b8" font-size="12">VIB</text>

  <!-- Row 2 -->
  <text x="224" y="525" fill="#94a3b8" font-size="12">19/12</text>
  <text x="330" y="525" fill="#f8fafc" font-size="12">Tai-Po</text>
  <text x="570" y="525" fill="#f8fafc" font-size="12">2,572,000</text>
  <rect x="718" y="513" width="52" height="18" rx="9" fill="#1e3a5f"/>
  <text x="744" y="526" text-anchor="middle" fill="#38bdf8" font-size="11">Wants</text>
  <text x="840" y="525" fill="#94a3b8" font-size="12">MB</text>

  <!-- Row 3 pending -->
  <text x="224" y="545" fill="#94a3b8" font-size="12">15/12</text>
  <text x="330" y="545" fill="#f8fafc" font-size="12">Unknown Merchant</text>
  <text x="570" y="545" fill="#f8fafc" font-size="12">450,000</text>
  <rect x="718" y="533" width="62" height="18" rx="9" fill="#451a03"/>
  <text x="749" y="546" text-anchor="middle" fill="#f59e0b" font-size="11">⏳ Pending</text>
  <text x="840" y="545" fill="#94a3b8" font-size="12">MB</text>
</svg>

---

### Transactions Page — Pending Review Banner

<!-- SVG: Transactions page with ⚠ pending review banner and inline confirmation buttons -->
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 400" width="960" height="400" font-family="'Segoe UI',Arial,sans-serif">
  <rect width="960" height="400" fill="#0f172a"/>
  <!-- Topbar -->
  <rect x="0" y="0" width="960" height="52" fill="#1e293b"/>
  <text x="20" y="34" fill="#f8fafc" font-size="20" font-weight="700">💰 Finance Dashboard</text>
  <text x="700" y="34" fill="#94a3b8" font-size="13">📋  Transactions</text>
  <!-- Sidebar slim -->
  <rect x="0" y="52" width="190" height="348" fill="#1e293b"/>
  <text x="20" y="92" fill="#94a3b8" font-size="14">📊  Overview</text>
  <rect x="0" y="104" width="190" height="40" fill="#334155"/>
  <rect x="0" y="104" width="4" height="40" fill="#38bdf8"/>
  <text x="20" y="130" fill="#f8fafc" font-size="14" font-weight="600">📋  Transactions</text>
  <text x="20" y="168" fill="#94a3b8" font-size="14">📈  Budget Trend</text>
  <text x="20" y="206" fill="#94a3b8" font-size="14">🏪  Merchants</text>

  <!-- ⚠ Pending Banner -->
  <rect x="208" y="62" width="732" height="90" rx="8" fill="#451a03"/>
  <rect x="208" y="62" width="4" height="90" fill="#f59e0b" rx="2"/>
  <text x="226" y="84" fill="#f59e0b" font-size="14" font-weight="600">⚠  3 transactions need your budget category</text>
  <text x="226" y="104" fill="#fcd34d" font-size="12">Review in Telegram, or confirm inline below:</text>

  <!-- Inline confirm row 1 -->
  <text x="226" y="130" fill="#f8fafc" font-size="12">PHE LA GOLDVIEW / 203,000 VND</text>
  <!-- Needs button -->
  <rect x="470" y="118" width="68" height="22" rx="11" fill="#14532d"/>
  <text x="504" y="133" text-anchor="middle" fill="#4ade80" font-size="12">✅ Needs</text>
  <!-- Wants button -->
  <rect x="546" y="118" width="62" height="22" rx="11" fill="#1e3a5f"/>
  <text x="577" y="133" text-anchor="middle" fill="#38bdf8" font-size="12">🛍 Wants</text>
  <!-- Savings button -->
  <rect x="616" y="118" width="88" height="22" rx="11" fill="#3b1f1f"/>
  <text x="660" y="133" text-anchor="middle" fill="#f87171" font-size="12">💰 Savings/Debt</text>

  <!-- Filter bar -->
  <rect x="208" y="162" width="732" height="38" rx="6" fill="#1e293b"/>
  <text x="224" y="186" fill="#94a3b8" font-size="12">Filter: </text>
  <rect x="264" y="170" width="90" height="22" rx="6" fill="#334155"/>
  <text x="309" y="186" text-anchor="middle" fill="#f8fafc" font-size="12">All Banks ▾</text>
  <rect x="362" y="170" width="100" height="22" rx="6" fill="#334155"/>
  <text x="412" y="186" text-anchor="middle" fill="#f8fafc" font-size="12">All Buckets ▾</text>
  <rect x="470" y="170" width="90" height="22" rx="6" fill="#334155"/>
  <text x="515" y="186" text-anchor="middle" fill="#f8fafc" font-size="12">Dec 2026 ▾</text>
  <rect x="800" y="170" width="128" height="22" rx="6" fill="#0f4c75"/>
  <text x="864" y="186" text-anchor="middle" fill="#f8fafc" font-size="12">🔍 Search</text>

  <!-- Table header -->
  <rect x="208" y="204" width="732" height="24" fill="#0f172a"/>
  <text x="224" y="220" fill="#64748b" font-size="11">DATE</text>
  <text x="310" y="220" fill="#64748b" font-size="11">BANK</text>
  <text x="380" y="220" fill="#64748b" font-size="11">MERCHANT</text>
  <text x="590" y="220" fill="#64748b" font-size="11">AMOUNT</text>
  <text x="700" y="220" fill="#64748b" font-size="11">BUCKET</text>
  <text x="840" y="220" fill="#64748b" font-size="11">SOURCE</text>

  <!-- Row 1 -->
  <rect x="208" y="228" width="732" height="34" fill="#1e293b"/>
  <text x="224" y="250" fill="#94a3b8" font-size="12">21/12/2026</text>
  <text x="310" y="250" fill="#f8fafc" font-size="12">VIB</text>
  <text x="380" y="250" fill="#f8fafc" font-size="12">Phe La Goldview</text>
  <text x="590" y="250" fill="#f8fafc" font-size="12">203,000 VND</text>
  <rect x="698" y="236" width="58" height="18" rx="9" fill="#14532d"/>
  <text x="727" y="249" text-anchor="middle" fill="#4ade80" font-size="11">Needs</text>
  <text x="840" y="250" fill="#64748b" font-size="11">llm</text>

  <!-- Row 2 -->
  <rect x="208" y="262" width="732" height="34" fill="#162032"/>
  <text x="224" y="284" fill="#94a3b8" font-size="12">19/12/2026</text>
  <text x="310" y="284" fill="#f8fafc" font-size="12">MB</text>
  <text x="380" y="284" fill="#f8fafc" font-size="12">Tai-Po</text>
  <text x="590" y="284" fill="#f8fafc" font-size="12">2,572,000 VND</text>
  <rect x="698" y="270" width="52" height="18" rx="9" fill="#1e3a5f"/>
  <text x="724" y="283" text-anchor="middle" fill="#38bdf8" font-size="11">Wants</text>
  <text x="840" y="284" fill="#64748b" font-size="11">cache_user</text>

  <!-- Row 3 (pending) -->
  <rect x="208" y="296" width="732" height="34" fill="#1e293b"/>
  <text x="224" y="318" fill="#94a3b8" font-size="12">15/12/2026</text>
  <text x="310" y="318" fill="#f8fafc" font-size="12">MB</text>
  <text x="380" y="318" fill="#f8fafc" font-size="12">Unknown Merchant</text>
  <text x="590" y="318" fill="#f8fafc" font-size="12">450,000 VND</text>
  <rect x="698" y="304" width="68" height="18" rx="9" fill="#451a03"/>
  <text x="732" y="317" text-anchor="middle" fill="#f59e0b" font-size="11">⏳ Pending</text>
  <text x="840" y="318" fill="#64748b" font-size="11">pending</text>

  <!-- Row 4 -->
  <rect x="208" y="330" width="732" height="34" fill="#162032"/>
  <text x="224" y="352" fill="#94a3b8" font-size="12">18/12/2026</text>
  <text x="310" y="352" fill="#f8fafc" font-size="12">VIB</text>
  <text x="380" y="352" fill="#f8fafc" font-size="12">Grab</text>
  <text x="590" y="352" fill="#f8fafc" font-size="12">85,000 VND</text>
  <rect x="698" y="338" width="58" height="18" rx="9" fill="#14532d"/>
  <text x="727" y="351" text-anchor="middle" fill="#4ade80" font-size="11">Needs</text>
  <text x="840" y="352" fill="#64748b" font-size="11">cache_user</text>

  <!-- Pagination -->
  <text x="224" y="390" fill="#64748b" font-size="12">Showing 1–20 of 127</text>
  <rect x="800" y="376" width="60" height="22" rx="6" fill="#334155"/>
  <text x="830" y="391" text-anchor="middle" fill="#f8fafc" font-size="12">Next →</text>
</svg>

---

### Budget Trend Page — 6-Month Stacked Bar Chart

<!-- SVG: Budget trend — stacked bar chart July–December -->
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 420" width="960" height="420" font-family="'Segoe UI',Arial,sans-serif">
  <rect width="960" height="420" fill="#0f172a"/>
  <rect x="0" y="0" width="960" height="52" fill="#1e293b"/>
  <text x="20" y="34" fill="#f8fafc" font-size="20" font-weight="700">💰 Finance Dashboard</text>
  <text x="700" y="34" fill="#94a3b8" font-size="13">📈  Budget Trend</text>

  <!-- Sidebar slim -->
  <rect x="0" y="52" width="190" height="368" fill="#1e293b"/>
  <text x="20" y="92" fill="#94a3b8" font-size="14">📊  Overview</text>
  <text x="20" y="130" fill="#94a3b8" font-size="14">📋  Transactions</text>
  <rect x="0" y="142" width="190" height="40" fill="#334155"/>
  <rect x="0" y="142" width="4" height="40" fill="#38bdf8"/>
  <text x="20" y="168" fill="#f8fafc" font-size="14" font-weight="600">📈  Budget Trend</text>
  <text x="20" y="206" fill="#94a3b8" font-size="14">🏪  Merchants</text>

  <!-- Chart area -->
  <rect x="208" y="62" width="732" height="338" rx="10" fill="#1e293b"/>
  <text x="224" y="86" fill="#f8fafc" font-size="14" font-weight="600">Monthly Spend by Budget Bucket — Last 6 Months</text>

  <!-- Y axis labels -->
  <text x="260" y="118" fill="#64748b" font-size="11" text-anchor="end">12,000k</text>
  <text x="260" y="168" fill="#64748b" font-size="11" text-anchor="end">10,000k</text>
  <text x="260" y="218" fill="#64748b" font-size="11" text-anchor="end">8,000k</text>
  <text x="260" y="268" fill="#64748b" font-size="11" text-anchor="end">6,000k</text>
  <text x="260" y="318" fill="#64748b" font-size="11" text-anchor="end">4,000k</text>
  <text x="260" y="368" fill="#64748b" font-size="11" text-anchor="end">2,000k</text>

  <!-- Grid lines -->
  <line x1="268" y1="115" x2="920" y2="115" stroke="#1e293b" stroke-width="1" opacity="0.5"/>
  <line x1="268" y1="165" x2="920" y2="165" stroke="#334155" stroke-width="1"/>
  <line x1="268" y1="215" x2="920" y2="215" stroke="#334155" stroke-width="1"/>
  <line x1="268" y1="265" x2="920" y2="265" stroke="#334155" stroke-width="1"/>
  <line x1="268" y1="315" x2="920" y2="315" stroke="#334155" stroke-width="1"/>
  <line x1="268" y1="365" x2="920" y2="365" stroke="#334155" stroke-width="1"/>
  <line x1="268" y1="380" x2="920" y2="380" stroke="#475569" stroke-width="1"/>

  <!-- Bar group width=80, gap=24, start x=290 -->
  <!-- Scale: 12000k = 250px height, so 1k = 0.0208px; bottom y=380 -->
  <!-- Jul: Needs 3200k=66px, Wants 2100k=44px, Savings 800k=17px  total=6100k=127px -->
  <rect x="290" y="314" width="80" height="66" fill="#4ade80" rx="2"/>
  <rect x="290" y="270" width="80" height="44" fill="#38bdf8" rx="2"/>
  <rect x="290" y="253" width="80" height="17" fill="#f87171" rx="2"/>
  <text x="330" y="395" text-anchor="middle" fill="#94a3b8" font-size="12">Jul</text>

  <!-- Aug: Needs 3800k=79px, Wants 2500k=52px, Savings 900k=19px total=7200k -->
  <rect x="394" y="301" width="80" height="79" fill="#4ade80" rx="2"/>
  <rect x="394" y="249" width="80" height="52" fill="#38bdf8" rx="2"/>
  <rect x="394" y="230" width="80" height="19" fill="#f87171" rx="2"/>
  <text x="434" y="395" text-anchor="middle" fill="#94a3b8" font-size="12">Aug</text>

  <!-- Sep: Needs 4100k=85px, Wants 2800k=58px, Savings 950k=20px total=7850k -->
  <rect x="498" y="295" width="80" height="85" fill="#4ade80" rx="2"/>
  <rect x="498" y="237" width="80" height="58" fill="#38bdf8" rx="2"/>
  <rect x="498" y="217" width="80" height="20" fill="#f87171" rx="2"/>
  <text x="538" y="395" text-anchor="middle" fill="#94a3b8" font-size="12">Sep</text>

  <!-- Oct: Needs 4400k=92px, Wants 2900k=60px, Savings 1000k=21px total=8300k -->
  <rect x="602" y="288" width="80" height="92" fill="#4ade80" rx="2"/>
  <rect x="602" y="228" width="80" height="60" fill="#38bdf8" rx="2"/>
  <rect x="602" y="207" width="80" height="21" fill="#f87171" rx="2"/>
  <text x="642" y="395" text-anchor="middle" fill="#94a3b8" font-size="12">Oct</text>

  <!-- Nov: Needs 4300k=90px, Wants 3100k=65px, Savings 1100k=23px total=8500k -->
  <rect x="706" y="290" width="80" height="90" fill="#4ade80" rx="2"/>
  <rect x="706" y="225" width="80" height="65" fill="#38bdf8" rx="2"/>
  <rect x="706" y="202" width="80" height="23" fill="#f87171" rx="2"/>
  <text x="746" y="395" text-anchor="middle" fill="#94a3b8" font-size="12">Nov</text>

  <!-- Dec: Needs 4380k=91px, Wants 2608k=54px, Savings 1432k=30px total=8420k -->
  <rect x="810" y="289" width="80" height="91" fill="#4ade80" rx="2"/>
  <rect x="810" y="235" width="80" height="54" fill="#38bdf8" rx="2"/>
  <rect x="810" y="205" width="80" height="30" fill="#f87171" rx="2"/>
  <text x="850" y="395" text-anchor="middle" fill="#f8fafc" font-size="12" font-weight="600">Dec ◀</text>

  <!-- Legend -->
  <rect x="600" y="96" width="12" height="12" rx="3" fill="#4ade80"/>
  <text x="618" y="107" fill="#94a3b8" font-size="12">Needs (50% target)</text>
  <rect x="730" y="96" width="12" height="12" rx="3" fill="#38bdf8"/>
  <text x="748" y="107" fill="#94a3b8" font-size="12">Wants (30%)</text>
  <rect x="840" y="96" width="12" height="12" rx="3" fill="#f87171"/>
  <text x="858" y="107" fill="#94a3b8" font-size="12">Savings (20%)</text>
</svg>

### Merchants Page — Top Spenders Leaderboard

<!-- SVG: Merchants page — top 8 merchants by spend, bucket color-coded -->
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 420" width="960" height="420" font-family="'Segoe UI',Arial,sans-serif">
  <rect width="960" height="420" fill="#0f172a"/>
  <rect x="0" y="0" width="960" height="52" fill="#1e293b"/>
  <text x="20" y="34" fill="#f8fafc" font-size="20" font-weight="700">💰 Finance Dashboard</text>
  <text x="700" y="34" fill="#94a3b8" font-size="13">🏪  Merchants</text>

  <!-- Sidebar slim -->
  <rect x="0" y="52" width="190" height="368" fill="#1e293b"/>
  <text x="20" y="92" fill="#94a3b8" font-size="14">📊  Overview</text>
  <text x="20" y="130" fill="#94a3b8" font-size="14">📋  Transactions</text>
  <text x="20" y="168" fill="#94a3b8" font-size="14">📈  Budget Trend</text>
  <rect x="0" y="180" width="190" height="40" fill="#334155"/>
  <rect x="0" y="180" width="4" height="40" fill="#38bdf8"/>
  <text x="20" y="206" fill="#f8fafc" font-size="14" font-weight="600">🏪  Merchants</text>

  <!-- Main card -->
  <rect x="208" y="62" width="732" height="338" rx="10" fill="#1e293b"/>
  <text x="224" y="86" fill="#f8fafc" font-size="14" font-weight="600">Top Merchants by Total Spend — December 2026</text>
  <text x="800" y="86" fill="#94a3b8" font-size="12" text-anchor="end">All banks  ▾</text>

  <!-- Column headers -->
  <rect x="208" y="96" width="732" height="22" fill="#0f172a"/>
  <text x="224" y="111" fill="#64748b" font-size="11">#</text>
  <text x="258" y="111" fill="#64748b" font-size="11">MERCHANT</text>
  <text x="560" y="111" fill="#64748b" font-size="11">BUCKET</text>
  <text x="668" y="111" fill="#64748b" font-size="11">TRANSACTIONS</text>
  <text x="800" y="111" fill="#64748b" font-size="11" text-anchor="end">TOTAL (VND)</text>
  <text x="920" y="111" fill="#64748b" font-size="11" text-anchor="end">BAR</text>

  <!-- Row data: 8 merchants -->
  <!-- Max spend = 2,572,000 → bar width max = 180px -->

  <!-- 1 Tai-Po 2,572,000 Wants -->
  <rect x="208" y="118" width="732" height="32" fill="#1e293b"/>
  <text x="224" y="139" fill="#94a3b8" font-size="13">1</text>
  <text x="258" y="139" fill="#f8fafc" font-size="13">Tai-Po</text>
  <rect x="558" y="126" width="52" height="18" rx="9" fill="#1e3a5f"/>
  <text x="584" y="139" text-anchor="middle" fill="#38bdf8" font-size="11">Wants</text>
  <text x="668" y="139" fill="#f8fafc" font-size="13">14</text>
  <text x="800" y="139" fill="#f8fafc" font-size="13" text-anchor="end">2,572,000</text>
  <rect x="818" y="128" width="180" height="12" rx="4" fill="#38bdf8" opacity="0.85"/>

  <!-- 2 Phe La Goldview 1,218,000 Needs -->
  <rect x="208" y="150" width="732" height="32" fill="#162032"/>
  <text x="224" y="171" fill="#94a3b8" font-size="13">2</text>
  <text x="258" y="171" fill="#f8fafc" font-size="13">Phe La Goldview</text>
  <rect x="558" y="158" width="58" height="18" rx="9" fill="#14532d"/>
  <text x="587" y="171" text-anchor="middle" fill="#4ade80" font-size="11">Needs</text>
  <text x="668" y="171" fill="#f8fafc" font-size="13">22</text>
  <text x="800" y="171" fill="#f8fafc" font-size="13" text-anchor="end">1,218,000</text>
  <rect x="818" y="160" width="85" height="12" rx="4" fill="#4ade80" opacity="0.85"/>

  <!-- 3 Grab 965,000 Needs -->
  <rect x="208" y="182" width="732" height="32" fill="#1e293b"/>
  <text x="224" y="203" fill="#94a3b8" font-size="13">3</text>
  <text x="258" y="203" fill="#f8fafc" font-size="13">Grab</text>
  <rect x="558" y="190" width="58" height="18" rx="9" fill="#14532d"/>
  <text x="587" y="203" text-anchor="middle" fill="#4ade80" font-size="11">Needs</text>
  <text x="668" y="203" fill="#f8fafc" font-size="13">18</text>
  <text x="800" y="203" fill="#f8fafc" font-size="13" text-anchor="end">965,000</text>
  <rect x="818" y="192" width="67" height="12" rx="4" fill="#4ade80" opacity="0.85"/>

  <!-- 4 Shopee 820,000 Wants -->
  <rect x="208" y="214" width="732" height="32" fill="#162032"/>
  <text x="224" y="235" fill="#94a3b8" font-size="13">4</text>
  <text x="258" y="235" fill="#f8fafc" font-size="13">Shopee</text>
  <rect x="558" y="222" width="52" height="18" rx="9" fill="#1e3a5f"/>
  <text x="584" y="235" text-anchor="middle" fill="#38bdf8" font-size="11">Wants</text>
  <text x="668" y="235" fill="#f8fafc" font-size="13">9</text>
  <text x="800" y="235" fill="#f8fafc" font-size="13" text-anchor="end">820,000</text>
  <rect x="818" y="224" width="57" height="12" rx="4" fill="#38bdf8" opacity="0.85"/>

  <!-- 5 VCB Remit (transfer) 500,000 Savings -->
  <rect x="208" y="246" width="732" height="32" fill="#1e293b"/>
  <text x="224" y="267" fill="#94a3b8" font-size="13">5</text>
  <text x="258" y="267" fill="#f8fafc" font-size="13">VCB Remit Transfer</text>
  <rect x="558" y="254" width="82" height="18" rx="9" fill="#3b1f1f"/>
  <text x="599" y="267" text-anchor="middle" fill="#f87171" font-size="11">Savings/Debt</text>
  <text x="668" y="267" fill="#f8fafc" font-size="13">2</text>
  <text x="800" y="267" fill="#f8fafc" font-size="13" text-anchor="end">500,000</text>
  <rect x="818" y="256" width="35" height="12" rx="4" fill="#f87171" opacity="0.85"/>

  <!-- 6 Lotteria 450,000 Wants -->
  <rect x="208" y="278" width="732" height="32" fill="#162032"/>
  <text x="224" y="299" fill="#94a3b8" font-size="13">6</text>
  <text x="258" y="299" fill="#f8fafc" font-size="13">Lotteria</text>
  <rect x="558" y="286" width="52" height="18" rx="9" fill="#1e3a5f"/>
  <text x="584" y="299" text-anchor="middle" fill="#38bdf8" font-size="11">Wants</text>
  <text x="668" y="299" fill="#f8fafc" font-size="13">6</text>
  <text x="800" y="299" fill="#f8fafc" font-size="13" text-anchor="end">450,000</text>
  <rect x="818" y="288" width="31" height="12" rx="4" fill="#38bdf8" opacity="0.85"/>

  <!-- 7 Circle K 385,000 Needs -->
  <rect x="208" y="310" width="732" height="32" fill="#1e293b"/>
  <text x="224" y="331" fill="#94a3b8" font-size="13">7</text>
  <text x="258" y="331" fill="#f8fafc" font-size="13">Circle K</text>
  <rect x="558" y="318" width="58" height="18" rx="9" fill="#14532d"/>
  <text x="587" y="331" text-anchor="middle" fill="#4ade80" font-size="11">Needs</text>
  <text x="668" y="331" fill="#f8fafc" font-size="13">11</text>
  <text x="800" y="331" fill="#f8fafc" font-size="13" text-anchor="end">385,000</text>
  <rect x="818" y="320" width="27" height="12" rx="4" fill="#4ade80" opacity="0.85"/>

  <!-- 8 Unknown Merchant 450,000 pending -->
  <rect x="208" y="342" width="732" height="32" fill="#162032"/>
  <text x="224" y="363" fill="#94a3b8" font-size="13">8</text>
  <text x="258" y="363" fill="#f59e0b" font-size="13">Unknown Merchant ⚠</text>
  <rect x="558" y="350" width="68" height="18" rx="9" fill="#451a03"/>
  <text x="592" y="363" text-anchor="middle" fill="#f59e0b" font-size="11">⏳ Pending</text>
  <text x="668" y="363" fill="#f8fafc" font-size="13">1</text>
  <text x="800" y="363" fill="#f8fafc" font-size="13" text-anchor="end">450,000</text>
  <rect x="818" y="352" width="21" height="12" rx="4" fill="#f59e0b" opacity="0.85"/>

  <!-- Footer hint -->
  <text x="224" y="395" fill="#64748b" font-size="11">💡 Click any merchant to reclassify its budget bucket. Reclassification updates all historical transactions for that merchant.</text>
</svg>

> **Pending Review Banner** — when `pending_categorizations` rows exist, a yellow banner appears at the top of the Transactions page with inline bucket buttons (`Needs` / `Wants` / `Savings/Debt`). Telegram is the primary review channel; inline Streamlit buttons are a convenience fallback that write directly to SQLite.

---

## Implementation Plan

### Phase 1: DB Schema Migration (no code changes, run once)

| # | Task | File | Type |
|---|------|------|------|
| 1 | Add `budget_bucket` column to `transactions` (idempotent try/except) | `db.py` | MODIFY |
| 2 | Add `budget_bucket_map` table | `db.py` | MODIFY |
| 3 | Add `monthly_summary` table (with `currency` column) | `db.py` | MODIFY |
| 4 | Add `telegram_sent` table (using `pending_id` surrogate key) | `db.py` | MODIFY |
| 5 | Enable WAL mode + busy_timeout in `get_conn()`: `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;` | `db.py` | MODIFY |

### Phase 2: Budget Engine

| # | Task | File | Type | Depends On |
|---|------|------|------|------------|
| 5a | Create `budget.py` with BUCKET_MAP + aggregation functions | `budget.py` | CREATE | Phase 1 |
| 5b | Seed `budget_bucket_map` on `get_conn()` | `db.py` | MODIFY | Task 5a |

### Phase 3: Pipeline Enhancements

| # | Task | File | Type | Depends On |
|---|------|------|------|------------|
| 6 | Add `Savings` and `Debt Payment` to `CATEGORIES` list | `pipeline.py` | MODIFY | — |
| 7 | Add `node_classify_transactional` LangGraph node | `pipeline.py` | MODIFY | — |
| 8 | Extend `node_categorize_and_store` to write `budget_bucket` | `pipeline.py` | MODIFY | Task 5 (budget.py) |
| 9 | Add `node_notify_telegram` node — imports only `notify_pending()` from `telegram_bot.py` (no Application/event loop) | `pipeline.py` | MODIFY | Task 13 |
| 10 | Update `PipelineState` TypedDict: add `transactional_emails: list[dict]`, `notified_count: int` | `pipeline.py` | MODIFY | — |

### Phase 4: Telegram Bot

| # | Task | File | Type | Depends On |
|---|------|------|------|------------|
| 11 | Create `telegram_bot.py`: `notify_pending()`, `handle_callback()`, `poll_pending()`, `cmd_status()`, `cmd_skip()`, `main()` | `telegram_bot.py` | CREATE | Phase 1 |
| 12 | Register `/status` and `/skip` commands with `@BotFather` via `/setcommands` | (manual step) | MANUAL | Task 11 |
| 13 | Add `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID` to `.env.example` | `.env.example` | MODIFY | — |
| 14 | Add `python-telegram-bot[job-queue]` and `plotly` to `requirements.txt` | `requirements.txt` | MODIFY | — |

### Phase 5: Dashboard Upgrade

| # | Task | File | Type | Depends On |
|---|------|------|------|------------|
| 15 | Add sidebar navigation (Overview / Transactions / Trend / Merchants) | `app.py` | MODIFY | Phase 2 |
| 16 | Implement 50/30/20 ring chart using Plotly (or matplotlib pie) | `app.py` | MODIFY | Task 5 |
| 17 | Implement compliance meter (horizontal bars) | `app.py` | MODIFY | Task 5 |
| 18 | Implement monthly trend stacked bar chart | `app.py` | MODIFY | Task 5 |
| 19 | Implement pending review banner with inline Streamlit form | `app.py` | MODIFY | Phase 1 |
| 20 | Add merchant leaderboard table | `app.py` | MODIFY | Task 5 |

### Phase 6: systemctl Services

| # | Task | File | Type | Depends On |
|---|------|------|------|------------|
| 21 | Create `finance-telegram-bot.service` systemctl unit | `finance-telegram-bot.service` | CREATE | Phase 4 |
| 22 | Add `Restart=on-failure` and `RestartSec=300` to pipeline service unit | existing `.service` file | MODIFY | — |
| 23 | Harden `.env` permissions on server: `chmod 600 .env` (one-time setup note in README) | (server setup) | MANUAL | — |
| 24 | Configure systemd journal size limit: add `SystemMaxUse=200M` to `/etc/systemd/journald.conf` | (server setup) | MANUAL | — |

---

## Home Server Deployment Guide

This section walks through every step needed to get the finance-agent running on your home Linux server (accessed via Tailscale). Follow the sections in order.

---

### Step 0 — Prerequisites

You need:
- Python 3.11+ installed (`python3 --version`)
- Ollama running with the Qwen model pulled (`ollama list` should show `qwen2.5:7b-instruct`)
- Git (to clone / pull the repo)
- A Telegram account on your phone
- Your Gmail account with IMAP enabled and an App Password created

---

### Step 1 — Clone or pull the repo on the server

```bash
# If first time
git clone <your-repo-url> ~/finance-agent
cd ~/finance-agent

# If already cloned, pull latest
cd ~/finance-agent
git pull origin main
```

---

### Step 2 — Create the Python virtual environment

```bash
cd ~/finance-agent
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

Verify the key packages installed:

```bash
python3 -c "import telegram; import plotly; import langgraph; print('✅ all deps ok')"
```

---

### Step 3 — Create your Telegram bot with BotFather

1. Open Telegram on your phone.
2. Search for **@BotFather** and start a chat.
3. Send `/newbot` and follow the prompts:
   - **Name:** `Finance Agent` (display name, can be anything)
   - **Username:** `your_finance_bot` (must end in `bot`, must be unique)
4. BotFather replies with a token that looks like:
   ```
   7123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
   ```
   **Copy this token** — you will need it in Step 5.

5. Register slash commands so they autocomplete in the chat:
   - Send `/setcommands` to @BotFather
   - Choose your bot
   - Paste this block exactly:
     ```
     status - Show pending count and last pipeline run time
     skip - Skip a pending transaction by ID: /skip <id>
     ```

---

### Step 4 — Get your Telegram Chat ID

1. Search for **@userinfobot** in Telegram and send it any message.
2. It replies with your user info. Copy the **Id** field (a number like `987654321`).

> **Why this matters:** `TELEGRAM_CHAT_ID` locks the bot so it only sends messages to you. Without it, the bot has no target.

---

### Step 5 — Create the .env file

```bash
cd ~/finance-agent
cp .env.example .env
nano .env   # or: vim .env
```

Fill in every value:

```ini
IMAP_HOST=imap.gmail.com
IMAP_USER=your-gmail@gmail.com
IMAP_PASSWORD=xxxx xxxx xxxx xxxx   # 16-char Gmail App Password (spaces OK)
DB_PATH=/home/hermione/finance-agent/data/finance.db
OLLAMA_MODEL=qwen2.5:7b-instruct
CONFIDENCE_THRESHOLD=0.75
TELEGRAM_TOKEN=7123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TELEGRAM_CHAT_ID=987654321
```

Lock the file so only your user can read it:

```bash
chmod 600 .env
```

---

### Step 6 — Get a Gmail App Password

> Skip if you already have `IMAP_PASSWORD` set.

Google requires an App Password (not your normal password) when IMAP is enabled:

1. Go to [myaccount.google.com/security](https://myaccount.google.com/security)
2. Under **How you sign in to Google**, click **2-Step Verification** (must be enabled)
3. Scroll to the bottom → **App passwords**
4. Select app: **Mail** / device: **Other** → name it `finance-agent`
5. Copy the 16-character password shown and paste it into `.env` as `IMAP_PASSWORD`

---

### Step 7 — Create the data directory and run the first pipeline

```bash
mkdir -p ~/finance-agent/data

# Activate venv if not already active
source ~/finance-agent/.venv/bin/activate

# Dry-run with built-in sample emails (no IMAP needed, verifies DB migration)
python3 pipeline.py --dry-run-samples
```

Expected output:
```
Done. fetched=2 transactional=2 inserted=2 skipped_dupes=0 queued_reviews=1 notified=1
```

If `notified=0`, check that `TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID` are set in `.env` and that the bot can reach Telegram servers (`curl -s https://api.telegram.org`).

---

### Step 8 — Test the Telegram bot interactively

```bash
cd ~/finance-agent
source .venv/bin/activate
python3 telegram_bot.py
```

You should see:
```
INFO  Starting Telegram bot (long-polling)…
```

Open Telegram, find your bot, and send it `/status`. It should reply with:
```
📊 Finance Agent Status

⏳ Pending confirmations: 1
🔄 Last pipeline sync date: 21-Dec-2026
```

If the dry-run from Step 7 queued a pending row, you should also have already received a message with `[✅ Needs] [🛍 Wants] [💰 Savings/Debt]` buttons. Tap one to confirm it.

Press `Ctrl+C` to stop the interactive test when done.

---

### Step 9 — Install the Telegram bot as a systemctl service

```bash
# Copy the service unit file
sudo cp ~/finance-agent/finance-telegram-bot.service /etc/systemd/system/

# Open the file and verify the paths match your setup
sudo nano /etc/systemd/system/finance-telegram-bot.service
```

Check these two lines match your username and project path:

```ini
User=hermione                                          # ← your Linux username
WorkingDirectory=/home/hermione/finance-agent          # ← your project path
EnvironmentFile=/home/hermione/finance-agent/.env      # ← your .env path
ExecStart=/home/hermione/finance-agent/.venv/bin/python telegram_bot.py
```

Then enable and start the service:

```bash
sudo systemctl daemon-reload
sudo systemctl enable finance-telegram-bot
sudo systemctl start finance-telegram-bot

# Verify it is running
sudo systemctl status finance-telegram-bot
```

Expected status output:
```
● finance-telegram-bot.service — Finance Agent — Telegram Bot
     Loaded: loaded (/etc/systemd/system/finance-telegram-bot.service; enabled)
     Active: active (running) since ...
```

Watch the live logs:

```bash
journalctl -u finance-telegram-bot -f
```

---

### Step 10 — Verify the existing pipeline timer triggers the bot

The existing 24h cron timer (`finance-pipeline.timer`) will now automatically call `node_notify_telegram` at the end of each run, which calls `notify_pending()` from `telegram_bot.py` (fire-and-forget, no process conflict).

Check the existing timer is still active:

```bash
systemctl status finance-pipeline.timer
systemctl list-timers --all | grep finance
```

If you want to trigger a full run immediately (with real IMAP):

```bash
source ~/finance-agent/.venv/bin/activate
python3 pipeline.py
```

---

### Step 11 — Start the Streamlit dashboard (if not already running)

```bash
# If the dashboard systemctl service is already running, restart to pick up the new app.py
sudo systemctl restart finance-dashboard

# Or run manually
source ~/finance-agent/.venv/bin/activate
streamlit run app.py --server.port 8501 --server.address 0.0.0.0
```

Access the dashboard from any device on your Tailscale network:

```
http://<your-server-tailscale-hostname>.ts.net:8501
# or by Tailscale IP:
http://100.x.x.x:8501
```

---

### Step 12 — Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `TELEGRAM_TOKEN or TELEGRAM_CHAT_ID not set` | Missing `.env` values | Check `.env` with `cat .env` — confirm both keys are present |
| Bot starts but `/status` gets no reply | Wrong `TELEGRAM_CHAT_ID` | Re-check with `@userinfobot` — the id must be your personal chat, not the bot's id |
| `Telegram API network error` | Server can't reach `api.telegram.org` | `curl -s https://api.telegram.org` — if no response, check firewall/DNS |
| `notified=0` after dry-run | Token unset or network issue | See above; also run `python3 telegram_bot.py` interactively to see the error |
| Button tap does nothing | Bot service not running | `systemctl status finance-telegram-bot` — restart if stopped |
| Dashboard shows no 50/30/20 ring chart | No confirmed transactions | Confirm at least one pending row via Telegram, then refresh the dashboard |
| `sqlite3.OperationalError: database is locked` | Two processes writing at once | `PRAGMA busy_timeout=5000` is set in `get_conn()` — retries for up to 5s automatically |
| `ModuleNotFoundError` on startup | venv not active or deps not installed | `source .venv/bin/activate && pip install -r requirements.txt` |

---

### Quick Reference — Useful Commands

```bash
# Check all three services
sudo systemctl status finance-dashboard finance-telegram-bot finance-pipeline.timer

# Tail bot logs
journalctl -u finance-telegram-bot -f

# Manual pipeline run
source ~/finance-agent/.venv/bin/activate && python3 pipeline.py

# Dry-run (no IMAP)
source ~/finance-agent/.venv/bin/activate && python3 pipeline.py --dry-run-samples

# Check pending rows in DB
sqlite3 ~/finance-agent/data/finance.db \
  "SELECT id, merchant_raw, amount, status FROM pending_categorizations ORDER BY id DESC LIMIT 10;"

# Check budget_bucket values
sqlite3 ~/finance-agent/data/finance.db \
  "SELECT budget_bucket, COUNT(*), SUM(amount) FROM transactions GROUP BY budget_bucket;"

# Force restart bot after .env change
sudo systemctl restart finance-telegram-bot
```

---

## Testing Strategy

### Manual Verification (Primary — home server project)

1. **Pipeline dry-run with samples:**
   ```bash
   python pipeline.py --dry-run-samples
   # Expected: 2 transactions inserted with budget_bucket set (not 'Pending')
   ```

2. **Transactional classification:**
   - Add a non-transactional email sample to `SAMPLE_EMAILS` with a newsletter subject.
   - Expect: `is_transactional=False`, transaction skipped, 0 inserted for that email.

3. **Telegram bot smoke test:**
   ```bash
   python telegram_bot.py
   # Manually insert a pending row:
   # INSERT INTO pending_categorizations (...) VALUES (...)
   # Expected: Telegram message arrives within 5 minutes; buttons visible.
   ```

4. **Button tap → DB update:**
   - Tap `Needs` button in Telegram.
   - Verify: `SELECT budget_bucket FROM transactions WHERE dedup_key = ?` returns `'Needs'`.
   - Verify: `SELECT status FROM pending_categorizations WHERE tx_dedup_key = ?` returns `'resolved'`.

5. **Dashboard verification:**
   ```bash
   streamlit run app.py
   # Open in browser
   # Expected: Overview page shows ring chart, compliance meter, KPI tiles
   # Expected: Transactions page shows pending review banner for unresolved rows
   ```

6. **24h timer test:**
   ```bash
   systemctl start finance-pipeline.timer
   # Watch journal for successful run at next trigger:
   journalctl -u finance-pipeline.service -f
   ```

### Unit Tests (Optional — for critical functions)

| Function | Test Case |
|---|---|
| `budget.get_bucket("Food & Drink")` | Returns `"Needs"` |
| `budget.get_bucket("Shopping")` | Returns `"Wants"` |
| `budget.get_bucket("Unknown XYZ")` | Returns `"Wants"` (default) |
| `budget.compute_compliance({"Needs": 5000, "Wants": 3000, "Savings-Debt": 2000})` | Returns correct actual_pct/delta |
| `pipeline.parse_transaction_email(vib_subject, vib_body)` | Parses amount=203000, merchant="PHE LA GOLDVIEW BEN VD" |

---

## Self-Critique Results

### Model Validation
- ✅ Model-first design applied — Q1–Q5 all have deterministic queries shown above.
- Single-tenant deployment — no MTX isolation needed (home server, single user).

### Rules Compliance

| Rule | Status | Evidence |
|---|---|---|
| All requirements addressed | ✅ PASS | R1–R10 each map to a specific design decision |
| Existing parsers unchanged | ✅ PASS | VIB/MB regex parsers in `pipeline.py` not modified |
| No paid APIs | ✅ PASS | Telegram BotFather token is free; Ollama is free |
| Additive DB schema | ✅ PASS | Only ALTER TABLE + new tables; no DROP or column removal |
| Simplest solution | ✅ PASS | Extends in-place; no rewrite needed |
| Telegram preferred over Zalo/WhatsApp | ✅ PASS | Justified in platform comparison table |
| Data flow has no black boxes | ✅ PASS | Every arrow labeled in data flow diagram |

### Determinism Review

| Check | Status |
|---|---|
| Temporal correlation | ✅ — `dedup_key` (SHA-256 hash) prevents double-inserts across runs |
| Explicit relationships | ✅ — `pending_categorizations.tx_dedup_key` FK to `transactions.dedup_key` |
| Concurrent safety | ✅ — SQLite WAL mode recommended; bot and pipeline use separate connections with retry |
| Async guarantees | ✅ — Telegram callback updates are synchronous within the bot's async handler |
| Query determinism | ✅ — All aggregation queries use deterministic GROUP BY; no ROWID-dependent ordering |
| Audit trail | ✅ — `category_source` column tracks whether category came from cache/llm/user/telegram |

**Summary:** Design is deterministic — all data points have concrete sources and all queries are reproducible.

### Simplest Solution Justification

This design reuses 100% of the existing parsing/dedup/categorization logic. The only new code is:
- `budget.py` — pure functions over SQLite, ~80 lines
- `telegram_bot.py` — standard python-telegram-bot pattern, ~120 lines
- `app.py` upgrades — additional Streamlit panels, ~80 lines added

Rejected alternatives:
| Alternative | Specific Reason |
|---|---|
| Full rewrite in FastAPI | No benefit — Streamlit already serves dashboard; FastAPI adds deploy complexity with no UX gain |
| Use a task queue (Celery/Redis) | Overkill for a single-user home server; SQLite polling every 5 min is sufficient |
| Webhooks for Telegram | Requires public IP or ngrok tunnel; not suitable for NAT'd/Tailscale home server — long-polling is the correct approach |

---

## Open Questions

1. **Income tracking:** The 50/30/20 rule is ideally % of income, not % of spend. Should income be manually entered, or should the agent stay spend-relative? *(Current design is spend-relative — simplest approach. Can be added later as a manual `income` entry in a settings table.)*

2. **Qwen 2.5B transactional classification accuracy:** The `node_classify_transactional` node uses an LLM prompt. If accuracy is poor on the sample data, consider a lightweight regex allowlist (VIB/MB keywords) as a primary filter, with the LLM as a fallback for borderline cases only. This reduces LLM calls on runs with many non-transactional emails.

3. ~~**SQLite WAL mode**~~ — Resolved: moved to Phase 1 task 5. `PRAGMA journal_mode=WAL` + `PRAGMA busy_timeout=5000` added to `get_conn()`.

4. **Existing pending rows without `budget_bucket`:** After the schema migration, existing `pending_categorizations` rows predate the new `budget_bucket` column. The Telegram bot's `poll_pending` should handle rows where `transactions.budget_bucket = 'Pending'` regardless of when they were inserted.

5. **Multiple bank accounts in future:** The current VIB/MB parser is regex-based. When adding a third bank, the `parse_transaction_email` dispatcher should be extended with a new parser function following the same `Optional[dict]` return pattern.

6. **Future phase — Gmail OAuth2:** The current IMAP app-password approach is appropriate for a Tailscale-protected home server. If Google deprecates IMAP app passwords in the future, migrate to OAuth2 with the following flow:
   - Register a Google Cloud project → enable Gmail API → create OAuth2 credentials (Desktop app type)
   - Run the one-time auth flow from a device on the tailnet: `python gmail_auth.py` → opens browser → saves `token.json`
   - Replace `imaplib` calls in `pipeline.py` with `google-auth-oauthlib` + Gmail REST API (`messages.list` + `messages.get`)
   - `token.json` refresh tokens last 6 months (longer with Google Workspace); re-auth is rare
   - **No public URL needed** — the initial auth redirect goes to `localhost` and the token is stored locally
   - Track in `requirements.txt`: `google-auth-oauthlib`, `google-api-python-client`
