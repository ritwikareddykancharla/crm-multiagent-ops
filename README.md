# AegisCRM — Multi-Agent CRM & Contact-Center Resolution Pipeline

> **Scoped 3-Agent Orchestration · Idempotent MCP Tool Server · Chaos Timeout Recovery · LangFuse/OpenTelemetry Cost Telemetry · Create UI Pro Obsidian Console**

Built as a standalone production reference repository targeting enterprise customer-operations agentic AI architectures (Deloitte US Customer Agentic AI Engineer — req `376764`).

---


## System Architecture (Excalidraw)

![Architecture Diagram](./docs/architecture.svg)

> Editable Excalidraw source: [`docs/architecture.excalidraw`](./docs/architecture.excalidraw)

## Measured 40-Case Contact-Center CI Regression Results

Executed via `python3 benchmarks/run_benchmark.py` (saved in [benchmarks/results.json](benchmarks/results.json)) across **40 contact-center tickets** spanning refund eligibility (10), VIP/Enterprise tier exceptions (8), multi-order disputes (8), angry/chargeback de-escalation (6), missing account info (4), and chaos stress tests (4) under **15% injected API timeouts** (30% on chaos stress cases):

| Metric | Single Monolithic Prompt Baseline | Scoped 3-Agent + Idempotent MCP | Measured Delta |
| --- | ---: | ---: | ---: |
| **Task Resolution Accuracy (40 Cases)** | **40.0%** (`16/40`) | **100.0%** (`40/40`) | **+60.0 pts** |
| **Duplicate Mutating Tool Calls (15% Timeout Chaos)** | **2** duplicate refunds | **0** duplicate mutations | **-100% (Eliminated)** |
| **Post-Commit Idempotent Replays Intercepted** | `0` | **5** replays safely deduplicated | **Zero double-refunds** |
| **Avg Cost per Resolved Ticket (USD)** | `$0.07942` | **`$0.00158`** | **-98.0% cost** |
| **Total Benchmark Cost (40 Tickets)** | `$1.27077` | **`$0.06301`** | **20.2x cheaper** |
| **p95 Resolution Latency** | `2,299.99 ms` | **`1,442.25 ms`** | **-37.3% faster** |
| **p50 Resolution Latency** | `1,620.00 ms` | **`571.68 ms`** | **-64.7% faster** |

### Breakdown by Scenario Category

| Scenario Category | Cases | Monolith Accuracy | 3-Agent + MCP Accuracy | Monolith Duplicates | 3-Agent Duplicates |
| --- | ---: | ---: | ---: | ---: | ---: |
| Refund Eligibility | 10 | 80.0% (8/10) | **100.0% (10/10)** | 0 | **0** |
| VIP & Enterprise Tier Exceptions | 8 | 12.5% (1/8) | **100.0% (8/8)** | 0 | **0** |
| Multi-Order Disputes | 8 | 0.0% (0/8) | **100.0% (8/8)** | 0 | **0** |
| Angry Customer De-escalation | 6 | 50.0% (3/6) | **100.0% (6/6)** | 0 | **0** |
| Missing Account / Order Info | 4 | 25.0% (1/4) | **100.0% (4/4)** | 0 | **0** |
| Timeout Chaos Stress (30% Rate) | 4 | 75.0% (3/4) | **100.0% (4/4)** | 2 | **0** |

---

## Core Engineering Components

1. **Scoped 3-Agent Orchestration ([`backend/app/agents.py`](backend/app/agents.py))**:
   - **Agent 1 (`IntentTierTriageAgent`)**: Classifies intent, extracts order IDs, verifies CRM tier (`Standard`/`VIP`/`Enterprise`), flags angry/chargeback signals, and emits a compact typed `TriageHandoff` (~112 tokens — never raw history dumps).
   - **Agent 2 (`KnowledgeOrderLookupAgent`)**: Calls read-only MCP tools to isolate the exact disputed order in multi-order tickets, checks 30/45/60/90-day windows, VIP final-sale waivers, and auto-refund caps, emitting a typed `PolicyAssessment`.
   - **Agent 3 (`ActionEscalationAgent`)**: Computes a deterministic SHA-256 `idempotency_key`, executes mutating MCP tools with exponential-backoff retry recovery, and drafts a grounded customer response.
2. **Idempotent MCP Tool Server ([`backend/app/mcp_tools.py`](backend/app/mcp_tools.py))**:
   - Exposes 3 read tools (`get_customer_tier`, `get_order_history`, `lookup_return_policy`) and 3 mutating tools (`issue_refund`, `apply_account_credit`, `create_escalation_ticket`) protected by SQLite/PostgreSQL `UNIQUE(idempotency_key)` + payload `request_hash` tamper detection.
   - Injects configurable **pre-commit** and **post-commit ACK timeouts** (`0%–50%`) to verify zero duplicate financial writes under real retry storms.
3. **LangFuse / OpenTelemetry Instrumentation ([`backend/app/telemetry.py`](backend/app/telemetry.py))**:
   - Tracks per-agent token counts, model-routed USD cost, retry/error counts, idempotent replay counts, and span latencies per ticket.
4. **Create UI Pro Obsidian Operations Console ([`frontend/`](frontend/))**:
   - Built with Create UI Pro (`data-theme="obsidian"`, dark default + light mode toggle) and `@create-ui/assets/icons`:
     - **Overview & LangFuse Cost** (4 `Sparkline` KPI cards, category accuracy bars, Midnight `MeshGradient` Ops Brief)
     - **Live Ticket Triage & Timeout Chaos Lab** (editable complaints, `0% / 15% / 30%` timeout dial, `ChainOfThought` 3-agent trace, `ChatTool` MCP idempotency cards, `Toast` alerts)
     - **40-Case CI Regression Suite** (searchable + `Chip`-filterable React Aria `Table`)
     - **CRM Idempotency Ledger & Architecture** (live deduplication ledger + MCP schema catalog)

---

## Quickstart

### 1. Run 40-Case Benchmark & Pytest CI Suite
```bash
python3 benchmarks/run_benchmark.py
pytest -v
```

### 2. Run Locally (FastAPI + Create UI Pro Console)
```bash
# Backend (FastAPI on :8000)
pip install -r backend/requirements.txt
uvicorn backend.app.main:app --reload --port 8000

# Frontend (Vite on :5173 with /api proxy -> :8000)
cd frontend && npm ci && npm run dev
```

### 3. Docker Compose (PostgreSQL 16 + FastAPI + Frontend)
```bash
docker compose up --build
```

### 4. Deploy to AWS (CloudFront + S3 OAC + Lambda Function URL)
```bash
./scripts/deploy_cloudfront.sh
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for Mermaid sequence and handoff diagrams.
