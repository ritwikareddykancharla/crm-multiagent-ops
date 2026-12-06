"""FastAPI service for the Scoped 3-Agent Contact-Center Resolution Pipeline."""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from backend.app.agents import (
    MonolithicBaselinePipeline,
    ThreeAgentScopedPipeline,
    TicketInput,
)
from backend.app.crm_db import CRMDatabase
from backend.app.mcp_tools import MCP_TOOL_CATALOG
from backend.app.scenarios import SCENARIO_CASES
from backend.app.telemetry import DEFAULT_BEDROCK_MODEL_ID

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCHMARK_RESULTS_PATH = REPO_ROOT / "benchmarks" / "results.json"

app = FastAPI(
    title="CRM Multi-Agent Contact-Center Operations API",
    version="2.0.0",
    description=(
        "Scoped 3-Agent Contact-Center Resolution Pipeline (Triage -> Lookup -> Resolution) "
        "with Pydantic handoffs, FastMCP idempotent tools, PostgreSQL/SQLite parity, "
        "and Langfuse per-ticket telemetry."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_DB = CRMDatabase(db_path=os.getenv("CRM_DB_PATH", ":memory:"))


class ResolveTicketRequest(BaseModel):
    ticket_id: Optional[str] = Field(default=None, description="Optional ticket identifier")
    customer_id: str = Field(..., description="CRM customer ID (e.g. CUST-1002)")
    message: str = Field(..., min_length=3, description="Customer complaint or request text")
    channel: str = Field(default="chat", description="Support channel")
    post_commit_drop_rate: float = Field(
        default=0.15,
        ge=0.0,
        le=1.0,
        description="Post-commit issue_refund response drop rate (0.0 - 1.0)",
    )
    seed: int = Field(default=2026, description="Deterministic seed for post-commit drop selection")
    compare_monolith: bool = Field(
        default=True,
        description="Also run the single monolithic baseline on an isolated unprotected store",
    )
    mode: str = Field(
        default="deterministic",
        pattern="^(deterministic|bedrock)$",
        description="Execution engine: deterministic (offline policy) or bedrock (live Claude Haiku 4.5)",
    )


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "status": "healthy",
        "runtime": "fastapi-python3.12",
        "service": "crm-multiagent-ops",
        "db_backend": _DB.backend_name,
        "mcp_tools_registered": len(MCP_TOOL_CATALOG),
        "scenarios_loaded": len(SCENARIO_CASES),
        "bedrock_model_id": DEFAULT_BEDROCK_MODEL_ID,
        "timestamp": int(time.time()),
    }


@app.get("/api/tools")
def list_mcp_tools() -> Dict[str, Any]:
    return {
        "protocol": "fastmcp/mcp",
        "tool_scopes": {
            "triage": [],
            "lookup": ["get_customer", "get_order", "get_return_policy"],
            "resolution": ["issue_refund", "escalate_ticket"],
        },
        "tools": MCP_TOOL_CATALOG,
    }


@app.get("/api/tickets")
def list_tickets() -> Dict[str, Any]:
    customers = {c["customer_id"]: c for c in _DB.list_customers()}
    enriched: List[Dict[str, Any]] = []
    for case in SCENARIO_CASES:
        cust = customers.get(case["customer_id"])
        enriched.append(
            {
                **case,
                "customer_name": cust["name"] if cust else "Unverified Customer",
                "customer_tier": cust["tier"] if cust else "Unknown",
            }
        )
    return {"count": len(enriched), "tickets": enriched, "customers": list(customers.values())}


@app.get("/api/benchmark")
def get_benchmark() -> Dict[str, Any]:
    if not BENCHMARK_RESULTS_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail="benchmarks/results.json not found. Run python3 benchmarks/run_benchmark.py --mode bedrock",
        )
    return json.loads(BENCHMARK_RESULTS_PATH.read_text(encoding="utf-8"))


@app.post("/api/resolve")
def resolve_ticket(req: ResolveTicketRequest) -> Dict[str, Any]:
    ticket_id = req.ticket_id or f"LIVE-{uuid.uuid4().hex[:6].upper()}"
    ticket = TicketInput(
        ticket_id=ticket_id,
        customer_id=req.customer_id.strip(),
        channel=req.channel,
        message=req.message.strip(),
    )

    _DB.reset_order_statuses()
    pipeline = ThreeAgentScopedPipeline(
        _DB,
        post_commit_drop_rate=req.post_commit_drop_rate,
        seed=req.seed,
        mode=req.mode,
    )
    result = pipeline.resolve(ticket)
    payload: Dict[str, Any] = {
        "resolution": asdict(result),
        "post_commit_drop_rate": req.post_commit_drop_rate,
        "ledger_summary": _DB.get_ledger_snapshot(limit=30)["summary"],
    }

    if req.compare_monolith:
        iso_db = CRMDatabase(":memory:", allow_unprotected_baseline=True)
        try:
            baseline = MonolithicBaselinePipeline(
                iso_db,
                post_commit_drop_rate=req.post_commit_drop_rate,
                seed=req.seed,
                mode=req.mode,
            )
            payload["monolith_comparison"] = asdict(baseline.resolve(ticket))
        finally:
            iso_db.close()

    return payload


@app.get("/api/crm-ledger")
def get_crm_ledger(limit: int = 60) -> Dict[str, Any]:
    return _DB.get_ledger_snapshot(limit=limit)


@app.post("/api/reset")
def reset_crm_ledgers() -> Dict[str, Any]:
    _DB.reset_ledgers()
    return {"status": "reset", "ledger_summary": _DB.get_ledger_snapshot()["summary"]}
