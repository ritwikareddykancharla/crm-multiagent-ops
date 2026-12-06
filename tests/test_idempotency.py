"""Strict idempotency & chaos-timeout recovery tests for the MCP Tool Server and CRM DB."""

from __future__ import annotations

import pytest

from backend.app.crm_db import CRMDatabase, build_idempotency_key
from backend.app.mcp_tools import (
    MCPIdempotencyConflictError,
    MCPToolServer,
    MCPToolTimeoutError,
)


def test_deterministic_idempotency_key_stability() -> None:
    k1 = build_idempotency_key("TKT-4001", "issue_refund", "ORD-8801", 189.0)
    k2 = build_idempotency_key("tkt-4001 ", "ISSUE_REFUND", "ord-8801", 189.00)
    k3 = build_idempotency_key("TKT-4001", "issue_refund", "ORD-8801", 190.0)
    assert k1 == k2
    assert k1 != k3
    assert k1.startswith("idem_issue_refund_")


def test_idempotent_refund_replay_never_duplicates() -> None:
    db = CRMDatabase(":memory:")
    mcp = MCPToolServer(db, timeout_rate=0.0, require_idempotency_key=True)
    key = build_idempotency_key("TKT-9001", "issue_refund", "ORD-8801", 189.0)
    args = {
        "ticket_id": "TKT-9001",
        "customer_id": "CUST-1003",
        "order_id": "ORD-8801",
        "amount_usd": 189.0,
        "reason": "Within 30-day window",
        "idempotency_key": key,
    }

    first = mcp.call_tool("issue_refund", args, idempotency_key=key)
    second = mcp.call_tool("issue_refund", args, idempotency_key=key)
    third = mcp.call_tool("issue_refund", args, idempotency_key=key)

    assert first.ok and not first.idempotent_replay
    assert second.ok and second.idempotent_replay
    assert third.ok and third.idempotent_replay
    assert first.data["refund_id"] == second.data["refund_id"] == third.data["refund_id"]
    assert third.attempt_count == 3

    dups = db.count_duplicates()
    assert dups["duplicate_refunds"] == 0
    assert dups["total_duplicate_mutations"] == 0
    assert len(db.get_ledger_snapshot()["refund_ledger"]) == 1
    db.close()


def test_idempotency_conflict_raises_on_payload_tampering() -> None:
    db = CRMDatabase(":memory:")
    mcp = MCPToolServer(db, timeout_rate=0.0, require_idempotency_key=True)
    key = build_idempotency_key("TKT-9002", "apply_account_credit", "CUST-1002", 50.0)

    mcp.call_tool(
        "apply_account_credit",
        {
            "ticket_id": "TKT-9002",
            "customer_id": "CUST-1002",
            "amount_usd": 50.0,
            "reason": "VIP recovery",
            "idempotency_key": key,
        },
        idempotency_key=key,
    )

    with pytest.raises(MCPIdempotencyConflictError):
        mcp.call_tool(
            "apply_account_credit",
            {
                "ticket_id": "TKT-9002",
                "customer_id": "CUST-1002",
                "amount_usd": 75.0,  # Tampered amount with same key!
                "reason": "VIP recovery",
                "idempotency_key": key,
            },
            idempotency_key=key,
        )
    db.close()


def test_mutating_tool_rejects_missing_idempotency_key() -> None:
    db = CRMDatabase(":memory:")
    mcp = MCPToolServer(db, timeout_rate=0.0, require_idempotency_key=True)
    with pytest.raises(ValueError, match="idempotency_key"):
        mcp.call_tool(
            "issue_refund",
            {
                "ticket_id": "TKT-9003",
                "customer_id": "CUST-1003",
                "order_id": "ORD-8801",
                "amount_usd": 189.0,
                "reason": "Missing key test",
            },
        )
    db.close()


def test_post_commit_timeout_storm_zero_duplicates() -> None:
    """Stress 50% injected timeouts across 25 refunds and guarantee ZERO duplicate writes."""
    db = CRMDatabase(":memory:")
    mcp = MCPToolServer(db, timeout_rate=0.50, seed=777, require_idempotency_key=True)

    replays_seen = 0
    timeouts_seen = 0

    for i in range(25):
        tid = f"TKT-STORM-{i:02d}"
        oid = f"ORD-880{(i % 9) + 1}"
        key = build_idempotency_key(tid, "issue_refund", oid, 100.0 + i)
        args = {
            "ticket_id": tid,
            "customer_id": "CUST-1003",
            "order_id": oid,
            "amount_usd": 100.0 + i,
            "reason": "Chaos stress refund",
            "idempotency_key": key,
        }
        succeeded = False
        for _ in range(12):
            try:
                resp = mcp.call_tool("issue_refund", args, idempotency_key=key)
                if resp.idempotent_replay:
                    replays_seen += 1
                succeeded = True
                break
            except MCPToolTimeoutError:
                timeouts_seen += 1
        assert succeeded, f"Ticket {tid} did not recover within 12 attempts"

    assert timeouts_seen > 0, "Expected chaos injector to produce timeouts"
    assert replays_seen > 0, "Expected post-commit ACK timeouts to trigger idempotent replays"
    dups = db.count_duplicates()
    assert dups["duplicate_refunds"] == 0
    assert dups["total_duplicate_mutations"] == 0
    assert len(db.get_ledger_snapshot(limit=100)["refund_ledger"]) == 25
    db.close()


def test_mcp_tool_catalog_schema() -> None:
    db = CRMDatabase(":memory:")
    mcp = MCPToolServer(db)
    tools = mcp.list_tools()
    names = {t["name"] for t in tools}
    assert {
        "get_customer_tier",
        "get_order_history",
        "lookup_return_policy",
        "issue_refund",
        "apply_account_credit",
        "create_escalation_ticket",
    }.issubset(names)
    for t in tools:
        if t["mutating"]:
            assert "idempotency_key" in t["inputSchema"]["required"]
    db.close()
