# AegisCRM — Scoped 3-Agent Contact-Center Operations Pipeline

[![Live Demo](https://img.shields.io/badge/Live_Console-AWS_CloudFront-3730A3?style=for-the-badge)](https://d3212ddv92kwfu.cloudfront.net/)
[![CI Release Gate](https://github.com/ritwikareddykancharla/crm-multiagent-ops/actions/workflows/ci.yml/badge.svg)](https://github.com/ritwikareddykancharla/crm-multiagent-ops/actions/workflows/ci.yml)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)](./pyproject.toml)
[![FastMCP](https://img.shields.io/badge/Tool_Isolation-FastMCP_Read%2FWrite-059669?style=flat-square)](./backend/app/mcp_tools.py)
[![PostgreSQL Idempotency](https://img.shields.io/badge/Ledger-ON_CONFLICT_DO_NOTHING-7C3AED?style=flat-square)](./sql/schema.sql)
[![AWS Bedrock](https://img.shields.io/badge/Eval-AWS_Bedrock_(Claude_Haiku_4.5)-FF9900?style=flat-square)](./benchmarks/results.json)

**Production Customer-Operations & CRM Multi-Agent Reference Architecture** — built with **3 least-privilege scoped agents (`Triage` → `Lookup` → `Resolution`)**, **validated Pydantic v2 handoffs (`TriageHandoff` → `EligibilityHandoff`)**, **programmatic `FastMCP` read/write tool isolation (`ScopedToolExecutor`)**, a **4-table PostgreSQL / SQLite relational ledger enforcing `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING`**, **Langfuse per-ticket telemetry (`session_id = ticket_id`)**, and a **40-scenario fault-injected evaluation suite** executed live on **AWS Bedrock (Claude Haiku 4.5)** under **15% post-commit response drops**.

> **Live Post-Commit Fault Sandbox & 40-Ticket Bedrock Explorer:** [https://d3212ddv92kwfu.cloudfront.net/](https://d3212ddv92kwfu.cloudfront.net/)

---

## System Architecture & Execution Sequence

### 1. System & Data-Flow Architecture

![System Architecture](./docs/architecture.svg)

> Editable Excalidraw v2 source: [`docs/architecture.excalidraw`](./docs/architecture.excalidraw) · Detailed topology & ADRs: [`ARCHITECTURE.md`](./ARCHITECTURE.md)

### 2. Scoped Handoffs, 15% Post-Commit Drop & Idempotent Retry Sequence

![Execution Sequence](./docs/sequence_diagram.svg)

> Editable Excalidraw v2 source: [`docs/sequence_diagram.excalidraw`](./docs/sequence_diagram.excalidraw)

---

## Real Enterprise Use Case & Production Failure Modes

Enterprise contact centers and marketplace support operations resolve tens of thousands of refund, billing, and warranty disputes daily across multi-tier accounts (**Standard**, **VIP**, **Enterprise**), multi-item orders, partial-refund windows (**50% / 75% / 80%**), non-returnable categories, and strict financial approval caps (`$250` Standard / `$750` VIP / `$1,500` Enterprise). Wiring a single monolithic LLM prompt directly to CRM and payment APIs creates three production failure modes that block security and finance sign-off — and every architectural boundary in AegisCRM eliminates one of them:

1. **Duplicate Refunds Under Post-Commit Network Timeouts:**  
   The hardest failure in distributed payment automation is not an HTTP 500 — it is a **post-commit response drop**: PostgreSQL commits `issue_refund`, then an upstream proxy or API gateway drops the HTTP 200 before the agent receives confirmation. Without database-enforced idempotency, the agent's retry loop executes a second financial payout for the exact same order (**2 duplicate refunds** in our live Bedrock monolithic baseline under 15% injected post-commit drops).  
   **Production Fix:** [`sql/schema.sql`](./sql/schema.sql) and [`backend/app/crm_db.py`](./backend/app/crm_db.py) enforce `UNIQUE(refunds.idempotency_key)` using deterministic keys (`f"{ticket_id}:{order_id}:refund"`) and execute `INSERT INTO refunds (...) VALUES (...) ON CONFLICT (idempotency_key) DO NOTHING`. Every retry after a post-commit drop intercepts cleanly and returns the original `refund_id` with `status: "already_processed"` (**4/4 dropped writes recovered cleanly; `0` duplicate refunds**).

2. **Context Drift Across Multi-Order, Tier-Waiver & Partial-Window Rules:**  
   Forwarding noisy multi-turn IVR/chat transcripts, multi-order histories, and dense prose return policies into a single prompt causes silent policy errors: refunding the working order instead of the defective item in a multi-order ticket, missing VIP/Enterprise final-sale waivers or 45/60/90-day windows (**25.0% VIP/Enterprise accuracy in the monolith**), or issuing 100% refunds instead of exact partial-window payouts (**0.0% partial-window accuracy — 0/6 — in the monolith**).  
   **Production Fix:** [`backend/app/agents.py`](./backend/app/agents.py) separates reasoning into three tightly scoped agents passing strict Pydantic v2 schemas:
   - **Agent 1 (`Triage`, zero tools):** Strips conversational noise into `TriageHandoff(intent, customer_id, order_id, summary)`.
   - **Agent 2 (`Lookup`, read-only `FastMCP`):** Verifies customer ownership, delivery age, tier waivers, partial-window percentages, and auto-refund caps, emitting `EligibilityHandoff(eligible, refund_cents, policy_clause, escalation_reason)`.
   - **Agent 3 (`Resolution`, write-only `FastMCP`):** Receives *only* `EligibilityHandoff` plus ticket/order IDs and executes `issue_refund` or `escalate_ticket` with automatic post-commit retry recovery.  
   Result: **100.0% task resolution accuracy (40/40 live Bedrock tickets, `+35.0 pp` over monolith)**.

3. **Privilege Escalation from Unrestricted Tool Registries:**  
   Exposing payment write tools during untrusted-input intake or read-only policy lookup violates financial least-privilege controls: a prompt injection or unverified order ID can trigger irreversible payouts before ownership and approval caps are validated.  
   **Production Fix:** [`backend/app/mcp_tools.py`](./backend/app/mcp_tools.py) registers 3 read tools (`get_customer`, `get_order`, `get_return_policy`) and 2 write tools (`issue_refund`, `escalate_ticket`) on `CRMFastMCPServer` (agents never generate raw SQL) and wraps execution in `ScopedToolExecutor`, which enforces role allowlists programmatically and raises `ToolScopeViolationError` on any out-of-scope call.

---

## Production Capabilities Matrix

| Enterprise Customer-Ops AI Requirement | Concrete Implementation | Exact File & Symbol | Verified Evidence |
| --- | --- | --- | --- |
| **Scoped Multi-Agent Orchestration** | 3-stage pipeline (`Triage` → `Lookup` → `Resolution`) isolating noisy intake, policy verification & payment execution | [`backend/app/agents.py`](./backend/app/agents.py) (`ThreeAgentScopedPipeline`) | **100.0%** live Bedrock accuracy (`40/40` vs. `65.0%` monolith) |
| **Typed Inter-Agent Contracts** | Strict Pydantic v2 handoffs (`TriageHandoff`, `EligibilityHandoff`, `ResolutionResult`) preventing transcript leakage | [`backend/app/agents.py`](./backend/app/agents.py) (`TriageHandoff`, `EligibilityHandoff`) | Zero context-drift errors across VIP, multi-order & partial windows |
| **Least-Privilege `FastMCP` Tool Isolation** | 3 read tools + 2 write tools registered on `FastMCP`; `ScopedToolExecutor` enforces per-role allowlists | [`backend/app/mcp_tools.py`](./backend/app/mcp_tools.py) (`CRMFastMCPServer`, `ScopedToolExecutor`, `ToolScopeViolationError`) | Programmatic denial of any cross-role tool invocation (pytest verified) |
| **Database-Enforced Exactly-Once Writes** | 4-table PostgreSQL/SQLite ledger (`customers`, `orders`, `tickets`, `refunds`) with `UNIQUE(idempotency_key)` & `ON CONFLICT DO NOTHING` | [`sql/schema.sql`](./sql/schema.sql), [`backend/app/crm_db.py`](./backend/app/crm_db.py) (`build_refund_idempotency_key`, `CRMDatabase`) | **0 duplicate refunds** across 15% post-commit drops (**4/4** recovered as `already_processed`) |
| **Fault-Injection Resilience Testing** | Deterministic post-commit drop injector (`PostCommitTimeoutError`) + retry recovery harness | [`backend/app/mcp_tools.py`](./backend/app/mcp_tools.py) (`deterministic_post_commit_drop`), [`backend/app/agents.py`](./backend/app/agents.py) (`_execute_write_tool_with_retry`) | Verified live at 15% drop rate & in CI chaos tests |
| **Per-Ticket Observability (`Langfuse`)** | Groups all 3 agent hops & `FastMCP` tool spans under `session_id = ticket_id` with exact USD cost, tokens, retries & latency | [`backend/app/telemetry.py`](./backend/app/telemetry.py) (`LangfuseTicketTracer`, `compute_token_cost_usd`) | Full span waterfalls exposed via `/api/tickets/resolve` & JSONL archive |
| **Cloud Packaging & Deployment** | FastAPI ASGI, `Dockerfile`, `docker-compose.yml` (FastAPI + Postgres), AWS Lambda Python 3.12 + CloudFront OAC | [`backend/app/main.py`](./backend/app/main.py), [`docker-compose.yml`](./docker-compose.yml), [`scripts/deploy_cloudfront.sh`](./scripts/deploy_cloudfront.sh) | Live deployment at `d3212ddv92kwfu.cloudfront.net` |
| **Automated CI Release Gate** | GitHub Actions running 40-scenario fault-injected gate + idempotency, FastMCP scope, Pydantic handoff & API pytest suite | [`.github/workflows/ci.yml`](./.github/workflows/ci.yml), [`tests/test_idempotency.py`](./tests/test_idempotency.py), [`tests/test_agents_ci.py`](./tests/test_agents_ci.py) | Blocks any merge with <100% accuracy or >0 duplicate refunds |

---

## Live AWS Bedrock 40-Scenario Evaluation

Executed **live against AWS Bedrock (Claude Haiku 4.5)** across all 40 contact-center tickets in [`data/tickets_40.jsonl`](./data/tickets_40.jsonl) with **15% of committed `issue_refund` responses deliberately dropped after DB commit** (`seed=2026`). Every raw per-ticket trace is archived in [`benchmarks/live_bedrock_40tickets.jsonl`](./benchmarks/live_bedrock_40tickets.jsonl) and aggregated in [`benchmarks/results.json`](./benchmarks/results.json).

### Head-to-Head Evaluation Metrics (`benchmarks/results.json`)

| Live AWS Bedrock Metric | Single Monolithic Prompt | 3-Agent Scoped + FastMCP | Measured Delta |
| --- | ---: | ---: | --- |
| **Task Resolution Accuracy (40 Live Tickets)** | 65.0% (`26 / 40`) | **100.0% (`40 / 40`)** | **+35.0 pp** |
| **Duplicate Refunds (15% Post-Commit Drops)** | **2** duplicate refunds | **0** duplicate refunds | **−100% (Eliminated)** |
| **Post-Commit Drops Recovered (`already_processed`)** | `0` (`2` retries caused duplicates) | **4** drops recovered cleanly | **4/4 idempotent replays intercepted** |
| **Total Tokens / Avg Tokens per Ticket** | 88,995 (`2,224.9` avg) | **181,118 (`4,527.9` avg)** | 3 scoped hops vs. 1 monolith |
| **Avg Cost / Ticket (USD)** | `$0.002876` | **`$0.006219`** | Total 40-ticket spend: `$0.24875` vs. `$0.115027` |
| **Avg Cost / Resolved Ticket (USD)** | `$0.004424` | **`$0.006219`** | `+$0.001795` for `+35.0 pp` accuracy & `0` double-payouts |
| **p50 / p95 Resolution Latency (Live Bedrock)** | `1,807.18 ms` / `2,921.31 ms` | **`5,265.56 ms` / `6,322.63 ms`** | 3 sequential scoped hops (`5,279.55 ms` avg) |
| **Total Tool Calls & Observed Error Rate** | `127` calls (`1.57%`) | **`155` calls (`2.58%`)** | Includes all 4 injected post-commit drops |

### Breakdown by Scenario Category (Live Claude Haiku 4.5)

| Scenario Category | Tickets | Monolith Accuracy | 3-Agent Scoped Accuracy | Monolith Duplicates | 3-Agent Duplicates |
| --- | ---: | ---: | ---: | ---: | ---: |
| VIP & Enterprise Tier Exceptions | 8 | 25.0% (`2 / 8`) | **100.0% (`8 / 8`)** | 0 | **0** |
| Multi-Order Disputes | 8 | 75.0% (`6 / 8`) | **100.0% (`8 / 8`)** | **2** | **0** |
| Partial Refund Windows (50% / 75% / 80%) | 6 | 0.0% (`0 / 6`) | **100.0% (`6 / 6`)** | 0 | **0** |
| Non-Returnable Categories | 6 | 100.0% (`6 / 6`) | **100.0% (`6 / 6`)** | 0 | **0** |
| Missing / Invalid / Unowned Orders | 6 | 100.0% (`6 / 6`) | **100.0% (`6 / 6`)** | 0 | **0** |
| Out-of-Policy Escalation Disputes | 6 | 100.0% (`6 / 6`) | **100.0% (`6 / 6`)** | 0 | **0** |

> _Benchmark API Methodology Footnote: Executed live in `us-west-2` on AWS Bedrock Runtime (`bedrock_model_id=us.anthropic.claude-haiku-4-5-20251001-v1:0`), `temperature=0.0`, `seed=2026`, `max_workers=3`, `tenacity` backoff, and deterministic 15% post-commit response drops on committed `issue_refund` transactions._

---

## Key Architectural Trade-Offs (ADRs)

1. **Database-Level `UNIQUE(idempotency_key)` vs. In-Memory/Prompt Retry Tracking:** Prompt history or worker memory is lost across retries, timeouts, and serverless restarts. Pushing idempotency into PostgreSQL (`ON CONFLICT (idempotency_key) DO NOTHING`) makes duplicate payouts structurally impossible regardless of agent or network failure mode.
2. **3 Sequential Scoped Agents (`+3.4s` p95 Latency, `+$0.0018`/Resolved Ticket) vs. Single Prompt:** Adding two typed handoff hops increases p95 latency from `2.92s` to `6.32s`, which is well inside async chat/email contact-center SLAs while lifting accuracy from `65.0%` to `100.0%` and enforcing hard least-privilege separation between intake and payment execution.
3. **Typed `FastMCP` Tool Surface vs. Text-to-SQL:** Restricting agents to 5 parameterized `FastMCP` tools eliminates SQL injection, schema hallucination, and accidental cross-customer lookups.

---

## Repository Structure

```text
crm-multiagent-ops/
├── sql/
│   └── schema.sql                       # 4-table PostgreSQL/SQLite DDL with UNIQUE(refunds.idempotency_key)
├── data/
│   └── tickets_40.jsonl                 # 40 contact-center tickets across 6 compliance & dispute strata
├── backend/
│   ├── app/
│   │   ├── main.py                      # FastAPI service (/api/tickets/resolve, /api/tools, /api/ledger, /api/benchmark)
│   │   ├── agents.py                    # ThreeAgentScopedPipeline, MonolithicBaselinePipeline, Pydantic handoffs & Bedrock client
│   │   ├── mcp_tools.py                 # CRMFastMCPServer (3 read + 2 write tools), ScopedToolExecutor & 15% drop injector
│   │   ├── crm_db.py                    # PostgreSQL (psycopg) & SQLite parity store enforcing ON CONFLICT DO NOTHING
│   │   ├── telemetry.py                 # Langfuse per-ticket tracer (session_id = ticket_id) + OTel JSON spans
│   │   └── scenarios.py                 # Ticket & account seed loader
│   ├── lambda_handler.py                # AWS Lambda Python 3.12 Function URL handler
│   └── requirements.txt
├── benchmarks/
│   ├── run_benchmark.py                 # 40-scenario live Bedrock & offline CI fault-injection harness
│   ├── live_bedrock_40tickets.jsonl     # 40 raw live AWS Bedrock per-ticket traces
│   └── results.json                     # Aggregated live Bedrock evaluation metrics
├── docs/
│   ├── architecture.excalidraw          # Editable Excalidraw v2 System & Data-Flow source
│   ├── architecture.svg                 # Crisp Excalidraw-style System Architecture SVG
│   ├── sequence_diagram.excalidraw      # Editable Excalidraw v2 Fault-Recovery Sequence source
│   └── sequence_diagram.svg             # Crisp Excalidraw-style Execution Sequence SVG
├── web/
│   ├── index.html                       # Interactive Fault-Injection Sandbox, 2-tab Excalidraw viewer & eval dashboard
│   ├── architecture.svg                 # Deployed Excalidraw System Architecture SVG
│   └── sequence_diagram.svg             # Deployed Excalidraw Execution Sequence SVG
├── tests/
│   ├── test_idempotency.py              # PostgreSQL/SQLite ON CONFLICT DO NOTHING & post-commit drop tests
│   └── test_agents_ci.py                # FastMCP scope isolation, Pydantic handoffs, Langfuse & API integration tests
├── scripts/
│   └── deploy_cloudfront.sh             # Packages AWS Lambda Python 3.12 + S3 OAC + CloudFront invalidation
├── .github/workflows/ci.yml             # GitHub Actions CI: 40-scenario offline gate + pytest + frontend build
├── ARCHITECTURE.md
├── Dockerfile
├── docker-compose.yml
└── pyproject.toml
```

---

## Quick Start

### 1. Run Offline CI Release Gate & Pytest Suite

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt

# 40-scenario offline fault-injection release gate (15% post-commit drop)
python3 benchmarks/run_benchmark.py --mode deterministic --drop-rate 0.15 --no-write

# Full idempotency, FastMCP scope, Pydantic handoff & API test suite
pytest -v
```

### 2. Re-Run Live AWS Bedrock 40-Scenario Evaluation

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
