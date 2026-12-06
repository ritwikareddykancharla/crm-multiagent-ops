"""CI regression tests for the Scoped 3-Agent Pipeline, 40-case benchmark, FastAPI, and Lambda."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from backend.app.agents import ScopedMultiAgentPipeline, TicketInput
from backend.app.crm_db import CRMDatabase
from backend.app.main import app
from backend.lambda_handler import lambda_handler
from benchmarks.run_benchmark import run_benchmark


def test_ci_40_case_regression_gate() -> None:
    """Hard CI gate: >=90% accuracy AND strictly 0 duplicate mutating calls under 15% API timeouts."""
    results = run_benchmark(timeout_rate=0.15, seed=2026)
    multi = results["summary"]["scoped_multi_agent_mcp"]
    mono = results["summary"]["monolithic_baseline"]

    assert results["total_cases"] == 40
    assert multi["task_resolution_accuracy_pct"] >= 90.0
    assert multi["duplicate_mutating_tool_calls"] == 0
    assert multi["task_resolution_accuracy_pct"] > mono["task_resolution_accuracy_pct"]
    assert multi["avg_cost_per_resolved_ticket_usd"] < mono["avg_cost_per_resolved_ticket_usd"]
    assert multi["idempotent_replays_intercepted"] >= 1


def test_vip_final_sale_exception_and_compact_handoff() -> None:
    db = CRMDatabase(":memory:")
    pipe = ScopedMultiAgentPipeline(db, timeout_rate=0.0, seed=11)
    res = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-VIP",
            customer_id="CUST-1002",
            channel="chat",
            message="Hi, I'm VIP and want a refund on final sale bag ORD-9101.",
        )
    )
    assert res.action_taken == "issue_refund"
    assert res.target_order_id == "ORD-9101"
    assert res.amount_usd == 340.0
    assert res.handoff is not None
    assert res.handoff["customer_tier"] == "VIP"
    assert res.assessment is not None
    assert res.assessment["policy_exception_applied"] == "VIP Final-Sale Waiver"
    assert res.duplicate_mutating_calls == 0
    db.close()


def test_multi_order_dispute_isolates_defective_order() -> None:
    db = CRMDatabase(":memory:")
    pipe = ScopedMultiAgentPipeline(db, timeout_rate=0.0, seed=12)
    res = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-MULTI",
            customer_id="CUST-1004",
            channel="email",
            message="ORD-7203 docking hub is working well and I'll keep it, but ORD-7204 webcam is defective — refund ORD-7204.",
        )
    )
    assert res.action_taken == "issue_refund"
    assert res.target_order_id == "ORD-7204"
    assert res.amount_usd == 225.0
    db.close()


def test_angry_chargeback_threat_escalates_p1() -> None:
    db = CRMDatabase(":memory:")
    pipe = ScopedMultiAgentPipeline(db, timeout_rate=0.0, seed=13)
    res = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-ANGRY",
            customer_id="CUST-1005",
            channel="phone_transcript",
            message="Completely unacceptable!! ORD-9501 failed and I'm filing a chargeback!",
        )
    )
    assert res.action_taken == "create_escalation_ticket"
    assert res.assessment is not None
    assert res.assessment["escalation_priority"] == "P1"
    assert res.assessment["escalation_queue"] == "tier2-executive-retention"
    db.close()


def test_missing_order_id_never_guesses_on_multi_order_customer() -> None:
    db = CRMDatabase(":memory:")
    pipe = ScopedMultiAgentPipeline(db, timeout_rate=0.0, seed=14)
    res = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-MISSING",
            customer_id="CUST-1012",
            channel="chat",
            message="Can you refund my recent order? Forgot which number.",
        )
    )
    assert res.action_taken == "request_clarification"
    assert res.amount_usd == 0.0
    assert len(db.get_ledger_snapshot()["refund_ledger"]) == 0
    db.close()


def test_fastapi_endpoints() -> None:
    client = TestClient(app)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "healthy"

    r_tickets = client.get("/api/tickets")
    assert r_tickets.status_code == 200
    assert r_tickets.json()["count"] == 40

    r_resolve = client.post(
        "/api/resolve",
        json={
            "ticket_id": "TKT-API-01",
            "customer_id": "CUST-1002",
            "message": "Need a VIP refund on final sale ORD-9101.",
            "timeout_rate": 0.2,
            "seed": 99,
            "compare_monolith": True,
        },
    )
    assert r_resolve.status_code == 200
    body = r_resolve.json()
    assert body["resolution"]["action_taken"] == "issue_refund"
    assert body["resolution"]["duplicate_mutating_calls"] == 0
    assert "monolith_comparison" in body

    r_ledger = client.get("/api/crm-ledger")
    assert r_ledger.status_code == 200
    assert r_ledger.json()["summary"]["total_duplicate_mutations"] == 0


def test_lambda_handler_routes() -> None:
    health_resp = lambda_handler(
        {"rawPath": "/api/health", "requestContext": {"http": {"method": "GET"}}}
    )
    assert health_resp["statusCode"] == 200
    assert json.loads(health_resp["body"])["status"] == "healthy"

    resolve_resp = lambda_handler(
        {
            "rawPath": "/api/resolve",
            "requestContext": {"http": {"method": "POST"}},
            "body": json.dumps(
                {
                    "ticket_id": "TKT-LMB-01",
                    "customer_id": "CUST-1007",
                    "message": "Requesting VIP refund for ORD-9102 earbuds delivered 54 days ago.",
                    "timeout_rate": 0.3,
                    "seed": 55,
                }
            ),
        }
    )
    assert resolve_resp["statusCode"] == 200
    data = json.loads(resolve_resp["body"])
    assert data["resolution"]["action_taken"] == "issue_refund"
    assert data["resolution"]["duplicate_mutating_calls"] == 0
