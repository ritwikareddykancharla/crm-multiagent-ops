"""FastAPI backend for the Multi-Agent CRM & Contact-Center Resolution Pipeline."""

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
    MonolithicBaselineAgent,
    ScopedMultiAgentPipeline,
    TicketInput,
)
from backend.app.crm_db import CRMDatabase
from backend.app.mcp_tools import MCP_TOOL_CATALOG
from backend.app.scenarios import SCENARIO_CASES

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCHMARK_RESULTS_PATH = REPO_ROOT / "benchmarks" / "results.json"

app = FastAPI(
    title="CRM Multi-Agent Contact-Center Operations API",
    version="1.0.0",
    description=(
        "Scoped 3-Agent Contact-Center Resolution Pipeline with MCP Idempotent Tools, "
        "Chaos Timeout Recovery, and LangFuse/OpenTelemetry Cost Instrumentation."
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
    timeout_rate: float = Field(
        default=0.15, ge=0.0, le=0.5, description="Injected upstream MCP API timeout rate (0.0 - 0.5)"
    )
    seed: int = Field(default=42, description="Deterministic RNG seed for chaos simulation")
    compare_monolith: bool = Field(
        default=False, description="Also run the monolithic baseline in an isolated DB for comparison"
    )


@app.get("/api/health")
def health() -> Dict[str, Any]:
    return {
        "status": "healthy",
        "service": "crm-multiagent-ops",
        "mcp_tools_registered": len(MCP_TOOL_CATALOG),
        "scenarios_loaded": len(SCENARIO_CASES),
        "timestamp": int(time.time()),
    }


@app.get("/api/tools")
def list_mcp_tools() -> Dict[str, Any]:
    return {"protocol": "mcp/2025-03", "tools": MCP_TOOL_CATALOG}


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
            detail="benchmarks/results.json not generated yet. Run python3 benchmarks/run_benchmark.py",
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
    pipeline = ScopedMultiAgentPipeline(_DB, timeout_rate=req.timeout_rate, seed=req.seed)
    result = pipeline.resolve(ticket)
    payload: Dict[str, Any] = {
        "resolution": asdict(result),
        "timeout_rate": req.timeout_rate,
        "ledger_summary": _DB.get_ledger_snapshot(limit=25)["summary"],
    }

    if req.compare_monolith:
        iso_db = CRMDatabase(":memory:")
        try:
            baseline = MonolithicBaselineAgent(iso_db, timeout_rate=req.timeout_rate, seed=req.seed)
            base_res = baseline.resolve(ticket)
            payload["monolith_comparison"] = asdict(base_res)
        finally:
            iso_db.close()

    return payload


@app.get("/api/crm-ledger")
def get_crm_ledger(limit: int = 50) -> Dict[str, Any]:
    return _DB.get_ledger_snapshot(limit=limit)


@app.post("/api/reset")
def reset_crm_ledgers() -> Dict[str, Any]:
    _DB.reset_ledgers()
    return {"status": "reset", "ledger_summary": _DB.get_ledger_snapshot()["summary"]}
