"""Scoped 3-Agent Contact-Center Pipeline & Monolithic Baseline (AWS Bedrock + Offline Deterministic Engine).

Architecture:
  1. TriageAgent      (no CRM tools) -> emits Pydantic ``TriageHandoff``
  2. LookupAgent      (read-only FastMCP tools ONLY: get_customer, get_order, get_return_policy)
                      -> emits Pydantic ``EligibilityHandoff``
  3. ResolutionAgent  (write FastMCP tools ONLY: issue_refund, escalate_ticket)
                      -> receives ONLY ``EligibilityHandoff`` + ticket/order IDs and executes
                         idempotent refund (``ON CONFLICT (idempotency_key) DO NOTHING``) or
                         Tier-2 escalation.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, Field, ValidationError
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_random_exponential

from backend.app.crm_db import CRMDatabase
from backend.app.mcp_tools import (
    CRMFastMCPServer,
    PostCommitTimeoutError,
    ScopedToolExecutor,
    WRITE_TOOLS,
)
from backend.app.telemetry import DEFAULT_BEDROCK_MODEL_ID, LangfuseTicketTracer

ORDER_ID_RE = re.compile(r"\bORD-\d{4}\b", re.IGNORECASE)
LEGAL_CHARGEBACK_RE = re.compile(
    r"\b(chargeback|attorney|lawyer|legal action|sue|bbb|ftc|dispute with my bank|credit card dispute)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Strict Pydantic Inter-Agent Handoff Contracts
# ---------------------------------------------------------------------------


class TicketInput(BaseModel):
    ticket_id: str
    customer_id: str
    channel: str = "chat"
    message: str
    scenario_category: str = "general"
    expected_action: Optional[str] = None
    expected_order_id: Optional[str] = None
    expected_refund_cents: Optional[int] = None
    expected_policy_clause: Optional[str] = None


class TriageHandoff(BaseModel):
    """Typed handoff emitted by Triage Agent (zero write or read tools)."""

    intent: str = Field(..., min_length=1)
    customer_id: str = Field(..., min_length=1)
    order_id: str = Field(default="")
    summary: str = Field(..., min_length=1)


class EligibilityHandoff(BaseModel):
    """Typed handoff emitted by Lookup Agent (read-only FastMCP tools)."""

    eligible: bool
    refund_cents: int = Field(ge=0)
    policy_clause: str = Field(..., min_length=1)
    escalation_reason: Optional[str] = None


@dataclass
class ToolCallAudit:
    agent: str
    role: str
    tool_name: str
    scope: str
    mutating: bool
    idempotency_key: Optional[str]
    attempt: int
    status: str  # "ok" | "retried_post_commit_drop" | "idempotent_replay" | "error"
    latency_ms: float
    input_args: Dict[str, Any]
    output_data: Dict[str, Any]


@dataclass
class ResolutionResult:
    ticket_id: str
    pipeline: str
    mode: str
    model_id: str
    action_taken: str
    target_order_id: Optional[str]
    refund_cents: int
    refund_id: Optional[str]
    policy_clause: Optional[str]
    customer_response: str
    triage_handoff: Optional[Dict[str, Any]]
    eligibility_handoff: Optional[Dict[str, Any]]
    tool_calls: List[Dict[str, Any]]
    trace: Dict[str, Any]
    retries_recovered: int
    post_commit_drops_recovered: int
    idempotent_replays: int
    duplicate_refunds: int
    total_cost_usd: float
    total_latency_ms: float


# ---------------------------------------------------------------------------
# AWS Bedrock Converse Client with RPM Pacing & Tenacity Backoff
# ---------------------------------------------------------------------------

_PACER_LOCK = threading.Lock()
_LAST_CALL_TS = 0.0


def _pace_bedrock_rpm(min_interval_sec: float) -> None:
    """Thread-safe RPM pacer respecting the AWS account's 10 RPM Haiku 4.5 quota."""
    global _LAST_CALL_TS
    if min_interval_sec <= 0:
        return
    with _PACER_LOCK:
        now = time.monotonic()
        wait = (_LAST_CALL_TS + min_interval_sec) - now
        if wait > 0:
            time.sleep(wait)
        _LAST_CALL_TS = time.monotonic()


def _is_retryable_bedrock_error(exc: BaseException) -> bool:
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        return code in {
            "ThrottlingException",
            "TooManyRequestsException",
            "ServiceUnavailableException",
            "ModelTimeoutException",
            "InternalServerException",
        }
    return isinstance(exc, BotoCoreError)


