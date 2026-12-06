# Architecture — Multi-Agent Contact-Center Resolution Pipeline

## 1. System Topology (Scoped 3-Agent + FastMCP + PostgreSQL/SQLite + Langfuse)

Monolithic customer-support agents fail in enterprise contact centers along three predictable fault lines: **duplicate financial mutations** on post-commit timeout retries, **privilege escalation** when triage and lookup steps hold write tools, and **context drift** from forwarding raw multi-turn chat transcripts across reasoning steps.

**AegisCRM (`crm-multiagent-ops`)** separates ticket resolution into three strictly scoped agents communicating exclusively through validated **Pydantic v2** handoff contracts over a **FastMCP** tool server backed by a 4-table relational ledger (`customers`, `orders`, `tickets`, `refunds`) with database-level `UNIQUE(refunds.idempotency_key)` enforcement.

```mermaid
flowchart LR
    User["Contact-Center Ticket (Chat / Email / Portal / Phone)"] --> API["FastAPI / AWS Lambda API (/api/resolve)"]
    API --> A1["1. Triage Agent (No CRM Tools)"]
    A1 -- "Pydantic TriageHandoff" --> A2["2. Lookup Agent (Read-Only FastMCP)"]
    A2 -- "get_customer / get_order / get_return_policy" --> MCP["FastMCP Tool Server (ScopedToolExecutor)"]
    A2 -- "Pydantic EligibilityHandoff" --> A3["3. Resolution Agent (Write-Only FastMCP)"]
    A3 -- "issue_refund / escalate_ticket" --> MCP
    MCP -- "INSERT ... ON CONFLICT (idempotency_key) DO NOTHING" --> DB["PostgreSQL (psycopg) / SQLite 4-Table Ledger"]
    A1 -. "session_id = ticket_id" .-> LF["Langfuse / OpenTelemetry Telemetry"]
    A2 -. "session_id = ticket_id" .-> LF
    A3 -. "session_id = ticket_id" .-> LF
    MCP -. "Retry & Replay Spans" .-> LF
    A3 --> Out["Grounded Customer Confirmation + Audit Trail"]
```

## 2. Database-Level Idempotency Under Post-Commit Response Drops

The most dangerous distributed failure mode in automated refund pipelines is the **post-commit response drop**: PostgreSQL commits the refund transaction, then an upstream gateway timeout drops the HTTP 200 response before it reaches the Resolution Agent.

- **Unprotected Baseline (`single_monolithic_prompt`):** Retrying `issue_refund` executes a second `INSERT`, creating a real **duplicate refund**.
- **Idempotent FastMCP Layer (`three_agent_scoped_fastmcp`):** `issue_refund` computes deterministic `idempotency_key = f"{ticket_id}:{order_id}:refund"` and executes `INSERT INTO refunds (...) VALUES (...) ON CONFLICT (idempotency_key) DO NOTHING`. On retry after a post-commit drop, `rowcount == 0` triggers an `attempt_count` increment and returns the original `refund_id` with `status: "already_processed"` and **0 duplicate rows**.

```mermaid
sequenceDiagram
    autonumber
    participant A3 as Resolution Agent (Write-Only Scope)
    participant MCP as FastMCP Tool Server
    participant DB as PostgreSQL / SQLite (UNIQUE idempotency_key)
    participant LF as Langfuse (session_id = ticket_id)

    A3->>MCP: issue_refund(ticket_id, order_id, amount_cents, reason)
    MCP->>DB: INSERT INTO refunds (...) VALUES (...) ON CONFLICT (idempotency_key) DO NOTHING
    DB-->>MCP: COMMIT (rowcount=1, refund_id=REF-XXXX)
    MCP--xA3: PostCommitTimeoutError (15% post-commit response drop)
    A3->>LF: Record span status="retried_post_commit_drop"

    Note over A3,MCP: Resolution Agent retries issue_refund with identical arguments

    A3->>MCP: RETRY issue_refund(ticket_id, order_id, amount_cents, reason)
    MCP->>DB: INSERT INTO refunds (...) ON CONFLICT (idempotency_key) DO NOTHING
    DB-->>MCP: Conflict (rowcount=0) -> UPDATE attempt_count + SELECT existing row
    MCP-->>A3: status="already_processed", refund_id=REF-XXXX (0 duplicates)
    A3->>LF: Record span status="idempotent_replay"
```

## 3. Programmatic Tool-Scope Isolation & Typed Handoffs

Agents never generate raw SQL and never share an unrestricted tool registry. `ScopedToolExecutor` enforces per-role allowlists before dispatching to `FastMCP`, raising `ToolScopeViolationError` on any out-of-scope call:

| Agent Role | Allowed FastMCP Tools | Input Contract | Emitted Pydantic Contract |
| --- | --- | --- | --- |
| **Triage Agent** | `[]` (Zero tools) | Raw ticket + transcript | `TriageHandoff(intent, customer_id, order_id, summary)` |
| **Lookup Agent** | `get_customer`, `get_order`, `get_return_policy` | `TriageHandoff` only | `EligibilityHandoff(eligible, refund_cents, policy_clause, escalation_reason)` |
| **Resolution Agent** | `issue_refund`, `escalate_ticket` | `EligibilityHandoff` + `ticket_id` + `order_id` | Committed refund receipt (`status: "issued"` / `"already_processed"`) or Tier-2 ticket escalation |

## 4. Relational Schema (`sql/schema.sql`)

Four normalized tables with identical DDL and `ON CONFLICT (idempotency_key) DO NOTHING` parity across PostgreSQL (`psycopg` when `DATABASE_URL` starts with `postgres`) and SQLite (local / CI / AWS Lambda):

1. `customers` — account tier (`Standard`, `VIP`, `Enterprise`), lifetime value in cents, SLA hours, open disputes.
2. `orders` — item metadata, category (`electronics`, `apparel`, `final_sale`, `digital_license`, `enterprise_hw`, `perishable`), `amount_cents`, `days_since_delivery`, delivery/defect/refund status.
3. `tickets` — contact-center ticket lifecycle (`open`, `resolved_refund`, `escalated`), `assigned_queue`, `policy_clause`, `escalation_reason`.
4. `refunds` — financial refund ledger with `idempotency_key TEXT NOT NULL UNIQUE`, `amount_cents`, `status`, and `attempt_count`.

## 5. Production Deployment Topology (AWS CloudFront + S3 OAC + Lambda)

- **Static Operations Blueprint UI**: `web/index.html` and `docs/architecture.svg` served from private S3 bucket `crm-multiagent-web-796330847946-us-west-2` behind CloudFront Origin Access Control (`E3L0WA0EECSNT2`).
- **Dynamic API Origin**: Python 3.12 AWS Lambda (`crm-multiagent-api-origin`) with the shared `portfolio-bedrock-rate-limiter:2` layer attached, routed via CloudFront `/api/*` behavior to Lambda Function URL.
