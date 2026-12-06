"""MCP Tool Server exposing read & idempotency-protected mutating CRM tools.

Implements Model Context Protocol (MCP) tool schemas, deterministic idempotency-key
deduplication, and configurable chaos/timeout fault injection (including post-commit
ACK timeouts, the exact failure mode that causes duplicate refunds without idempotency!).
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from backend.app.crm_db import CRMDatabase, build_idempotency_key


class MCPToolTimeoutError(TimeoutError):
    """Raised when an upstream CRM/Payments API times out (pre-commit or post-commit ACK drop)."""

    def __init__(self, tool_name: str, phase: str, latency_ms: float) -> None:
        self.tool_name = tool_name
        self.phase = phase  # "pre_commit_timeout" | "post_commit_ack_timeout"
        self.latency_ms = latency_ms
        super().__init__(f"MCP tool '{tool_name}' timed out during {phase} after {latency_ms:.0f}ms")


class MCPIdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with a mismatched payload."""


@dataclass
class MCPToolResponse:
    tool_name: str
    ok: bool
    data: Dict[str, Any]
    latency_ms: float
    idempotency_key: Optional[str] = None
    idempotent_replay: bool = False
    attempt_count: int = 1


MCP_TOOL_CATALOG: List[Dict[str, Any]] = [
    {
        "name": "get_customer_tier",
        "description": "Fetch CRM customer profile, tier (Standard/VIP/Enterprise), LTV, and SLA hours.",
        "mutating": False,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {"customer_id": {"type": "string"}},
            "required": ["customer_id"],
        },
    },
    {
        "name": "get_order_history",
        "description": "Retrieve customer order history or a specific order record with status and warranty flag.",
        "mutating": False,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "customer_id": {"type": "string"},
                "order_id": {"type": "string"},
            },
            "required": ["customer_id"],
        },
    },
    {
        "name": "lookup_return_policy",
        "description": "Lookup tier-specific return window, auto-refund cap, goodwill credit limit, and final-sale exceptions.",
        "mutating": False,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "tier": {"type": "string", "enum": ["Standard", "VIP", "Enterprise"]},
                "category": {"type": "string"},
            },
            "required": ["tier"],
        },
    },
    {
        "name": "issue_refund",
        "description": "Issue a financial refund for an order. Protected by strict deterministic idempotency_key deduplication.",
        "mutating": True,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "customer_id": {"type": "string"},
                "order_id": {"type": "string"},
                "amount_usd": {"type": "number"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "customer_id", "order_id", "amount_usd", "reason", "idempotency_key"],
        },
    },
    {
        "name": "apply_account_credit",
        "description": "Apply goodwill/service-recovery credit to a customer account. Protected by strict idempotency_key.",
        "mutating": True,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "customer_id": {"type": "string"},
                "amount_usd": {"type": "number"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "customer_id", "amount_usd", "reason", "idempotency_key"],
        },
    },
    {
        "name": "create_escalation_ticket",
        "description": "Escalate a complex, high-value, or chargeback-risk ticket to a Tier-2 specialist queue with idempotency.",
        "mutating": True,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string"},
                "customer_id": {"type": "string"},
                "order_id": {"type": "string"},
                "priority": {"type": "string", "enum": ["P1", "P2", "P3"]},
                "queue": {"type": "string"},
                "summary": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["ticket_id", "customer_id", "priority", "queue", "summary", "idempotency_key"],
        },
    },
]