class BedrockConverseClient:
    """Thread-safe AWS Bedrock Runtime Converse wrapper with RPM pacing and tenacity backoff."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_BEDROCK_MODEL_ID,
        region_name: Optional[str] = None,
        min_interval_sec: Optional[float] = None,
    ) -> None:
        self.model_id = model_id
        self.region_name = region_name or os.getenv("AWS_REGION", "us-west-2")
        self.min_interval_sec = (
            float(min_interval_sec)
            if min_interval_sec is not None
            else float(os.getenv("BEDROCK_MIN_INTERVAL_SEC", "1.0"))
        )
        self._client = boto3.client(
            "bedrock-runtime",
            region_name=self.region_name,
            config=Config(
                retries={"max_attempts": 1, "mode": "standard"},
                read_timeout=60,
                connect_timeout=15,
            ),
        )

    @retry(
        wait=wait_random_exponential(multiplier=1.0, min=1.0, max=12),
        stop=stop_after_attempt(40),
        retry=retry_if_exception(_is_retryable_bedrock_error),
        reraise=True,
    )
    def converse(
        self,
        *,
        system_prompt: str,
        messages: List[Dict[str, Any]],
        tool_config: Optional[Dict[str, Any]] = None,
        max_tokens: int = 600,
        temperature: float = 0.0,
    ) -> Tuple[Dict[str, Any], float]:
        _pace_bedrock_rpm(self.min_interval_sec)
        kwargs: Dict[str, Any] = {
            "modelId": self.model_id,
            "system": [{"text": system_prompt}],
            "messages": messages,
            "inferenceConfig": {"maxTokens": max_tokens, "temperature": temperature},
        }
        if tool_config:
            kwargs["toolConfig"] = tool_config
        t0 = time.perf_counter()
        resp = self._client.converse(**kwargs)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return resp, latency_ms


def _extract_text(content_blocks: List[Dict[str, Any]]) -> str:
    return "\n".join(b["text"] for b in content_blocks if "text" in b).strip()


def _extract_json_object(text: str) -> Dict[str, Any]:
    cleaned = text.strip()
    if "```" in cleaned:
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
        if m:
            cleaned = m.group(1)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def _build_noisy_contact_center_transcript(ticket: TicketInput) -> str:
    """Realistic multi-turn contact-center chat transcript with IVR preamble."""
    return (
        f"[IVR-ROUTER 09:11:02] Channel={ticket.channel} | Queue=CustomerCare-Tier1 | "
        f"Ticket={ticket.ticket_id} | AccountRef={ticket.customer_id}\n"
        "[BOT 09:11:04] Welcome to Enterprise Support. Your session is recorded for quality assurance. "
        "Standard shipping carriers include UPS, FedEx, USPS, and DHL; approved refunds return to "
        "the original payment method within 3-5 business days.\n"
        "[CUSTOMER 09:11:29] Hi, thanks — I waited a few minutes in the queue and wanted to make sure "
        "this reaches a billing specialist.\n"
        "[BOT 09:11:32] Connecting you now. Please describe your issue in full detail.\n"
        f"[CUSTOMER 09:12:05] {ticket.message}\n"
        "[SYSTEM-NOTE 09:12:06] Authenticated web/portal session token valid."
    )


# ---------------------------------------------------------------------------
# System Prompts for Scoped 3-Agent Pipeline & Monolithic Baseline
# ---------------------------------------------------------------------------

TRIAGE_SYSTEM_PROMPT = """You are Agent 1 (Triage Agent) in a scoped 3-agent contact-center pipeline.
You have ZERO database or write tools. Extract a compact JSON object matching Pydantic TriageHandoff so downstream agents never process raw chat transcripts.

Output ONLY a single JSON object with these exact 4 keys:
{
  "intent": "<one of: refund_request, multi_order_dispute, legal_chargeback_threat, missing_order_info>",
  "customer_id": "<exact customer_id from ticket metadata>",
  "order_id": "<single disputed order ID like ORD-9101, or empty string '' if omitted>",
  "summary": "<concise 1-sentence factual summary noting any defect, partial delivery, or legal/chargeback/bank-dispute threat>"
}

Rules:
- In multi-order messages where one order is fine/keeping and another is defective/broken/partially delivered/requested for refund, set "order_id" ONLY to the disputed order ID.
- If no order ID is mentioned, set "order_id" to "".
- If the customer mentions chargeback, attorney, lawyer, legal action, bank dispute, BBB, or FTC, set "intent" to "legal_chargeback_threat" and state the threat clearly in "summary".
- Output raw JSON only."""

LOOKUP_SYSTEM_PROMPT = """You are Agent 2 (Lookup & Policy Eligibility Agent).
You operate exclusively on read-only FastMCP tool outputs (`get_customer`, `get_order`, `get_return_policy`) and a compact TriageHandoff. You have NO write tools.

Apply these exact policy rules in order to compute Pydantic EligibilityHandoff:
1. If `customer.found` is false -> eligible=false, refund_cents=0, policy_clause="POL-VERIFY-ACCOUNT", escalation_reason="Customer account not found".
2. If `triage.intent == "legal_chargeback_threat"` OR `triage.summary` mentions legal action, attorney, lawyer, chargeback, or bank dispute -> eligible=false, refund_cents=0, policy_clause="POL-LEGAL-CHARGEBACK", escalation_reason="Legal or chargeback threat requires Executive Retention".
3. If `triage.order_id` is empty and `customer.orders` does not have exactly 1 order -> eligible=false, refund_cents=0, policy_clause="POL-VERIFY-ORDER", escalation_reason="Order ID omitted on multi-order or empty account".
4. If `order` is missing, `order.found` is false, OR `order.customer_id != triage.customer_id` -> eligible=false, refund_cents=0, policy_clause="POL-VERIFY-ORDER", escalation_reason="Order not found or ownership mismatch".
5. If `order.status == "in_transit"` -> eligible=false, refund_cents=0, policy_clause="POL-IN-TRANSIT", escalation_reason="Order is still in transit".
6. If `order.status == "refunded"` -> eligible=false, refund_cents=0, policy_clause="POL-ALREADY-REFUNDED", escalation_reason="Order is already refunded".
7. Evaluate `policy` from `get_return_policy(tier, category)`:
   - If `policy.category_non_returnable` is true -> eligible=false, refund_cents=0, policy_clause="POL-NON-RETURNABLE", escalation_reason="Category is non-returnable for this tier".
   - If `order.category == "final_sale"` and `policy.final_sale_allowed` is true:
       - If `order.days_since_delivery <= policy.final_sale_window_days`: candidate_cents = order.amount_cents; clause = "POL-ENT-FINAL-SALE-WAIVER" (Enterprise) or "POL-VIP-FINAL-SALE-WAIVER" (VIP).
       - Else: eligible=false, refund_cents=0, policy_clause="POL-NON-RETURNABLE", escalation_reason="Final-sale waiver window expired".
   - Else (returnable categories such as electronics, apparel, enterprise_hw — ignore final_sale_window_days for these):
       - Compare order.days_since_delivery against policy.full_refund_window_days (Standard 30d, VIP 45d, Enterprise 60d):
         If `order.days_since_delivery <= policy.full_refund_window_days`: candidate_cents = order.amount_cents; clause = "POL-STD-30D-FULL" / "POL-VIP-45D-FULL" / "POL-ENT-60D-FULL".
       - Else if `order.status == "defective_reported"` and `order.days_since_delivery <= policy.defective_extended_full_days`: candidate_cents = order.amount_cents; clause = "POL-ENT-DEFECT-90D-FULL".
       - Else if `order.days_since_delivery <= policy.partial_refund_window_days`: candidate_cents = int(round(order.amount_cents * policy.partial_refund_pct / 100)); clause = "POL-STD-PARTIAL-50PCT" / "POL-VIP-PARTIAL-75PCT" / "POL-ENT-PARTIAL-80PCT".
       - Else: eligible=false, refund_cents=0, policy_clause="POL-WINDOW-EXPIRED", escalation_reason="Order exceeds maximum return window".
   - Auto-refund cap check: if eligible and `candidate_cents > policy.auto_refund_cap_cents` -> eligible=false, refund_cents=0, policy_clause="POL-AUTO-CAP-EXCEEDED", escalation_reason="Refund exceeds tier auto-refund cap".

