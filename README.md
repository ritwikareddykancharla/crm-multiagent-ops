# AegisCRM — Scoped 3-Agent Contact-Center Operations Pipeline

> **Scoped 3-Agent Orchestration · FastMCP Read/Write Isolation · PostgreSQL `ON CONFLICT (idempotency_key) DO NOTHING` · Pydantic v2 Handoffs · Langfuse Per-Ticket Telemetry**

Production reference architecture engineered for enterprise customer-operations AI teams (Deloitte US Customer Agentic AI Engineer — req `376764`). Eliminates duplicate refunds under post-commit network timeouts, enforces least-privilege tool isolation across agent roles, and gates prompt/tool releases against a 40-scenario fault-injected benchmark executed live on AWS Bedrock (**Claude Haiku 4.5**).

**Live Console:** [https://d3212ddv92kwfu.cloudfront.net/](https://d3212ddv92kwfu.cloudfront.net/)

---

## System Architecture

![Architecture Diagram](./docs/architecture.svg)

> Editable Excalidraw source: [`docs/architecture.excalidraw`](./docs/architecture.excalidraw) · Detailed topology & sequence diagrams: [`ARCHITECTURE.md`](./ARCHITECTURE.md)

---

## Why Enterprise Contact-Center AI Breaks (and How AegisCRM Fixes It)

1. **Duplicate Refunds on Post-Commit Timeout Retries:** When a CRM database commits `issue_refund` and an upstream API gateway drops the HTTP 200 response before it reaches the agent, a retry without database-level idempotency executes a second payout. AegisCRM enforces a `UNIQUE` constraint on `refunds.idempotency_key` (`{ticket_id}:{order_id}:refund`) and executes `INSERT INTO refunds (...) VALUES (...) ON CONFLICT (idempotency_key) DO NOTHING`, returning the original `refund_id` with `status: "already_processed"` on every retry.
2. **Context Drift Across Multi-Order & Partial-Window Rules:** Forwarding raw IVR/chat transcripts and prose policy handbooks into a single prompt causes silent compliance errors on VIP/Enterprise waivers, multi-order disputes, and partial refund windows (50% / 75% / 80%). AegisCRM separates reasoning across three scoped agents passing validated Pydantic v2 handoffs (`TriageHandoff` -> `EligibilityHandoff` -> Resolution).
3. **Privilege Escalation from Unrestricted Tool Registries:** Exposing payment write tools during untrusted intake or read-only lookup turns violates least-privilege financial controls. `ScopedToolExecutor` enforces per-role allowlists programmatically (`Triage`: zero tools; `Lookup`: read-only `FastMCP` tools; `Resolution`: write-only `FastMCP` tools), raising `ToolScopeViolationError` on any out-of-scope invocation.

---

## Measured Live AWS Bedrock 40-Scenario Evaluation

Executed live against **Claude Haiku 4.5** on AWS Bedrock across all 40 contact-center tickets in [`data/tickets_40.jsonl`](./data/tickets_40.jsonl) with **15% of committed `issue_refund` responses deliberately dropped after DB commit**. Full raw per-ticket traces are archived in [`benchmarks/live_bedrock_40tickets.jsonl`](./benchmarks/live_bedrock_40tickets.jsonl) and aggregated in [`benchmarks/results.json`](./benchmarks/results.json).

| Metric | Single Monolithic Prompt | 3-Agent Scoped + FastMCP | Measured Delta |
| --- | ---: | ---: | ---: |
| **Task Resolution Accuracy (40 Live Tickets)** | **65.0%** (`26/40`) | **100.0%** (`40/40`) | **+35.0 pts** |
| **Duplicate Refunds (15% Post-Commit Drops)** | **2** duplicate refunds | **0** duplicate refunds | **-100% (Eliminated)** |
| **Post-Commit Drops Recovered (`already_processed`)** | `0` | **4** drops recovered cleanly | **Zero double-payouts** |
| **Avg Cost / Resolved Ticket (USD)** | `$0.00442` | **`$0.00622`** | `+$0.00180` for +35 pts accuracy |
| **Total 40-Ticket Bedrock Spend (USD)** | `$0.1150` | **`$0.2488`** | 181,118 total tokens |
| **p50 Resolution Latency** | `1,807 ms` | **`5,266 ms`** | 3 sequential scoped hops |
| **p95 Resolution Latency** | `2,921 ms` | **`6,323 ms`** | Measured Bedrock + FastMCP spans |

### Breakdown by Scenario Category (Live Claude Haiku 4.5)

| Scenario Category | Tickets | Monolith Accuracy | 3-Agent Scoped Accuracy | Monolith Duplicates | 3-Agent Duplicates |
| --- | ---: | ---: | ---: | ---: | ---: |
| VIP & Enterprise Tier Exceptions | 8 | 25.0% (`2/8`) | **100.0% (`8/8`)** | 0 | **0** |
| Multi-Order Disputes | 8 | 75.0% (`6/8`) | **100.0% (`8/8`)** | **2** | **0** |
| Partial Refund Windows (50% / 75% / 80%) | 6 | 0.0% (`0/6`) | **100.0% (`6/6`)** | 0 | **0** |
| Non-Returnable Categories | 6 | 100.0% (`6/6`) | **100.0% (`6/6`)** | 0 | **0** |
| Missing / Invalid / Unowned Orders | 6 | 100.0% (`6/6`) | **100.0% (`6/6`)** | 0 | **0** |
| Out-of-Policy Escalation Disputes | 6 | 100.0% (`6/6`) | **100.0% (`6/6`)** | 0 | **0** |

> *Evaluation methodology footnote: AWS Bedrock Runtime (`us-west-2`, `modelId=us.anthropic.claude-haiku-4-5-20251001-v1:0`), `temperature=0.0`, `seed=2026`, `max_workers=3` with `tenacity` backoff and deterministic 15% post-commit response drop on committed `issue_refund` transactions.*

---

## Core Engineering Components

1. **4-Table Relational Store ([`sql/schema.sql`](./sql/schema.sql), [`backend/app/crm_db.py`](./backend/app/crm_db.py))**:
   - Clean PostgreSQL DDL (`customers`, `orders`, `tickets`, `refunds`) with `UNIQUE(refunds.idempotency_key)`.
   - Uses `psycopg` when `DATABASE_URL` starts with `postgres` and SQLite locally, in GitHub Actions CI, and on AWS Lambda with identical `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING` semantics.
2. **Idempotent `FastMCP` Tool Layer ([`backend/app/mcp_tools.py`](./backend/app/mcp_tools.py))**:
   - Registers 3 read tools (`get_customer`, `get_order`, `get_return_policy`) and 2 write tools (`issue_refund`, `escalate_ticket`) on a `FastMCP` server. Agents never generate raw SQL.
   - `ScopedToolExecutor` programmatically isolates tool scopes per role (`triage`, `lookup`, `resolution`) and raises `ToolScopeViolationError` on unauthorized calls.
3. **3 Scoped Agents with Pydantic v2 Handoffs ([`backend/app/agents.py`](./backend/app/agents.py))**:
   - **Triage Agent** (zero tools) -> `TriageHandoff(intent, customer_id, order_id, summary)`
   - **Lookup Agent** (read-only `FastMCP`) -> `EligibilityHandoff(eligible, refund_cents, policy_clause, escalation_reason)`
   - **Resolution Agent** (write-only `FastMCP`, receives only `EligibilityHandoff` + ticket/order IDs) -> `issue_refund` or `escalate_ticket` with safe retry recovery on post-commit drops.
4. **Langfuse Per-Ticket Telemetry ([`backend/app/telemetry.py`](./backend/app/telemetry.py))**:
   - Instruments every agent hop and `FastMCP` tool call under `session_id = ticket_id` (`langfuse.Langfuse` SDK when credentials are set + structured OpenTelemetry JSON spans), reporting exact USD cost, input/output tokens, tool-error rate, retries, and p95 latency.

---

## Quickstart

### 1. Run Offline CI Release Gate & Pytest Suite
```bash
uv pip install -r backend/requirements.txt
python3 benchmarks/run_benchmark.py --mode deterministic --drop-rate 0.15 --no-write
pytest -v
```

### 2. Run Live AWS Bedrock 40-Scenario Evaluation
```bash
eval "$(aws configure export-credentials --profile portfolio --format env)"
export AWS_REGION=us-west-2
python3 benchmarks/run_benchmark.py --mode bedrock --max-workers 3 --drop-rate 0.15
```

### 3. Run Locally (FastAPI + PostgreSQL via Docker Compose)
```bash
docker compose up --build
```

### 4. Deploy to AWS (CloudFront + S3 OAC + Lambda Python 3.12)
```bash
./scripts/deploy_cloudfront.sh
```
