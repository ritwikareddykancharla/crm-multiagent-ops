"""Idempotent FastMCP Tool Layer with programmatic tool-scope isolation and post-commit drop injection.

Exposes five typed CRM tools registered on a real ``FastMCP`` server:
  Read tools  : ``get_customer``, ``get_order``, ``get_return_policy``
  Write tools : ``issue_refund``, ``escalate_ticket``

Agents never generate raw SQL. ``issue_refund`` enforces deterministic
``idempotency_key = f"{ticket_id}:{order_id}:refund"`` via PostgreSQL/SQLite
``INSERT ... ON CONFLICT (idempotency_key) DO NOTHING``, returning the existing
``refund_id`` with ``status = "already_processed"`` on post-commit retry storms.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

from backend.app.crm_db import CRMDatabase, build_refund_idempotency_key

try:
    from fastmcp import FastMCP
except ImportError:  # pragma: no cover - minimal Lambda runtime fallback
    FastMCP = None  # type: ignore[assignment]


READ_TOOLS: FrozenSet[str] = frozenset({"get_customer", "get_order", "get_return_policy"})
WRITE_TOOLS: FrozenSet[str] = frozenset({"issue_refund", "escalate_ticket"})
ALL_TOOLS: FrozenSet[str] = READ_TOOLS | WRITE_TOOLS

ROLE_ALLOWED_TOOLS: Dict[str, FrozenSet[str]] = {
    "triage": frozenset(),
    "lookup": READ_TOOLS,
    "resolution": WRITE_TOOLS,
    "monolith": ALL_TOOLS,
}


class ToolScopeViolationError(PermissionError):
    """Raised when an agent attempts to invoke a FastMCP tool outside its role allowlist."""


class PostCommitTimeoutError(TimeoutError):
    """Raised when the response for a committed ``issue_refund`` write is dropped in transit."""

    def __init__(self, tool_name: str, ticket_id: str, order_id: str, latency_ms: float) -> None:
        self.tool_name = tool_name
        self.ticket_id = ticket_id
        self.order_id = order_id
        self.phase = "post_commit_response_drop"
        self.latency_ms = latency_ms
        super().__init__(
            f"FastMCP tool '{tool_name}' committed in DB for {ticket_id}/{order_id} "
            f"but response dropped after {latency_ms:.1f}ms (post_commit_response_drop)"
        )


@dataclass
class MCPToolResult:
    tool_name: str
    ok: bool
    data: Dict[str, Any]
    latency_ms: float
    idempotency_key: Optional[str] = None
    idempotent_replay: bool = False
    attempt_count: int = 1


MCP_TOOL_CATALOG: List[Dict[str, Any]] = [
    {
        "name": "get_customer",
        "description": "Retrieve customer profile, loyalty tier (Standard, VIP, Enterprise), LTV, SLA hours, and recent order summaries by customer_id.",
        "scope": "read",
        "allowed_roles": ["lookup"],
        "mutating": False,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "customer_id": {
                    "type": "string",
                    "description": "CRM customer identifier such as CUST-1002.",
                }
            },
            "required": ["customer_id"],
        },
    },
    {
        "name": "get_order",
        "description": "Retrieve full order details by order_id including item_name, category, amount_cents, days_since_delivery, status, and customer_id.",
        "scope": "read",
        "allowed_roles": ["lookup"],
        "mutating": False,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "order_id": {
                    "type": "string",
                    "description": "Order identifier such as ORD-9101.",
                }
            },
            "required": ["order_id"],
        },
    },
    {
        "name": "get_return_policy",
        "description": "Retrieve deterministic return eligibility windows, partial refund percentages, auto-refund cap (cents), and non-returnable category rules for a customer tier and product category.",
        "scope": "read",
        "allowed_roles": ["lookup"],
        "mutating": False,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "tier": {
                    "type": "string",
                    "enum": ["Standard", "VIP", "Enterprise"],
                    "description": "Customer account tier.",
                },
                "category": {
                    "type": "string",
                    "description": "Order product category (electronics, apparel, final_sale, digital_license, enterprise_hw, perishable).",
                },
            },
            "required": ["tier", "category"],
        },
    },
    {
        "name": "issue_refund",
        "description": "Issue an idempotent refund in cents for an eligible order. Computes idempotency_key = '{ticket_id}:{order_id}:refund' and executes INSERT ... ON CONFLICT (idempotency_key) DO NOTHING, returning status='already_processed' on retries.",
        "scope": "write",
        "allowed_roles": ["resolution"],
        "mutating": True,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string", "description": "Support ticket identifier."},
                "order_id": {"type": "string", "description": "Eligible order identifier."},
                "amount_cents": {
                    "type": "integer",
                    "description": "Approved refund amount in integer cents (e.g., 18000 for $180.00).",
                },
                "reason": {
                    "type": "string",
                    "description": "Grounded policy clause and justification for the refund.",
                },
            },
            "required": ["ticket_id", "order_id", "amount_cents", "reason"],
        },
    },
    {
        "name": "escalate_ticket",
        "description": "Escalate an out-of-policy, unverified, over-cap, non-returnable, or chargeback-risk ticket to the appropriate Tier-2 operations queue.",
        "scope": "write",
        "allowed_roles": ["resolution"],
        "mutating": True,
        "idempotent": True,
        "inputSchema": {
            "type": "object",
            "properties": {
                "ticket_id": {"type": "string", "description": "Support ticket identifier."},
                "reason": {
                    "type": "string",
                    "description": "Specific factual reason the ticket cannot be auto-refunded.",
                },
                "policy_clause": {
                    "type": "string",
                    "description": "Policy clause code justifying escalation (e.g. POL-NON-RETURNABLE, POL-AUTO-CAP-EXCEEDED, POL-LEGAL-CHARGEBACK, POL-VERIFY-ORDER, POL-WINDOW-EXPIRED).",
                },
            },
            "required": ["ticket_id", "reason", "policy_clause"],
        },
    },
]


def deterministic_post_commit_drop(
    ticket_id: str,
    order_id: str,
    drop_rate: float,
    seed: int,
) -> bool:
    """Deterministically decide whether the first committed ``issue_refund`` response drops."""
    if drop_rate <= 0.0:
        return False
    if drop_rate >= 1.0:
        return True
    digest = hashlib.sha256(f"{seed}:{ticket_id.strip()}:{order_id.strip()}".encode("utf-8")).digest()
    unit = int.from_bytes(digest[:8], "big") / float(1 << 64)
    return unit < drop_rate


class CRMFastMCPServer:
    """FastMCP-backed CRM tool server with database idempotency and injectable post-commit drops."""

    def __init__(
        self,
        db: CRMDatabase,
        *,
        post_commit_drop_rate: float = 0.0,
        seed: int = 2026,
        idempotent_refunds: bool = True,
    ) -> None:
        self.db = db
        self.post_commit_drop_rate = max(0.0, min(1.0, float(post_commit_drop_rate)))
        self.seed = seed
        self.idempotent_refunds = idempotent_refunds
        self._dropped_once: set[Tuple[str, str]] = set()
        self._lock = threading.Lock()
        self.post_commit_drops_injected = 0
        self.mcp = FastMCP("crm-multiagent-ops") if FastMCP is not None else None
        self._handlers: Dict[str, Callable[..., Dict[str, Any]]] = {}
        self._register_tools()

    def _register_tools(self) -> None:
        def get_customer(customer_id: str) -> Dict[str, Any]:
            """Fetch customer profile, loyalty tier, and order summaries."""
            cust = self.db.get_customer(customer_id.strip())
            if not cust:
                return {"found": False, "error": "customer_not_found", "customer_id": customer_id}
            return {"found": True, **cust}

        def get_order(order_id: str) -> Dict[str, Any]:
            """Fetch order record including category, amount_cents, days_since_delivery, and status."""
            order = self.db.get_order(order_id.strip())
            if not order:
                return {"found": False, "error": "order_not_found", "order_id": order_id}
            return {"found": True, **order}

        def get_return_policy(tier: str, category: str) -> Dict[str, Any]:
            """Fetch deterministic return policy rules for customer tier and product category."""
            return self.db.get_return_policy(tier=tier.strip(), category=category.strip())

        def issue_refund(
            ticket_id: str,
            order_id: str,
            amount_cents: int,
            reason: str,
        ) -> Dict[str, Any]:
            """Issue an idempotent refund protected by UNIQUE(idempotency_key)."""
            clean_tid = ticket_id.strip()
            clean_oid = order_id.strip()
            cents = int(amount_cents)
            if self.idempotent_refunds:
                return self.db.issue_refund(
                    ticket_id=clean_tid,
                    order_id=clean_oid,
                    amount_cents=cents,
                    reason=reason.strip(),
                )
            return self.db.issue_refund_unprotected(
                ticket_id=clean_tid,
                order_id=clean_oid,
                amount_cents=cents,
                reason=reason.strip(),
            )

        def escalate_ticket(
            ticket_id: str,
            reason: str,
            policy_clause: str,
        ) -> Dict[str, Any]:
            """Escalate an out-of-policy or unverified dispute to Tier-2 operations."""
            return self.db.escalate_ticket(
                ticket_id=ticket_id.strip(),
                reason=reason.strip(),
                policy_clause=policy_clause.strip(),
            )

        self._handlers = {
            "get_customer": get_customer,
            "get_order": get_order,
            "get_return_policy": get_return_policy,
            "issue_refund": issue_refund,
            "escalate_ticket": escalate_ticket,
        }

        if self.mcp is not None:
            for fn in self._handlers.values():
                self.mcp.tool()(fn)

    def list_tools(self) -> List[Dict[str, Any]]:
        """Return registered FastMCP tool metadata."""
        if self.mcp is not None:
            try:
                registered = _run_coro_sync(self.mcp.list_tools())
                reg_names = {t.name for t in registered}
                if reg_names == set(ALL_TOOLS):
                    return MCP_TOOL_CATALOG
            except Exception:
                pass
        return MCP_TOOL_CATALOG

    def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> MCPToolResult:
        """Invoke a registered FastMCP tool and return a structured result with wall-clock latency."""
        if tool_name not in self._handlers:
            raise ValueError(f"Unknown FastMCP tool: {tool_name}")

        t0 = time.perf_counter()
        if self.mcp is not None:
            raw_res = _run_coro_sync(self.mcp.call_tool(tool_name, arguments))
            if raw_res.structured_content is not None:
                data = dict(raw_res.structured_content)
            elif raw_res.content:
                data = json.loads(raw_res.content[0].text)
            else:
                data = {}
        else:
            data = self._handlers[tool_name](**arguments)

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        # Transport-layer fault injection: drop response AFTER DB commit on first write!
        if tool_name == "issue_refund" and data.get("status") == "issued":
            clean_tid = str(arguments.get("ticket_id", "")).strip()
            clean_oid = str(arguments.get("order_id", "")).strip()
            key = (clean_tid, clean_oid)
            should_drop = False
            with self._lock:
                if key not in self._dropped_once and deterministic_post_commit_drop(
                    clean_tid, clean_oid, self.post_commit_drop_rate, self.seed
                ):
                    self._dropped_once.add(key)
                    self.post_commit_drops_injected += 1
                    should_drop = True
            if should_drop:
                raise PostCommitTimeoutError(
                    tool_name="issue_refund",
                    ticket_id=clean_tid,
                    order_id=clean_oid,
                    latency_ms=round(latency_ms + 380.0, 2),
                )
        idem_key = data.get("idempotency_key")
        if tool_name == "issue_refund" and self.idempotent_refunds and not idem_key:
            idem_key = build_refund_idempotency_key(
                str(arguments.get("ticket_id", "")),
                str(arguments.get("order_id", "")),
            )
        ok = bool(data.get("found", True)) if tool_name in ("get_customer", "get_order") else True
        return MCPToolResult(
            tool_name=tool_name,
            ok=ok,
            data=data,
            latency_ms=latency_ms,
            idempotency_key=idem_key,
            idempotent_replay=bool(data.get("idempotent_replay", False)),
            attempt_count=int(data.get("attempt_count", 1)),
        )


class ScopedToolExecutor:
    """Enforces programmatic tool-scope isolation per agent role."""

    def __init__(self, server: CRMFastMCPServer, role: str) -> None:
        if role not in ROLE_ALLOWED_TOOLS:
            raise ValueError(f"Unknown agent role: {role}")
        self.server = server
        self.role = role
        self.allowed_tools: FrozenSet[str] = ROLE_ALLOWED_TOOLS[role]

    def bedrock_tool_config(self) -> Optional[Dict[str, Any]]:
        """Build AWS Bedrock Converse ``toolConfig`` strictly filtered to ``self.allowed_tools``."""
        if not self.allowed_tools:
            return None
        tools = []
        for spec in MCP_TOOL_CATALOG:
            if spec["name"] in self.allowed_tools:
                tools.append(
                    {
                        "toolSpec": {
                            "name": spec["name"],
                            "description": spec["description"],
                            "inputSchema": {"json": spec["inputSchema"]},
                        }
                    }
                )
        return {"tools": tools}

    def execute(self, tool_name: str, arguments: Dict[str, Any]) -> MCPToolResult:
        if tool_name not in self.allowed_tools:
            raise ToolScopeViolationError(
                f"Agent role '{self.role}' is forbidden from invoking tool '{tool_name}'. "
                f"Allowed tools: {sorted(self.allowed_tools)}"
            )
        return self.server.call_tool(tool_name, arguments)


def _run_coro_sync(coro: Any) -> Any:
    """Execute an async FastMCP coroutine safely from sync or already-running event-loop threads."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    result_box: List[Any] = []
    err_box: List[BaseException] = []

    def _runner() -> None:
        try:
            result_box.append(asyncio.run(coro))
        except BaseException as exc:  # pragma: no cover
            err_box.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    thread.join()
    if err_box:
        raise err_box[0]
    return result_box[0]


__all__ = [
    "ALL_TOOLS",
    "READ_TOOLS",
    "WRITE_TOOLS",
    "ROLE_ALLOWED_TOOLS",
    "MCP_TOOL_CATALOG",
    "MCPToolResult",
    "CRMFastMCPServer",
    "ScopedToolExecutor",
    "ToolScopeViolationError",
    "PostCommitTimeoutError",
    "deterministic_post_commit_drop",
    "build_refund_idempotency_key",
]
