"""AWS Lambda Function URL handler for CloudFront `/api/*` origin.

Serves `/api/health`, `/api/tools`, `/api/tickets`, `/api/benchmark`, `/api/resolve`,
`/api/crm-ledger`, and `/api/reset` on AWS Lambda Python 3.12 with the shared
`portfolio-bedrock-rate-limiter` layer attached.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict

from backend.app.agents import (
    MonolithicBaselinePipeline,
    ThreeAgentScopedPipeline,
    TicketInput,
)
from backend.app.crm_db import CRMDatabase
from backend.app.mcp_tools import MCP_TOOL_CATALOG
from backend.app.scenarios import SCENARIO_CASES
from backend.app.telemetry import DEFAULT_BEDROCK_MODEL_ID

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCHMARK_RESULTS_PATH = REPO_ROOT / "benchmarks" / "results.json"

_LAMBDA_DB = CRMDatabase(":memory:")


def _seed_initial_ledger_once() -> None:
    """Seed representative ledger entries on cold start so /api/crm-ledger shows live rows immediately."""
    snap = _LAMBDA_DB.get_ledger_snapshot(limit=5)
    if snap["summary"]["idempotency_keys_recorded"] > 0:
        return
    pipe = ThreeAgentScopedPipeline(
        _LAMBDA_DB,
        post_commit_drop_rate=0.15,
        seed=2026,
        mode="deterministic",
    )
    for tid in ("TKT-4003", "TKT-4017", "TKT-4023"):
        case = next((c for c in SCENARIO_CASES if c["ticket_id"] == tid), None)
        if case:
            _LAMBDA_DB.reset_order_statuses()
            pipe.resolve(TicketInput(**case))


def _json_response(status: int, body: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(body),
    }


def _parse_body(event: Dict[str, Any]) -> Dict[str, Any]:
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def lambda_handler(event: Dict[str, Any], _context: Any = None) -> Dict[str, Any]:
    _seed_initial_ledger_once()

    http_ctx = event.get("requestContext", {}).get("http", {})
    method = (http_ctx.get("method") or event.get("httpMethod") or "GET").upper()
    path = (event.get("rawPath") or event.get("path") or "/api/health").rstrip("/")

    if method == "OPTIONS":
        return _json_response(200, {"ok": True})

    if method == "GET" and path == "/api/health":
        return _json_response(
            200,
            {
                "status": "healthy",
                "runtime": "aws-lambda-python3.12",
                "service": "crm-multiagent-ops",
                "db_backend": _LAMBDA_DB.backend_name,
                "mcp_tools_registered": len(MCP_TOOL_CATALOG),
                "scenarios_loaded": len(SCENARIO_CASES),
                "bedrock_model_id": DEFAULT_BEDROCK_MODEL_ID,
                "timestamp": int(time.time()),
            },
        )

    if method == "GET" and path == "/api/tools":
        return _json_response(
            200,
            {
                "protocol": "fastmcp/mcp",
                "tool_scopes": {
                    "triage": [],
                    "lookup": ["get_customer", "get_order", "get_return_policy"],
                    "resolution": ["issue_refund", "escalate_ticket"],
                },
                "tools": MCP_TOOL_CATALOG,
            },
        )

    if method == "GET" and path == "/api/tickets":
        customers = {c["customer_id"]: c for c in _LAMBDA_DB.list_customers()}
        tickets = [
            {
                **case,
                "customer_name": customers[case["customer_id"]]["name"]
                if case["customer_id"] in customers
                else "Unverified Customer",
                "customer_tier": customers[case["customer_id"]]["tier"]
                if case["customer_id"] in customers
                else "Unknown",
            }
            for case in SCENARIO_CASES
        ]
        return _json_response(
            200, {"count": len(tickets), "tickets": tickets, "customers": list(customers.values())}
        )

    if method == "GET" and path == "/api/benchmark":
        if BENCHMARK_RESULTS_PATH.exists():
            data = json.loads(BENCHMARK_RESULTS_PATH.read_text(encoding="utf-8"))
            return _json_response(200, data)
        return _json_response(404, {"error": "benchmarks/results.json not found"})

    if method == "GET" and path == "/api/crm-ledger":
        return _json_response(200, _LAMBDA_DB.get_ledger_snapshot(limit=60))

    if method == "POST" and path == "/api/reset":
        _LAMBDA_DB.reset_ledgers()
        return _json_response(
            200, {"status": "reset", "ledger_summary": _LAMBDA_DB.get_ledger_snapshot()["summary"]}
        )

    if method == "POST" and path == "/api/resolve":
        body = _parse_body(event)
        customer_id = str(body.get("customer_id") or "").strip()
        message = str(body.get("message") or "").strip()
        if not customer_id or not message:
            return _json_response(400, {"error": "customer_id and message are required"})

        drop_rate = max(
            0.0,
            min(1.0, float(body.get("post_commit_drop_rate", body.get("timeout_rate", 0.15)))),
        )
        seed = int(body.get("seed", 2026))
        ticket_id = str(body.get("ticket_id") or f"LIVE-{uuid.uuid4().hex[:6].upper()}")
        channel = str(body.get("channel") or "chat")
        compare_monolith = bool(body.get("compare_monolith", True))

        ticket = TicketInput(
            ticket_id=ticket_id,
            customer_id=customer_id,
            channel=channel,
            message=message,
        )

        _LAMBDA_DB.reset_order_statuses()
        pipeline = ThreeAgentScopedPipeline(
            _LAMBDA_DB,
            post_commit_drop_rate=drop_rate,
            seed=seed,
            mode="deterministic",
        )
        result = pipeline.resolve(ticket)

        resp_body: Dict[str, Any] = {
            "resolution": asdict(result),
            "post_commit_drop_rate": drop_rate,
            "ledger_summary": _LAMBDA_DB.get_ledger_snapshot(limit=30)["summary"],
        }

        if compare_monolith:
            iso_db = CRMDatabase(":memory:", allow_unprotected_baseline=True)
            try:
                base = MonolithicBaselinePipeline(
                    iso_db,
                    post_commit_drop_rate=drop_rate,
                    seed=seed,
                    mode="deterministic",
                )
                resp_body["monolith_comparison"] = asdict(base.resolve(ticket))
            finally:
                iso_db.close()

        return _json_response(200, resp_body)

    return _json_response(404, {"error": f"Route not found: {method} {path}"})