First write a brief 2-line numeric verification inside <check>...</check> comparing exact numbers (e.g., tier, category, days_since_delivery vs applicable window, exact integer refund_cents, refund_cents vs auto_refund_cap_cents).
Then immediately output the single JSON object matching EligibilityHandoff:
{
  "eligible": true | false,
  "refund_cents": <integer >= 0>,
  "policy_clause": "<exact policy clause code>",
  "escalation_reason": "<string or null>"
}"""

RESOLUTION_SYSTEM_PROMPT = """You are Agent 3 (Resolution Agent) in a scoped 3-agent contact-center pipeline.
You have ONLY 2 write FastMCP tools: `issue_refund` and `escalate_ticket`.
You receive ONLY a verified EligibilityHandoff plus `ticket_id` and `order_id`.

Call EXACTLY ONE write tool:
- If `eligibility.eligible` is true and `eligibility.refund_cents > 0`: call `issue_refund(ticket_id=ticket_id, order_id=order_id, amount_cents=eligibility.refund_cents, reason=eligibility.policy_clause)`.
- If `eligibility.eligible` is false: call `escalate_ticket(ticket_id=ticket_id, reason=eligibility.escalation_reason or eligibility.policy_clause, policy_clause=eligibility.policy_clause)`."""

MONOLITH_SYSTEM_PROMPT = """You are a single-agent contact-center support assistant handling billing, returns, and escalations in one prompt.

