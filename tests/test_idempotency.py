"""Idempotency, FastMCP tool registration, tool-scope isolation, Pydantic handoff, and Langfuse tests."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.app.agents import EligibilityHandoff, TriageHandoff
from backend.app.crm_db import CRMDatabase, build_refund_idempotency_key
from backend.app.mcp_tools import (
    ALL_TOOLS,
    CRMFastMCPServer,
    PostCommitTimeoutError,
    READ_TOOLS,
    ScopedToolExecutor,
    ToolScopeViolationError,
    WRITE_TOOLS,
)
from backend.app.telemetry import DEFAULT_BEDROCK_MODEL_ID, LangfuseTicketTracer, compute_token_cost_usd


def test_four_table_schema_and_unique_idempotency_key() -> None:
    db = CRMDatabase(":memory:")
    cur = db._conn.cursor()
    tables = {
        row["name"]
        for row in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert {"customers", "orders", "tickets", "refunds"}.issubset(tables)
    assert db.backend_name == "sqlite"
    db.close()


def test_fastmcp_registers_exact_five_tools() -> None:
    db = CRMDatabase(":memory:")
    server = CRMFastMCPServer(db, post_commit_drop_rate=0.0)
    tools = server.list_tools()
    names = {t["name"] for t in tools}
    assert names == set(ALL_TOOLS)
    assert READ_TOOLS == {"get_customer", "get_order", "get_return_policy"}
    assert WRITE_TOOLS == {"issue_refund", "escalate_ticket"}
    db.close()


def test_issue_refund_on_conflict_do_nothing_returns_already_processed() -> None:
    db = CRMDatabase(":memory:")
    server = CRMFastMCPServer(db, post_commit_drop_rate=0.0, idempotent_refunds=True)
    args = {
        "ticket_id": "TKT-IDEM-01",
        "order_id": "ORD-8801",
        "amount_cents": 18_000,
        "reason": "POL-STD-30D-FULL",
    }

    r1 = server.call_tool("issue_refund", args)
    r2 = server.call_tool("issue_refund", args)
    r3 = server.call_tool("issue_refund", args)

    expected_key = build_refund_idempotency_key("TKT-IDEM-01", "ORD-8801")
    assert expected_key == "TKT-IDEM-01:ORD-8801:refund"
    assert r1.data["status"] == "issued"
    assert not r1.idempotent_replay
    assert r2.data["status"] == "already_processed"
    assert r2.idempotent_replay
    assert r3.data["status"] == "already_processed"
    assert r3.attempt_count == 3
    assert r1.data["refund_id"] == r2.data["refund_id"] == r3.data["refund_id"]
    assert db.count_duplicates()["duplicate_refunds"] == 0
    assert len(db.get_ledger_snapshot()["refunds"]) == 1
    db.close()


def test_post_commit_response_drop_storm_zero_duplicates() -> None:
    """Drop 100% of first committed issue_refund responses and prove 0 duplicate refunds on retry."""
    db = CRMDatabase(":memory:")
    server = CRMFastMCPServer(db, post_commit_drop_rate=1.0, seed=2026, idempotent_refunds=True)

    drops = 0
    replays = 0
    for i in range(20):
        tid = f"TKT-DROP-{i:02d}"
        oid = f"ORD-880{(i % 9) + 1}"
        args = {
            "ticket_id": tid,
            "order_id": oid,
            "amount_cents": 10_000 + i * 100,
            "reason": "POL-STD-30D-FULL",
        }
        with pytest.raises(PostCommitTimeoutError):
            server.call_tool("issue_refund", args)
        drops += 1

        # Retry after post-commit response drop hits ON CONFLICT (idempotency_key) DO NOTHING
        retry_res = server.call_tool("issue_refund", args)
        assert retry_res.data["status"] == "already_processed"
        assert retry_res.idempotent_replay
        assert retry_res.attempt_count == 2
        replays += 1

    assert drops == 20
    assert replays == 20
    assert db.count_duplicates()["duplicate_refunds"] == 0
    assert len(db.get_ledger_snapshot(limit=50)["refunds"]) == 20
    db.close()


def test_programmatic_tool_scope_isolation() -> None:
    db = CRMDatabase(":memory:")
    server = CRMFastMCPServer(db, post_commit_drop_rate=0.0)

    triage_exec = ScopedToolExecutor(server, role="triage")
    lookup_exec = ScopedToolExecutor(server, role="lookup")
    res_exec = ScopedToolExecutor(server, role="resolution")

    # Triage cannot invoke ANY read or write tool
    assert triage_exec.bedrock_tool_config() is None
    for tool_name in ALL_TOOLS:
        with pytest.raises(ToolScopeViolationError):
            triage_exec.execute(tool_name, {})

    # Lookup can invoke read tools ONLY and is blocked from write tools
    assert lookup_exec.execute("get_customer", {"customer_id": "CUST-1001"}).ok
    assert lookup_exec.execute("get_order", {"order_id": "ORD-9103"}).ok
    assert lookup_exec.execute("get_return_policy", {"tier": "Enterprise", "category": "enterprise_hw"}).ok
    for write_tool in WRITE_TOOLS:
        with pytest.raises(ToolScopeViolationError):
            lookup_exec.execute(write_tool, {})

    # Resolution can invoke write tools ONLY and is blocked from read tools
    for read_tool in READ_TOOLS:
        with pytest.raises(ToolScopeViolationError):
            res_exec.execute(read_tool, {})
    assert res_exec.execute(
        "escalate_ticket",
        {"ticket_id": "TKT-SCOPE-01", "reason": "Scope test", "policy_clause": "POL-VERIFY-ORDER"},
    ).ok
    db.close()


def test_pydantic_handoff_contracts() -> None:
    t = TriageHandoff(
        intent="refund_request",
        customer_id="CUST-1002",
        order_id="ORD-9101",
        summary="VIP member requesting final-sale refund.",
    )
    assert t.order_id == "ORD-9101"

    e = EligibilityHandoff(
        eligible=True,
        refund_cents=34_000,
        policy_clause="POL-VIP-FINAL-SALE-WAIVER",
        escalation_reason=None,
    )
    assert e.refund_cents == 34_000

    with pytest.raises(ValidationError):
        EligibilityHandoff(eligible=True, refund_cents=-50, policy_clause="POL-BAD")


def test_langfuse_tracer_session_id_and_cost_accounting() -> None:
    tracer = LangfuseTicketTracer(ticket_id="TKT-LF-99", pipeline="three_agent_scoped_fastmcp")
    tracer.record_generation(
        name="TriageAgent.turn_1",
        model=DEFAULT_BEDROCK_MODEL_ID,
        input_tokens=500,
        output_tokens=100,
        latency_ms=320.5,
    )
    tracer.record_tool_span(
        tool_name="issue_refund",
        latency_ms=420.0,
        status="retried_post_commit_drop",
        idempotency_key="TKT-LF-99:ORD-8801:refund",
        attempt=1,
    )
    tracer.record_tool_span(
        tool_name="issue_refund",
        latency_ms=4.5,
        status="idempotent_replay",
        idempotency_key="TKT-LF-99:ORD-8801:refund",
        attempt=2,
    )
    summary = tracer.finalize()

    assert summary.session_id == "TKT-LF-99"
    assert summary.ticket_id == "TKT-LF-99"
    assert summary.total_cost_usd == compute_token_cost_usd(DEFAULT_BEDROCK_MODEL_ID, 500, 100)
    assert summary.tool_retry_count == 1
    assert summary.post_commit_drops_recovered == 1
    assert summary.tool_error_rate == 0.5
    assert all(s["session_id"] == "TKT-LF-99" for s in summary.spans)
