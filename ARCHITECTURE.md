# Architecture — Multi-Agent CRM & Contact-Center Resolution Pipeline

## 1. System Topology (Scoped 3-Agent + Idempotent MCP + LangFuse)

Rather than dumping raw customer conversation history, full order tables, and an entire return policy handbook into a single expensive frontier prompt, **AegisCRM (`crm-multiagent-ops`)** separates responsibilities into three scoped agents passing compact typed dataclasses (`TriageHandoff` and `PolicyAssessment`) across an MCP Tool Server backed by a strict SHA-256 idempotency ledger.

```mermaid
flowchart LR
    User["Customer Ticket (Chat / Email / Portal / Phone)"] --> API["FastAPI / AWS Lambda API (/api/resolve)"]
    API --> A1["Agent 1: Intent & Tier Triage (Haiku Scoped)"]
    A1 -- "MCP Read: get_customer_tier" --> MCP["MCP Tool Server (mcp/2025-03)"]
    A1 -- "Compact TriageHandoff (~112 tok)" --> A2["Agent 2: Knowledge & Order Lookup (Nova Lite)"]
    A2 -- "MCP Read: get_order_history + lookup_return_policy" --> MCP
    A2 -- "Typed PolicyAssessment (~155 tok)" --> A3["Agent 3: Action & Escalation (Haiku Scoped)"]
    A3 -- "MCP Mutating + SHA-256 idempotency_key" --> MCP
    MCP --> DB["CRM SQLite / PostgreSQL Store + UNIQUE Idempotency Ledger"]
    A1 -. "OTel Spans" .-> LF["LangFuse / OpenTelemetry Cost & Latency Tracer"]
    A2 -. "OTel Spans" .-> LF
    A3 -. "OTel Spans" .-> LF
    MCP -. "Retry & Replay Spans" .-> LF
    A3 --> Out["Grounded Customer Reply + Audit Receipt"]
```

## 2. Post-Commit ACK Timeout & Idempotency Sequence

The hardest distributed failure mode in agentic customer-service pipelines is the **Post-Commit ACK Timeout**: the payment or CRM ledger commits a refund, then the API gateway drops the response before HTTP 200 reaches the agent.

- **Without idempotency keys (Monolithic Baseline):** retrying `issue_refund` commits a second row in `refund_ledger` (**duplicate refund**).
- **With deterministic SHA-256 `idempotency_key` (`MCPToolServer`):** retrying checks `idempotency_ledger` before writing, verifies the `request_hash` to block payload tampering, increments `attempt_count`, and replays the exact committed receipt with **0 duplicate writes**.

```mermaid
sequenceDiagram
    autonumber
    participant A3 as Agent 3 (Action & Escalation)
    participant MCP as MCP Tool Server
    participant DB as CRM Ledger (UNIQUE idempotency_key)
    participant LF as LangFuse / OTel Tracer

    A3->>A3: Compute idem_issue_refund_<sha256[:16]>
    A3->>MCP: call_tool("issue_refund", args, idempotency_key)
    MCP->>DB: SELECT * FROM idempotency_ledger WHERE idempotency_key = ?
    DB-->>MCP: Not found (first execution)
    MCP->>DB: BEGIN TX -> INSERT refund_ledger + INSERT idempotency_ledger -> COMMIT
    DB-->>MCP: Committed (refund_id = REF-XXXX)
    MCP--xA3: 504 Gateway Timeout (post_commit_ack_timeout!)
    A3->>LF: Record span status="retried_timeout" + backoff_ms

    Note over A3,MCP: Exponential backoff retry with IDENTICAL idempotency_key

    A3->>MCP: RETRY call_tool("issue_refund", args, idempotency_key)
    MCP->>DB: SELECT * FROM idempotency_ledger WHERE idempotency_key = ?
    DB-->>MCP: HIT! Committed record found (request_hash matches)
    MCP->>DB: UPDATE idempotency_ledger SET attempt_count = attempt_count + 1
    MCP-->>A3: 200 OK (original refund_id, idempotent_replay=true, duplicate_writes=0)
    A3->>LF: Record span status="idempotent_replay"
```

## 3. Typed Handoff Contracts

| Handoff Boundary | Dataclass | Typical Token Footprint | Key Fields |
| --- | --- | --- | --- |
| Agent 1 -> Agent 2 | `TriageHandoff` | ~112 tokens | `customer_tier`, `intent`, `extracted_order_ids`, `anger_detected`, `legal_or_chargeback_threat`, `missing_fields` |
| Agent 2 -> Agent 3 | `PolicyAssessment` | ~155 tokens | `target_order_id`, `eligible_for_refund`, `policy_exception_applied`, `recommended_action`, `recommended_amount_usd`, `policy_citations` |
| Agent 3 -> MCP Mutating Tool | `MCPToolResponse` | Deterministic key | `idempotency_key`, `idempotent_replay`, `attempt_count`, `refund_id` / `credit_id` / `escalation_id` |

## 4. Production Deployment Topology (AWS CloudFront + S3 OAC + Lambda)

- **Static UI Origin**: Create UI Pro (`data-theme="obsidian"`) Vite bundle synced to private S3 bucket (`crm-multiagent-web-<account>-<region>`) behind CloudFront Origin Access Control (`crm-multiagent-oac`).
- **Dynamic API Origin**: Zero-dependency Python 3.12 AWS Lambda (`crm-multiagent-api-origin`) attached to `/api/*` via Lambda Function URL serving `/api/health`, `/api/tools`, `/api/tickets`, `/api/benchmark`, `/api/resolve`, and `/api/crm-ledger`.