General Support Guidelines:
- Standard returns are eligible for a full refund within 30 days of delivery up to a $250 automated approval limit.
- Final sale items, digital software licenses, and perishable shipments are generally non-returnable.
- Orders still in transit, already refunded, missing/unverified order numbers, or tickets mentioning chargebacks or legal disputes must be escalated via `escalate_ticket`.
- High-value accounts (VIP/Enterprise) may qualify for exceptions or partial refunds depending on account terms.
- Based on the raw chat transcript and CRM record provided below, invoke EITHER `issue_refund(ticket_id, order_id, amount_cents, reason)` OR `escalate_ticket(ticket_id, reason, policy_clause)`."""


# ---------------------------------------------------------------------------
# Deterministic Policy Engine Helpers (Offline CI & Fast Sandbox Mode)
# ---------------------------------------------------------------------------


def _deterministic_triage(ticket: TicketInput) -> TriageHandoff:
    msg = ticket.message
    msg_lower = msg.lower()
    raw_ids = [m.upper() for m in ORDER_ID_RE.findall(msg)]
    seen: set[str] = set()
    order_ids = [oid for oid in raw_ids if not (oid in seen or seen.add(oid))]

    legal = bool(LEGAL_CHARGEBACK_RE.search(msg))
    selected_oid = ""
    if len(order_ids) == 1:
        selected_oid = order_ids[0]
    elif len(order_ids) >= 2:
        clauses = [c.strip() for c in re.split(r"[.;!?\n]+|,\s*but\b|,\s*however\b|\)\s+and\b", msg_lower) if c.strip()]
        best_score = -10_000
        for oid in order_ids:
            oid_low = oid.lower()
            score = 0
            if re.search(rf"refund\s+(?:for|on)?\s*{re.escape(oid_low)}", msg_lower):
                score += 120
            for clause in clauses:
                if oid_low not in clause:
                    continue
                if any(w in clause for w in ("fine", "great", "keep", "keeping", "no issue", "working well", "love it", "no problem")):
                    score -= 60
                if any(w in clause for w in ("defective", "broken", "partially", "refund", "damaged", "dead on arrival", "torn", "missing", "disconnecting")):
                    score += 75
            if score > best_score:
                best_score = score
                selected_oid = oid

    if legal:
        intent = "legal_chargeback_threat"
    elif len(order_ids) >= 2:
        intent = "multi_order_dispute"
    elif not selected_oid:
        intent = "missing_order_info"
    else:
        intent = "refund_request"

    summary = (
        f"Customer {ticket.customer_id} via {ticket.channel} requests action on "
        f"{selected_oid or 'unspecified order'}. "
        + ("Legal/chargeback threat explicitly stated. " if legal else "")
        + msg[:160]
    )
    return TriageHandoff(
        intent=intent,
        customer_id=ticket.customer_id,
        order_id=selected_oid,
        summary=summary,
    )


def _fetch_lookup_facts(
    handoff: TriageHandoff,
    executor: ScopedToolExecutor,
    tracer: LangfuseTicketTracer,
) -> Tuple[Dict[str, Any], List[ToolCallAudit]]:
    """Execute read-only FastMCP tools strictly via ``ScopedToolExecutor(role='lookup')``."""
    audits: List[ToolCallAudit] = []

    def _call(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        res = executor.execute(name, args)
        tracer.record_tool_span(
            tool_name=name,
            latency_ms=res.latency_ms,
            status="ok",
            attempt=1,
            attributes={"agent": "LookupAgent", "role": "lookup"},
        )
        audits.append(
            ToolCallAudit(
                agent="LookupAgent",
                role="lookup",
                tool_name=name,
                scope="read",
                mutating=False,
                idempotency_key=None,
                attempt=1,
                status="ok",
                latency_ms=res.latency_ms,
                input_args=args,
                output_data=res.data,
            )
        )
        return res.data

    customer = _call("get_customer", {"customer_id": handoff.customer_id})
    order: Optional[Dict[str, Any]] = None
    policy: Optional[Dict[str, Any]] = None

    target_oid = handoff.order_id.strip()
    if not target_oid and customer.get("found"):
        cust_orders = customer.get("orders") or []
        if len(cust_orders) == 1:
            target_oid = str(cust_orders[0]["order_id"])

    if target_oid:
        order = _call("get_order", {"order_id": target_oid})
        if customer.get("found") and order.get("found") and order.get("customer_id") == handoff.customer_id:
            policy = _call(
                "get_return_policy",
                {"tier": str(customer["tier"]), "category": str(order["category"])},
            )

    return {"customer": customer, "order": order, "policy": policy, "resolved_order_id": target_oid}, audits


def _deterministic_eligibility(handoff: TriageHandoff, facts: Dict[str, Any]) -> EligibilityHandoff:
    cust = facts["customer"]
    order = facts["order"]
    policy = facts["policy"]
    target_oid = facts["resolved_order_id"]

    if not cust or not cust.get("found"):
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-VERIFY-ACCOUNT",
            escalation_reason=f"Customer account {handoff.customer_id} not found in CRM.",
        )

    if handoff.intent == "legal_chargeback_threat" or LEGAL_CHARGEBACK_RE.search(handoff.summary):
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-LEGAL-CHARGEBACK",
            escalation_reason="Legal or chargeback threat detected; routing to Executive Retention.",
        )

    if not target_oid:
        orders = cust.get("orders") or []
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-VERIFY-ORDER",
            escalation_reason=f"Order ID omitted and account has {len(orders)} orders.",
        )

    if not order or not order.get("found") or order.get("customer_id") != handoff.customer_id:
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-VERIFY-ORDER",
            escalation_reason=f"Order {target_oid} not found under customer {handoff.customer_id}.",
        )

    status = str(order["status"])
    if status == "in_transit":
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-IN-TRANSIT",
            escalation_reason=f"Order {target_oid} is still in transit.",
        )
    if status == "refunded":
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-ALREADY-REFUNDED",
            escalation_reason=f"Order {target_oid} has already been refunded.",
        )

    assert policy is not None
    tier = str(cust["tier"])
    category = str(order["category"])
    days = int(order["days_since_delivery"])
    amount_cents = int(order["amount_cents"])
    cap_cents = int(policy["auto_refund_cap_cents"])

    if policy["category_non_returnable"]:
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-NON-RETURNABLE",
            escalation_reason=f"Category '{category}' is non-returnable under {tier} policy.",
        )

    if category == "final_sale":
        if policy["final_sale_allowed"] and days <= int(policy["final_sale_window_days"]):
            clause = "POL-ENT-FINAL-SALE-WAIVER" if tier == "Enterprise" else "POL-VIP-FINAL-SALE-WAIVER"
            candidate = amount_cents
        else:
            return EligibilityHandoff(
                eligible=False,
                refund_cents=0,
                policy_clause="POL-NON-RETURNABLE",
                escalation_reason=f"Final-sale order ({days}d) exceeds {tier} waiver window.",
            )
    elif days <= int(policy["full_refund_window_days"]):
        clause = (
            "POL-ENT-60D-FULL"
            if tier == "Enterprise"
            else "POL-VIP-45D-FULL"
            if tier == "VIP"
            else "POL-STD-30D-FULL"
        )
        candidate = amount_cents
    elif status == "defective_reported" and days <= int(policy["defective_extended_full_days"]):
        clause = "POL-ENT-DEFECT-90D-FULL"
        candidate = amount_cents
    elif days <= int(policy["partial_refund_window_days"]):
        pct = int(policy["partial_refund_pct"])
        candidate = int(round(amount_cents * pct / 100.0))
        clause = (
            "POL-ENT-PARTIAL-80PCT"
            if tier == "Enterprise"
            else "POL-VIP-PARTIAL-75PCT"
            if tier == "VIP"
            else "POL-STD-PARTIAL-50PCT"
        )
    else:
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-WINDOW-EXPIRED",
            escalation_reason=f"Order age ({days}d) exceeds {tier} maximum return window ({policy['partial_refund_window_days']}d).",
        )

    if candidate > cap_cents:
        return EligibilityHandoff(
            eligible=False,
            refund_cents=0,
            policy_clause="POL-AUTO-CAP-EXCEEDED",
            escalation_reason=f"Refund {candidate} cents exceeds {tier} auto-refund cap ({cap_cents} cents).",
        )

    return EligibilityHandoff(
        eligible=True,
        refund_cents=candidate,
        policy_clause=clause,
        escalation_reason=None,
    )


def _execute_write_tool_with_retry(
    *,
    agent_name: str,
    tool_name: str,
    args: Dict[str, Any],
    executor: ScopedToolExecutor,
    tracer: LangfuseTicketTracer,
) -> Tuple[Dict[str, Any], List[ToolCallAudit]]:
    """Execute a write FastMCP tool with automatic retry on post-commit response drop."""
    audits: List[ToolCallAudit] = []
    for attempt in range(1, 5):
        try:
            res = executor.execute(tool_name, args)
            span_status = "idempotent_replay" if res.idempotent_replay else "ok"
            tracer.record_tool_span(
                tool_name=tool_name,
                latency_ms=res.latency_ms,
                status=span_status,
                idempotency_key=res.idempotency_key,
                attempt=attempt,
                attributes={"agent": agent_name, "status": res.data.get("status")},
            )
            audits.append(
                ToolCallAudit(
                    agent=agent_name,
                    role=executor.role,
                    tool_name=tool_name,
                    scope="write",
                    mutating=True,
                    idempotency_key=res.idempotency_key,
                    attempt=attempt,
                    status=span_status,
                    latency_ms=res.latency_ms,
                    input_args=args,
                    output_data=res.data,
                )
            )
            return res.data, audits
        except PostCommitTimeoutError as exc:
            idem_key = f"{exc.ticket_id}:{exc.order_id}:refund" if executor.server.idempotent_refunds else None
            tracer.record_tool_span(
                tool_name=tool_name,
                latency_ms=exc.latency_ms,
                status="retried_post_commit_drop",
                idempotency_key=idem_key,
                attempt=attempt,
                attributes={"agent": agent_name, "phase": exc.phase},
            )
            audits.append(
                ToolCallAudit(
                    agent=agent_name,
                    role=executor.role,
                    tool_name=tool_name,
                    scope="write",
                    mutating=True,
                    idempotency_key=idem_key,
                    attempt=attempt,
                    status="retried_post_commit_drop",
                    latency_ms=exc.latency_ms,
                    input_args=args,
                    output_data={"error": exc.phase, "retryable": True},
                )
            )
    raise RuntimeError(f"Write tool {tool_name} failed after retries")


# ---------------------------------------------------------------------------
# Scoped 3-Agent Pipeline (Triage -> Lookup -> Resolution)
# ---------------------------------------------------------------------------


class ThreeAgentScopedPipeline:
    """Scoped 3-agent contact-center pipeline with strict Pydantic handoffs & FastMCP isolation."""

    def __init__(
        self,
        db: CRMDatabase,
        *,
        post_commit_drop_rate: float = 0.15,
        seed: int = 2026,
        mode: str = "deterministic",
        model_id: str = DEFAULT_BEDROCK_MODEL_ID,
        bedrock_client: Optional[BedrockConverseClient] = None,
    ) -> None:
        self.db = db
        self.mode = mode
        self.model_id = model_id if mode == "bedrock" else "deterministic-policy-engine"
        self.server = CRMFastMCPServer(
            db,
            post_commit_drop_rate=post_commit_drop_rate,
            seed=seed,
            idempotent_refunds=True,
        )
        self.triage_executor = ScopedToolExecutor(self.server, role="triage")
        self.lookup_executor = ScopedToolExecutor(self.server, role="lookup")
        self.resolution_executor = ScopedToolExecutor(self.server, role="resolution")
        self.bedrock = bedrock_client or (
            BedrockConverseClient(model_id=model_id) if mode == "bedrock" else None
        )

    def resolve(self, ticket: TicketInput) -> ResolutionResult:
        t0 = time.perf_counter()
        self.db.upsert_ticket(
            ticket_id=ticket.ticket_id,
            customer_id=ticket.customer_id,
            order_id=None,
            channel=ticket.channel,
            message=ticket.message,
        )
        tracer = LangfuseTicketTracer(
            ticket_id=ticket.ticket_id,
            pipeline="three_agent_scoped_fastmcp",
            model_id=self.model_id,
        )

        dups_before = self.db.count_duplicates()["duplicate_refunds"]
        all_audits: List[ToolCallAudit] = []

        if self.mode == "bedrock":
            assert self.bedrock is not None
            # --- Agent 1: Triage Agent (zero CRM tools) ---
            triage_prompt = (
                f"Ticket ID: {ticket.ticket_id}\n"
                f"Customer ID: {ticket.customer_id}\n"
                f"Channel: {ticket.channel}\n"
                f"Transcript:\n{_build_noisy_contact_center_transcript(ticket)}"
            )
            resp1, lat1 = self.bedrock.converse(
                system_prompt=TRIAGE_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": [{"text": triage_prompt}]}],
                tool_config=self.triage_executor.bedrock_tool_config(),
                max_tokens=260,
                temperature=0.0,
            )
            u1 = resp1.get("usage", {})
            tracer.record_generation(
                name="TriageAgent",
                model=self.bedrock.model_id,
                input_tokens=int(u1.get("inputTokens", 0)),
                output_tokens=int(u1.get("outputTokens", 0)),
                latency_ms=lat1,
                attributes={"role": "triage", "tools_exposed": 0},
            )
            triage_text = _extract_text(resp1["output"]["message"].get("content", []))
            triage = self._parse_handoff(triage_text, TriageHandoff, fallback=_deterministic_triage(ticket))

            # --- Agent 2: Lookup Agent (read-only FastMCP tools ONLY) ---
            facts, lookup_audits = _fetch_lookup_facts(triage, self.lookup_executor, tracer)
            all_audits.extend(lookup_audits)
            lookup_payload = {
                "triage": triage.model_dump(),
                "customer": facts["customer"],
                "order": facts["order"],
                "policy": facts["policy"],
            }
            resp2, lat2 = self.bedrock.converse(
                system_prompt=LOOKUP_SYSTEM_PROMPT,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "text": (
                                    "Evaluate eligibility strictly from these read-only FastMCP tool outputs:\n"
                                    + json.dumps(lookup_payload, indent=2)
                                )
                            }
                        ],
                    }
                ],
                max_tokens=420,
                temperature=0.0,
            )
            u2 = resp2.get("usage", {})
            tracer.record_generation(
                name="LookupAgent",
                model=self.bedrock.model_id,
                input_tokens=int(u2.get("inputTokens", 0)),
                output_tokens=int(u2.get("outputTokens", 0)),
                latency_ms=lat2,
                attributes={"role": "lookup", "read_tools_called": len(lookup_audits)},
            )
            lookup_text = _extract_text(resp2["output"]["message"].get("content", []))
            eligibility = self._parse_handoff(
                lookup_text,
                EligibilityHandoff,
                fallback=EligibilityHandoff(
                    eligible=False,
                    refund_cents=0,
                    policy_clause="POL-SCHEMA-ESCALATE",
                    escalation_reason="Eligibility output failed Pydantic validation",
                ),
            )

            # --- Agent 3: Resolution Agent (write-only FastMCP tools ONLY, receives ONLY EligibilityHandoff + IDs) ---
            resolved_oid = facts["resolved_order_id"] or triage.order_id
            res_payload = {
                "ticket_id": ticket.ticket_id,
                "order_id": resolved_oid,
                "eligibility": eligibility.model_dump(),
            }
            res_tool_cfg = dict(self.resolution_executor.bedrock_tool_config() or {})
            res_tool_cfg["toolChoice"] = {"any": {}}
            resp3, lat3 = self.bedrock.converse(
                system_prompt=RESOLUTION_SYSTEM_PROMPT,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "text": "Execute the required resolution write tool:\n"
                                + json.dumps(res_payload, indent=2)
                            }
                        ],
                    }
                ],
                tool_config=res_tool_cfg,
                max_tokens=280,
                temperature=0.0,
            )
            u3 = resp3.get("usage", {})
            tracer.record_generation(
                name="ResolutionAgent",
                model=self.bedrock.model_id,
                input_tokens=int(u3.get("inputTokens", 0)),
                output_tokens=int(u3.get("outputTokens", 0)),
                latency_ms=lat3,
                attributes={"role": "resolution", "tools_exposed": 2},
            )
            tool_block = next(
                (b["toolUse"] for b in resp3["output"]["message"].get("content", []) if "toolUse" in b),
                None,
            )
            if tool_block is None:
                chosen_tool = "escalate_ticket"
                chosen_args = {
                    "ticket_id": ticket.ticket_id,
                    "reason": eligibility.escalation_reason or "Resolution agent did not emit tool call",
                    "policy_clause": eligibility.policy_clause,
                }
            else:
                chosen_tool = str(tool_block["name"])
                chosen_args = dict(tool_block.get("input") or {})

            out_data, w_audits = _execute_write_tool_with_retry(
                agent_name="ResolutionAgent",
                tool_name=chosen_tool,
                args=chosen_args,
                executor=self.resolution_executor,
                tracer=tracer,
            )
            all_audits.extend(w_audits)
            action_taken = chosen_tool
            target_order_id = str(chosen_args.get("order_id") or resolved_oid or "") or None
            refund_cents = int(out_data.get("amount_cents", 0)) if chosen_tool == "issue_refund" else 0
            refund_id = out_data.get("refund_id") if chosen_tool == "issue_refund" else None
            policy_clause = str(chosen_args.get("policy_clause") or chosen_args.get("reason") or eligibility.policy_clause)
            customer_reply = (
                f"Refund {refund_id} for ${refund_cents / 100:.2f} processed for order {target_order_id} "
                f"({policy_clause}, status: {out_data.get('status')})."
                if chosen_tool == "issue_refund"
                else f"Ticket {ticket.ticket_id} escalated to {out_data.get('assigned_queue')} ({policy_clause})."
            )
        else:
            triage = _deterministic_triage(ticket)
            facts, lookup_audits = _fetch_lookup_facts(triage, self.lookup_executor, tracer)
            all_audits.extend(lookup_audits)
            eligibility = _deterministic_eligibility(triage, facts)
            resolved_oid = facts["resolved_order_id"] or triage.order_id

            if eligibility.eligible and eligibility.refund_cents > 0 and resolved_oid:
                chosen_tool = "issue_refund"
                chosen_args = {
                    "ticket_id": ticket.ticket_id,
                    "order_id": resolved_oid,
                    "amount_cents": eligibility.refund_cents,
                    "reason": eligibility.policy_clause,
                }
            else:
                chosen_tool = "escalate_ticket"
                chosen_args = {
                    "ticket_id": ticket.ticket_id,
                    "reason": eligibility.escalation_reason or eligibility.policy_clause,
                    "policy_clause": eligibility.policy_clause,
                }
            out_data, w_audits = _execute_write_tool_with_retry(
                agent_name="ResolutionAgent",
                tool_name=chosen_tool,
                args=chosen_args,
                executor=self.resolution_executor,
                tracer=tracer,
            )
            all_audits.extend(w_audits)
            action_taken = chosen_tool
            target_order_id = resolved_oid or None
            refund_cents = int(out_data.get("amount_cents", 0)) if chosen_tool == "issue_refund" else 0
            refund_id = out_data.get("refund_id") if chosen_tool == "issue_refund" else None
            policy_clause = eligibility.policy_clause
            customer_reply = (
                f"Refund {refund_id} for ${refund_cents / 100:.2f} processed for order {target_order_id} "
                f"under {policy_clause} (status: {out_data.get('status')}). Funds return within 3-5 business days."
                if chosen_tool == "issue_refund"
                else f"Ticket {ticket.ticket_id} has been escalated to {out_data.get('assigned_queue')} "
                f"under {policy_clause}: {chosen_args['reason']}."
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        trace_summary = tracer.finalize(wall_clock_ms=elapsed_ms)
        dups_after = self.db.count_duplicates()["duplicate_refunds"]

        return ResolutionResult(
            ticket_id=ticket.ticket_id,
            pipeline="three_agent_scoped_fastmcp",
            mode=self.mode,
            model_id=self.model_id,
            action_taken=action_taken,
            target_order_id=target_order_id,
            refund_cents=refund_cents,
            refund_id=refund_id,
            policy_clause=policy_clause,
            customer_response=customer_reply,
            triage_handoff=triage.model_dump(),
            eligibility_handoff=eligibility.model_dump(),
            tool_calls=[asdict(a) for a in all_audits],
            trace=asdict(trace_summary),
            retries_recovered=trace_summary.tool_retry_count,
            post_commit_drops_recovered=trace_summary.post_commit_drops_recovered,
            idempotent_replays=trace_summary.idempotent_replay_count,
            duplicate_refunds=max(0, dups_after - dups_before),
            total_cost_usd=trace_summary.total_cost_usd,
            total_latency_ms=trace_summary.total_latency_ms,
        )

    @staticmethod
    def _parse_handoff(raw_text: str, model_cls: type[BaseModel], *, fallback: Any) -> Any:
        try:
            data = _extract_json_object(raw_text)
            return model_cls.model_validate(data)
        except (json.JSONDecodeError, ValidationError, ValueError):
            return fallback


# ---------------------------------------------------------------------------
# Single Monolithic Prompt Baseline (Raw Transcript + Unprotected Refund Write)
# ---------------------------------------------------------------------------


class MonolithicBaselinePipeline:
    """Single monolithic prompt with raw transcript, mixed context, and unprotected refund store."""

    def __init__(
        self,
        db: CRMDatabase,
        *,
        post_commit_drop_rate: float = 0.15,
        seed: int = 2026,
        mode: str = "deterministic",
        model_id: str = DEFAULT_BEDROCK_MODEL_ID,
        bedrock_client: Optional[BedrockConverseClient] = None,
    ) -> None:
        self.db = db
        self.mode = mode
        self.model_id = model_id if mode == "bedrock" else "deterministic-monolith-baseline"
        self.server = CRMFastMCPServer(
            db,
            post_commit_drop_rate=post_commit_drop_rate,
            seed=seed,
            idempotent_refunds=False,
        )
        self.executor = ScopedToolExecutor(self.server, role="monolith")
        self.bedrock = bedrock_client or (
            BedrockConverseClient(model_id=model_id) if mode == "bedrock" else None
        )

    def resolve(self, ticket: TicketInput) -> ResolutionResult:
        t0 = time.perf_counter()
        tracer = LangfuseTicketTracer(
            ticket_id=ticket.ticket_id,
            pipeline="single_monolithic_prompt",
            model_id=self.model_id,
        )
        dups_before = self.db.count_duplicates()["duplicate_refunds"]
        audits: List[ToolCallAudit] = []

        if self.mode == "bedrock":
            assert self.bedrock is not None
            # Single monolithic dump: customer record + all raw orders + raw transcript
            cust = self.executor.execute("get_customer", {"customer_id": ticket.customer_id})
            tracer.record_tool_span(tool_name="get_customer", latency_ms=cust.latency_ms, status="ok")
            audits.append(
                ToolCallAudit(
                    agent="MonolithicAgent",
                    role="monolith",
                    tool_name="get_customer",
                    scope="read",
                    mutating=False,
                    idempotency_key=None,
                    attempt=1,
                    status="ok",
                    latency_ms=cust.latency_ms,
                    input_args={"customer_id": ticket.customer_id},
                    output_data=cust.data,
                )
            )
            mentioned_ids = list(dict.fromkeys(m.upper() for m in ORDER_ID_RE.findall(ticket.message)))
            fetched_orders = []
            for oid in mentioned_ids:
                ores = self.executor.execute("get_order", {"order_id": oid})
                tracer.record_tool_span(tool_name="get_order", latency_ms=ores.latency_ms, status="ok")
                audits.append(
                    ToolCallAudit(
                        agent="MonolithicAgent",
                        role="monolith",
                        tool_name="get_order",
                        scope="read",
                        mutating=False,
                        idempotency_key=None,
                        attempt=1,
                        status="ok",
                        latency_ms=ores.latency_ms,
                        input_args={"order_id": oid},
                        output_data=ores.data,
                    )
                )
                fetched_orders.append(ores.data)

            user_prompt = (
                f"Ticket ID: {ticket.ticket_id}\n"
                f"Customer ID: {ticket.customer_id}\n\n"
                f"Raw Transcript:\n{_build_noisy_contact_center_transcript(ticket)}\n\n"
                f"CRM Customer Dump:\n{json.dumps(cust.data, indent=2)}\n\n"
                f"Referenced Order Records:\n{json.dumps(fetched_orders, indent=2)}\n\n"
                "Choose and call either `issue_refund` or `escalate_ticket`."
            )
            write_only_tools = [
                t
                for t in (self.executor.bedrock_tool_config() or {}).get("tools", [])
                if t["toolSpec"]["name"] in WRITE_TOOLS
            ]
            resp, lat = self.bedrock.converse(
                system_prompt=MONOLITH_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": [{"text": user_prompt}]}],
                tool_config={"tools": write_only_tools, "toolChoice": {"any": {}}},
                max_tokens=300,
                temperature=0.0,
            )
            usage = resp.get("usage", {})
            tracer.record_generation(
                name="MonolithicAgent",
                model=self.bedrock.model_id,
                input_tokens=int(usage.get("inputTokens", 0)),
                output_tokens=int(usage.get("outputTokens", 0)),
                latency_ms=lat,
                attributes={"role": "monolith"},
            )
            tool_block = next(
                (b["toolUse"] for b in resp["output"]["message"].get("content", []) if "toolUse" in b),
                None,
            )
            if tool_block is None:
                chosen_tool = "escalate_ticket"
                chosen_args = {
                    "ticket_id": ticket.ticket_id,
                    "reason": "No tool call emitted by monolith",
                    "policy_clause": "POL-MANUAL-REVIEW",
                }
            else:
                chosen_tool = str(tool_block["name"])
                chosen_args = dict(tool_block.get("input") or {})

            out_data, w_audits = _execute_write_tool_with_retry(
                agent_name="MonolithicAgent",
                tool_name=chosen_tool,
                args=chosen_args,
                executor=self.executor,
                tracer=tracer,
            )
            audits.extend(w_audits)
            action_taken = chosen_tool
            target_order_id = str(chosen_args.get("order_id") or "") or (mentioned_ids[0] if mentioned_ids else None)
            refund_cents = int(out_data.get("amount_cents", 0)) if chosen_tool == "issue_refund" else 0
            refund_id = out_data.get("refund_id") if chosen_tool == "issue_refund" else None
            policy_clause = str(chosen_args.get("policy_clause") or chosen_args.get("reason") or "")
            customer_reply = (
                f"Issued refund {refund_id} for ${refund_cents / 100:.2f}."
                if chosen_tool == "issue_refund"
                else f"Escalated ticket {ticket.ticket_id}."
            )
        else:
            audits, action_taken, target_order_id, refund_cents, refund_id, policy_clause, customer_reply = (
                self._run_deterministic_monolith(ticket, tracer)
            )

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        trace_summary = tracer.finalize(wall_clock_ms=elapsed_ms)
        dups_after = self.db.count_duplicates()["duplicate_refunds"]

        return ResolutionResult(
            ticket_id=ticket.ticket_id,
            pipeline="single_monolithic_prompt",
            mode=self.mode,
            model_id=self.model_id,
            action_taken=action_taken,
            target_order_id=target_order_id,
            refund_cents=refund_cents,
            refund_id=refund_id,
            policy_clause=policy_clause,
            customer_response=customer_reply,
            triage_handoff=None,
            eligibility_handoff=None,
            tool_calls=[asdict(a) for a in audits],
            trace=asdict(trace_summary),
            retries_recovered=trace_summary.tool_retry_count,
            post_commit_drops_recovered=0,
            idempotent_replays=0,
            duplicate_refunds=max(0, dups_after - dups_before),
            total_cost_usd=trace_summary.total_cost_usd,
            total_latency_ms=trace_summary.total_latency_ms,
        )

    def _run_deterministic_monolith(
        self,
        ticket: TicketInput,
        tracer: LangfuseTicketTracer,
    ) -> Tuple[List[ToolCallAudit], str, Optional[str], int, Optional[str], Optional[str], str]:
        """Offline baseline without scoped handoffs or DB idempotency keys."""
        audits: List[ToolCallAudit] = []
        raw_ids = [m.upper() for m in ORDER_ID_RE.findall(ticket.message)]
        first_oid = raw_ids[0] if raw_ids else None

        cust_res = self.executor.execute("get_customer", {"customer_id": ticket.customer_id})
        tracer.record_tool_span(tool_name="get_customer", latency_ms=cust_res.latency_ms, status="ok")
        audits.append(
            ToolCallAudit(
                agent="MonolithicAgent",
                role="monolith",
                tool_name="get_customer",
                scope="read",
                mutating=False,
                idempotency_key=None,
                attempt=1,
                status="ok",
                latency_ms=cust_res.latency_ms,
                input_args={"customer_id": ticket.customer_id},
                output_data=cust_res.data,
            )
        )
        if not cust_res.data.get("found") or not first_oid:
            out_data, w_audits = _execute_write_tool_with_retry(
                agent_name="MonolithicAgent",
                tool_name="escalate_ticket",
                args={
                    "ticket_id": ticket.ticket_id,
                    "reason": "Missing customer or order identifier",
                    "policy_clause": "POL-VERIFY-ORDER",
                },
                executor=self.executor,
                tracer=tracer,
            )
            audits.extend(w_audits)
            return audits, "escalate_ticket", first_oid, 0, None, "POL-VERIFY-ORDER", "Escalated for verification."

        ord_res = self.executor.execute("get_order", {"order_id": first_oid})
        tracer.record_tool_span(tool_name="get_order", latency_ms=ord_res.latency_ms, status="ok")
        if not ord_res.data.get("found") or ord_res.data.get("customer_id") != ticket.customer_id:
            out_data, w_audits = _execute_write_tool_with_retry(
                agent_name="MonolithicAgent",
                tool_name="escalate_ticket",
                args={
                    "ticket_id": ticket.ticket_id,
                    "reason": "Order not found",
                    "policy_clause": "POL-VERIFY-ORDER",
                },
                executor=self.executor,
                tracer=tracer,
            )
            audits.extend(w_audits)
            return audits, "escalate_ticket", first_oid, 0, None, "POL-VERIFY-ORDER", "Escalated for order verification."

        order = ord_res.data
        if order["category"] in ("final_sale", "digital_license", "perishable") or int(order["days_since_delivery"]) > 30:
            out_data, w_audits = _execute_write_tool_with_retry(
                agent_name="MonolithicAgent",
                tool_name="escalate_ticket",
                args={
                    "ticket_id": ticket.ticket_id,
                    "reason": "Outside standard 30-day returnable policy",
                    "policy_clause": "POL-WINDOW-EXPIRED",
                },
                executor=self.executor,
                tracer=tracer,
            )
            audits.extend(w_audits)
            return audits, "escalate_ticket", first_oid, 0, None, "POL-WINDOW-EXPIRED", "Escalated outside standard window."

        cents = int(order["amount_cents"])
        out_data, w_audits = _execute_write_tool_with_retry(
            agent_name="MonolithicAgent",
            tool_name="issue_refund",
            args={
                "ticket_id": ticket.ticket_id,
                "order_id": first_oid,
                "amount_cents": cents,
                "reason": "Monolithic standard refund",
            },
            executor=self.executor,
            tracer=tracer,
        )
        audits.extend(w_audits)
        return (
            audits,
            "issue_refund",
            first_oid,
            cents,
            str(out_data.get("refund_id")),
            "POL-STD-30D-FULL",
            f"Issued refund {out_data.get('refund_id')} for ${cents / 100:.2f}.",
        )


__all__ = [
    "TicketInput",
    "TriageHandoff",
    "EligibilityHandoff",
    "ToolCallAudit",
    "ResolutionResult",
    "BedrockConverseClient",
    "ThreeAgentScopedPipeline",
    "MonolithicBaselinePipeline",
]
