"""Offline CI regression tests for the 3-agent pipeline, 40-ticket suite, FastAPI, Lambda, and live benchmark artifacts."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.agents import ThreeAgentScopedPipeline, TicketInput
from backend.app.crm_db import CRMDatabase
from backend.app.main import app
from backend.lambda_handler import lambda_handler
from benchmarks.run_benchmark import run_benchmark

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_offline_40_scenario_ci_gate_zero_duplicates() -> None:
    """Offline CI gate: 40/40 accuracy, 0 duplicate refunds, and >=3 post-commit drops recovered."""
    results = run_benchmark(mode="deterministic", post_commit_drop_rate=0.15, seed=2026)
    multi = results["summary"]["three_agent_scoped_fastmcp"]
    mono = results["summary"]["single_monolithic_prompt"]

    assert results["total_cases"] == 40
    assert multi["task_resolution_accuracy_pct"] == 100.0
    assert multi["duplicate_refunds"] == 0
    assert multi["post_commit_drops_recovered_via_idempotency"] >= 3
    assert mono["duplicate_refunds"] >= 1


def test_vip_final_sale_waiver_handoffs() -> None:
    db = CRMDatabase(":memory:")
    pipe = ThreeAgentScopedPipeline(db, post_commit_drop_rate=0.0, mode="deterministic")
    res = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-VIP",
            customer_id="CUST-1002",
            channel="chat",
            message="VIP member requesting refund on final-sale bag ORD-9101.",
        )
    )
    assert res.action_taken == "issue_refund"
    assert res.target_order_id == "ORD-9101"
    assert res.refund_cents == 34_000
    assert res.policy_clause == "POL-VIP-FINAL-SALE-WAIVER"
    assert res.triage_handoff is not None
    assert res.eligibility_handoff is not None
    assert res.eligibility_handoff["eligible"] is True
    assert res.duplicate_refunds == 0
    db.close()


def test_partial_refund_window_exact_cents() -> None:
    db = CRMDatabase(":memory:")
    pipe = ThreeAgentScopedPipeline(db, post_commit_drop_rate=0.0, mode="deterministic")
    # Standard day 38 (31-45d -> 50% of 16,000 cents = 8,000 cents)
    res_std = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-PART-STD",
            customer_id="CUST-1006",
            channel="email",
            message="Returning keyboard ORD-8802 delivered 38 days ago.",
        )
    )
    assert res_std.action_taken == "issue_refund"
    assert res_std.refund_cents == 8_000
    assert res_std.policy_clause == "POL-STD-PARTIAL-50PCT"

    # VIP day 54 (46-60d -> 75% of 28,000 cents = 21,000 cents)
    res_vip = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-PART-VIP",
            customer_id="CUST-1007",
            channel="email",
            message="Returning earbuds ORD-9102 delivered 54 days ago.",
        )
    )
    assert res_vip.action_taken == "issue_refund"
    assert res_vip.refund_cents == 21_000
    assert res_vip.policy_clause == "POL-VIP-PARTIAL-75PCT"
    db.close()


def test_multi_order_dispute_isolates_defective_order() -> None:
    db = CRMDatabase(":memory:")
    pipe = ThreeAgentScopedPipeline(db, post_commit_drop_rate=0.0, mode="deterministic")
    res = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-MULTI",
            customer_id="CUST-1004",
            channel="email",
            message="ORD-7203 docking hub is working well and I will keep it. ORD-7204 webcam arrived defective — refund ORD-7204.",
        )
    )
    assert res.action_taken == "issue_refund"
    assert res.target_order_id == "ORD-7204"
    assert res.refund_cents == 22_500
    db.close()


def test_non_returnable_and_chargeback_escalate() -> None:
    db = CRMDatabase(":memory:")
    pipe = ThreeAgentScopedPipeline(db, post_commit_drop_rate=0.0, mode="deterministic")

    res_digital = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-DIG",
            customer_id="CUST-1002",
            channel="chat",
            message="VIP refund request for digital license ORD-8812.",
        )
    )
    assert res_digital.action_taken == "escalate_ticket"
    assert res_digital.policy_clause == "POL-NON-RETURNABLE"
    assert res_digital.refund_cents == 0

    res_legal = pipe.resolve(
        TicketInput(
            ticket_id="TKT-UNIT-LEGAL",
            customer_id="CUST-1002",
            channel="phone_transcript",
            message="ORD-9504 stopped charging and I am filing a credit card chargeback with my attorney!",
        )
    )
    assert res_legal.action_taken == "escalate_ticket"
    assert res_legal.policy_clause == "POL-LEGAL-CHARGEBACK"
    assert res_legal.refund_cents == 0
    db.close()


def test_live_bedrock_benchmark_artifact_integrity() -> None:
    """Validate committed live AWS Bedrock results.json meets release gate invariants."""
    results_path = REPO_ROOT / "benchmarks" / "results.json"
    assert results_path.exists(), "benchmarks/results.json must be committed"
    data = json.loads(results_path.read_text(encoding="utf-8"))
    assert data["execution_mode"] == "bedrock"
    assert data["bedrock_model_id"] == "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    assert data["total_cases"] == 40
    assert data["injected_post_commit_drop_rate"] == 0.15

    multi = data["summary"]["three_agent_scoped_fastmcp"]
    assert multi["duplicate_refunds"] == 0
    assert multi["post_commit_drops_recovered_via_idempotency"] >= 1
    assert multi["task_resolution_accuracy_pct"] >= 90.0
    assert multi["avg_cost_per_resolved_ticket_usd"] > 0.0
    assert multi["p95_latency_ms"] > 0.0


def test_fastapi_endpoints() -> None:
    client = TestClient(app)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "healthy"
    assert r_health.json()["mcp_tools_registered"] == 5

    r_tools = client.get("/api/tools")
    assert r_tools.status_code == 200
    assert len(r_tools.json()["tools"]) == 5

    r_tickets = client.get("/api/tickets")
    assert r_tickets.status_code == 200
    assert r_tickets.json()["count"] == 40

    r_resolve = client.post(
        "/api/resolve",
        json={
            "ticket_id": "TKT-API-DROP",
            "customer_id": "CUST-1003",
            "message": "Returning Noise-Canceling Studio Headset ORD-8801 delivered 11 days ago for a refund.",
            "post_commit_drop_rate": 1.0,
            "seed": 2026,
            "compare_monolith": True,
        },
    )
    assert r_resolve.status_code == 200
    body = r_resolve.json()
    assert body["resolution"]["action_taken"] == "issue_refund"
    assert body["resolution"]["duplicate_refunds"] == 0
    assert body["resolution"]["post_commit_drops_recovered"] == 1
    assert body["monolith_comparison"]["duplicate_refunds"] == 1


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
                    "ticket_id": "TKT-LMB-DROP",
                    "customer_id": "CUST-1001",
                    "message": "Enterprise Edge Gateway ORD-9103 failed at day 78. Requesting refund.",
                    "post_commit_drop_rate": 1.0,
                    "seed": 2026,
                }
            ),
        }
    )
    assert resolve_resp["statusCode"] == 200
    data = json.loads(resolve_resp["body"])
    assert data["resolution"]["action_taken"] == "issue_refund"
    assert data["resolution"]["refund_cents"] == 128_000
    assert data["resolution"]["duplicate_refunds"] == 0
    assert data["resolution"]["post_commit_drops_recovered"] == 1