class MCPToolServer:
    """MCP Tool Server with deterministic idempotency enforcement and injectable timeout chaos."""

    def __init__(
        self,
        db: CRMDatabase,
        *,
        timeout_rate: float = 0.0,
        seed: int = 42,
        require_idempotency_key: bool = True,
    ) -> None:
        self.db = db
        self.timeout_rate = max(0.0, min(0.8, float(timeout_rate)))
        self.rng = random.Random(seed)
        self.require_idempotency_key = require_idempotency_key

    def list_tools(self) -> List[Dict[str, Any]]:
        return MCP_TOOL_CATALOG

    @staticmethod
    def _hash_payload(tool_name: str, payload: Dict[str, Any]) -> str:
        clean = {k: v for k, v in payload.items() if k != "idempotency_key"}
        raw = json.dumps({"tool": tool_name, "args": clean}, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _should_inject_timeout(self) -> bool:
        if self.timeout_rate <= 0.0:
            return False
        return self.rng.random() < self.timeout_rate

    def _base_latency_ms(self, tool_name: str) -> float:
        base = {
            "get_customer_tier": 24.0,
            "get_order_history": 36.0,
            "lookup_return_policy": 18.0,
            "issue_refund": 72.0,
            "apply_account_credit": 58.0,
            "create_escalation_ticket": 45.0,
        }.get(tool_name, 30.0)
        return round(base + self.rng.uniform(4.0, 18.0), 2)

    def call_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        idempotency_key: Optional[str] = None,
    ) -> MCPToolResponse:
        key = idempotency_key or arguments.get("idempotency_key")
        latency = self._base_latency_ms(tool_name)

        # Read tools (pre-commit network timeout possible)
        if tool_name == "get_customer_tier":
            if self._should_inject_timeout():
                raise MCPToolTimeoutError(tool_name, "pre_commit_timeout", latency + 310.0)
            customer = self.db.get_customer(arguments["customer_id"])
            if not customer:
                return MCPToolResponse(
                    tool_name=tool_name,
                    ok=False,
                    data={"error": "customer_not_found", "customer_id": arguments["customer_id"]},
                    latency_ms=latency,
                )
            return MCPToolResponse(tool_name=tool_name, ok=True, data=customer, latency_ms=latency)

        if tool_name == "get_order_history":
            if self._should_inject_timeout():
                raise MCPToolTimeoutError(tool_name, "pre_commit_timeout", latency + 340.0)
            customer_id = arguments["customer_id"]
            order_id = arguments.get("order_id")
            orders = self.db.get_orders_for_customer(customer_id, order_id=order_id)
            return MCPToolResponse(
                tool_name=tool_name,
                ok=True,
                data={"customer_id": customer_id, "orders": orders, "count": len(orders)},
                latency_ms=latency,
            )

        if tool_name == "lookup_return_policy":
            if self._should_inject_timeout():
                raise MCPToolTimeoutError(tool_name, "pre_commit_timeout", latency + 280.0)
            tier = arguments.get("tier", "Standard")
            policy = self.db.get_return_policy(tier) or self.db.get_return_policy("Standard")
            category = arguments.get("category", "electronics")
            return MCPToolResponse(
                tool_name=tool_name,
                ok=True,
                data={
                    **(policy or {}),
                    "evaluated_category": category,
                    "final_sale_blocked": category == "final_sale"
                    and not bool((policy or {}).get("final_sale_exception_allowed", 0)),
                },
                latency_ms=latency,
            )

        # Mutating tools
        if tool_name in ("issue_refund", "apply_account_credit", "create_escalation_ticket"):
            return self._execute_mutating_tool(tool_name, arguments, key, latency)

        raise ValueError(f"Unknown MCP tool: {tool_name}")

    def _execute_mutating_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        idempotency_key: Optional[str],
        latency: float,
    ) -> MCPToolResponse:
        if self.require_idempotency_key and not idempotency_key:
            raise ValueError(f"Mutating MCP tool '{tool_name}' requires a deterministic idempotency_key")

        req_hash = self._hash_payload(tool_name, arguments)

        # 1. Strict idempotency check BEFORE any write!
        if idempotency_key:
            existing = self.db.get_idempotency_record(idempotency_key)
            if existing:
                if existing["request_hash"] != req_hash:
                    raise MCPIdempotencyConflictError(
                        f"Idempotency key '{idempotency_key}' reused with mismatched payload"
                    )
                attempts = self.db.increment_idempotency_attempt(idempotency_key)
                saved_resp = json.loads(existing["response_json"])
                saved_resp["idempotent_replay"] = True
                saved_resp["attempt_count"] = attempts
                return MCPToolResponse(
                    tool_name=tool_name,
                    ok=True,
                    data=saved_resp,
                    latency_ms=round(latency * 0.45, 2),
                    idempotency_key=idempotency_key,
                    idempotent_replay=True,
                    attempt_count=attempts,
                )

        # 2. Check if we inject a timeout. Half are pre-commit, half are post-commit ACK timeouts!
        inject_timeout = self._should_inject_timeout()
        post_commit_timeout = inject_timeout and (self.rng.random() < 0.65)
        if inject_timeout and not post_commit_timeout:
            raise MCPToolTimeoutError(tool_name, "pre_commit_timeout", latency + 380.0)

        # 3. Commit the mutation atomically in SQLite
        if tool_name == "issue_refund":
            result = self.db.commit_refund(
                ticket_id=arguments["ticket_id"],
                customer_id=arguments["customer_id"],
                order_id=arguments["order_id"],
                amount_usd=float(arguments["amount_usd"]),
                reason=arguments.get("reason", "Approved refund"),
                idempotency_key=idempotency_key,
                request_hash=req_hash,
            )
        elif tool_name == "apply_account_credit":
            result = self.db.commit_credit(
                ticket_id=arguments["ticket_id"],
                customer_id=arguments["customer_id"],
                amount_usd=float(arguments["amount_usd"]),
                reason=arguments.get("reason", "Goodwill credit"),
                idempotency_key=idempotency_key,
                request_hash=req_hash,
            )
        else:
            result = self.db.commit_escalation(
                ticket_id=arguments["ticket_id"],
                customer_id=arguments["customer_id"],
                order_id=arguments.get("order_id"),
                priority=arguments.get("priority", "P2"),
                queue=arguments.get("queue", "tier2-general"),
                summary=arguments.get("summary", "Escalated by agent"),
                idempotency_key=idempotency_key,
                request_hash=req_hash,
            )

        # 4. Simulate post-commit ACK timeout (DB already committed, caller never received HTTP 200!)
        if post_commit_timeout:
            raise MCPToolTimeoutError(tool_name, "post_commit_ack_timeout", latency + 450.0)

        return MCPToolResponse(
            tool_name=tool_name,
            ok=True,
            data={**result, "idempotent_replay": False, "attempt_count": 1},
            latency_ms=latency,
            idempotency_key=idempotency_key,
            idempotent_replay=False,
            attempt_count=1,
        )


__all__ = [
    "MCPToolServer",
    "MCPToolTimeoutError",
    "MCPIdempotencyConflictError",
    "MCPToolResponse",
    "MCP_TOOL_CATALOG",
    "build_idempotency_key",
]
