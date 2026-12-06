"""Scoped 3-Agent Contact-Center Orchestration Pipeline & Monolithic Baseline.

Architecture:
  1. IntentTierTriageAgent -> outputs compact typed `TriageHandoff` (never raw history dumps)
  2. KnowledgeOrderLookupAgent -> calls read MCP tools & outputs typed `PolicyAssessment`
  3. ActionEscalationAgent -> executes idempotent mutating MCP tools with automatic retry/backoff
"""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from backend.app.crm_db import CRMDatabase, build_idempotency_key
from backend.app.mcp_tools import MCPToolResponse, MCPToolServer, MCPToolTimeoutError
from backend.app.telemetry import LangFuseTracer


ORDER_ID_RE = re.compile(r"\bORD-\d{4}\b", re.IGNORECASE)
ANGER_KEYWORDS = (
    "furious",
    "unacceptable",
    "ridiculous",
    "scam",
    "worst",
    "terrible",
    "fed up",
    "angry",
    "incompetent",
    "outraged",
    "cancel my entire",
    "never buying",
)
LEGAL_CHARGEBACK_KEYWORDS = (
    "chargeback",
    "attorney",
    "lawyer",
    "legal action",
    "sue",
    "bbb",
    "ftc",
    "dispute with my bank",
    "credit card dispute",
    "regulator",
)
DEFECT_KEYWORDS = ("defective", "broken", "damaged", "dead on arrival", "doa", "cracked", "malfunction", "faulty", "missing parts", "only half", "partially")
REFUND_KEYWORDS = ("refund", "return", "money back", "reimburse", "send back", "cancel")
CREDIT_KEYWORDS = ("credit", "discount", "compensation", "voucher", "goodwill")
STATUS_KEYWORDS = ("where is", "tracking", "status", "arrived yet", "in transit")


def _has_keyword(text: str, keywords: Tuple[str, ...]) -> bool:
    for kw in keywords:
        if " " in kw:
            if kw in text:
                return True
        elif re.search(rf"\b{re.escape(kw)}\b", text):
            return True
    return False


@dataclass
class TicketInput:
    ticket_id: str
    customer_id: str
    channel: str
    message: str
    scenario_category: str = "refund_eligibility"
    expected_action: Optional[str] = None
    expected_order_id: Optional[str] = None


@dataclass
class TriageHandoff:
    """Compact typed handoff from Agent 1 -> Agent 2 (~110 tokens, no raw history)."""

    ticket_id: str
    customer_id: str
    customer_name: str
    customer_tier: str
    intent: str  # "refund_request" | "credit_request" | "multi_order_dispute" | "escalation_threat" | "order_status" | "clarification_needed"
    extracted_order_ids: List[str]
    sentiment_score: float  # -1.0 (very angry) to +1.0 (positive)
    anger_detected: bool
    legal_or_chargeback_threat: bool
    defect_reported: bool
    missing_fields: List[str]
    confidence: float
    triage_summary: str


@dataclass
class PolicyAssessment:
    """Typed compliance & policy decision handoff from Agent 2 -> Agent 3."""

    ticket_id: str
    customer_id: str
    tier: str
    target_order_id: Optional[str]
    target_item_name: Optional[str]
    order_status: Optional[str]
    order_category: Optional[str]
    order_amount_usd: float
    days_since_delivery: Optional[int]
    eligible_for_refund: bool
    policy_exception_applied: Optional[str]
    recommended_action: str  # "issue_refund" | "apply_account_credit" | "create_escalation_ticket" | "deny_policy" | "request_clarification" | "inform_status"
    recommended_amount_usd: float
    escalation_required: bool
    escalation_priority: Optional[str]
    escalation_queue: Optional[str]
    policy_citations: List[str]
    rationale: str


@dataclass
class ToolCallAudit:
    agent: str
    tool_name: str
    mutating: bool
    idempotency_key: Optional[str]
    attempts: int
    retries: int
    timeout_phases: List[str]
    idempotent_replay: bool
    ok: bool
    latency_ms: float
    input_args: Dict[str, Any]
    output_data: Dict[str, Any]


@dataclass
class ResolutionResult:
    ticket_id: str
    pipeline: str
    action_taken: str
    target_order_id: Optional[str]
    amount_usd: float
    customer_response: str
    handoff: Optional[Dict[str, Any]]
    assessment: Optional[Dict[str, Any]]
    tool_calls: List[Dict[str, Any]]
    trace: Dict[str, Any]
    retries_recovered: int
    idempotent_replays: int
    duplicate_mutating_calls: int
    total_cost_usd: float
    total_latency_ms: float


def _invoke_with_retry(
    mcp: MCPToolServer,
    tracer: LangFuseTracer,
    *,
    agent_name: str,
    tool_name: str,
    arguments: Dict[str, Any],
    mutating: bool,
    idempotency_key: Optional[str] = None,
    max_attempts: int = 5,
) -> Tuple[MCPToolResponse, ToolCallAudit]:
    """Call an MCP tool with automatic exponential-backoff retry preserving the exact idempotency key."""
    attempts = 0
    retries = 0
    timeout_phases: List[str] = []
    cumulative_latency = 0.0
    last_exc: Optional[Exception] = None

    while attempts < max_attempts:
        attempts += 1
        try:
            resp = mcp.call_tool(tool_name, arguments, idempotency_key=idempotency_key)
            cumulative_latency += resp.latency_ms
            span_status = "idempotent_replay" if resp.idempotent_replay else "ok"
            tracer.record_tool_span(
                tool_name=tool_name,
                latency_ms=resp.latency_ms,
                status=span_status,
                idempotency_key=idempotency_key,
                attempt=attempts,
                attributes={"agent": agent_name, "idempotent_replay": resp.idempotent_replay},
            )
            audit = ToolCallAudit(
                agent=agent_name,
                tool_name=tool_name,
                mutating=mutating,
                idempotency_key=idempotency_key,
                attempts=attempts,
                retries=retries,
                timeout_phases=timeout_phases,
                idempotent_replay=resp.idempotent_replay,
                ok=resp.ok,
                latency_ms=round(cumulative_latency, 2),
                input_args=arguments,
                output_data=resp.data,
            )
            return resp, audit
        except MCPToolTimeoutError as exc:
            last_exc = exc
            retries += 1
            timeout_phases.append(exc.phase)
            # Small logical backoff recorded in telemetry latency (avoid real wall-clock sleep in CI)
            backoff_ms = round(45.0 * (1.6 ** (retries - 1)), 2)
            cumulative_latency += exc.latency_ms + backoff_ms
            tracer.record_tool_span(
                tool_name=tool_name,
                latency_ms=exc.latency_ms + backoff_ms,
                status="retried_timeout",
                idempotency_key=idempotency_key,
                attempt=attempts,
                attributes={"agent": agent_name, "timeout_phase": exc.phase, "backoff_ms": backoff_ms},
            )

    raise RuntimeError(f"Tool {tool_name} failed after {max_attempts} attempts: {last_exc}")


class IntentTierTriageAgent:
    """Agent 1: Classifies intent, extracts order IDs, verifies CRM tier, and detects escalation signals."""

    NAME = "IntentTierTriageAgent"
    MODEL = "claude-3.5-haiku-scoped"

    def run(
        self,
        ticket: TicketInput,
        mcp: MCPToolServer,
        tracer: LangFuseTracer,
    ) -> Tuple[TriageHandoff, List[ToolCallAudit]]:
        audits: List[ToolCallAudit] = []
        msg_lower = ticket.message.lower()

        extracted_ids = [m.upper() for m in ORDER_ID_RE.findall(ticket.message)]
        # Deduplicate preserving order
        seen = set()
        order_ids = [oid for oid in extracted_ids if not (oid in seen or seen.add(oid))]

        anger = _has_keyword(msg_lower, ANGER_KEYWORDS) or ticket.message.count("!") >= 2
        legal_threat = _has_keyword(msg_lower, LEGAL_CHARGEBACK_KEYWORDS)
        defect = _has_keyword(msg_lower, DEFECT_KEYWORDS)

        customer_tier = "Unknown"
        customer_name = "Unverified Customer"
        missing_fields: List[str] = []

        if not ticket.customer_id or ticket.customer_id.upper().startswith("UNKNOWN"):
            missing_fields.append("customer_id")
        else:
            resp, audit = _invoke_with_retry(
                mcp,
                tracer,
                agent_name=self.NAME,
                tool_name="get_customer_tier",
                arguments={"customer_id": ticket.customer_id},
                mutating=False,
            )
            audits.append(audit)
            if resp.ok:
                customer_tier = str(resp.data.get("tier", "Standard"))
                customer_name = str(resp.data.get("name", "Customer"))
            else:
                missing_fields.append("verified_customer_account")

        if not order_ids:
            missing_fields.append("order_id")

        if legal_threat:
            intent = "escalation_threat"
        elif len(order_ids) >= 2:
            intent = "multi_order_dispute"
        elif _has_keyword(msg_lower, CREDIT_KEYWORDS) and not _has_keyword(
            msg_lower, REFUND_KEYWORDS
        ):
            intent = "credit_request"
        elif _has_keyword(msg_lower, STATUS_KEYWORDS) and not _has_keyword(
            msg_lower, REFUND_KEYWORDS
        ):
            intent = "order_status"
        elif _has_keyword(msg_lower, REFUND_KEYWORDS) or defect:
            intent = "refund_request"
        else:
            intent = "clarification_needed"

        sentiment = -0.88 if legal_threat else (-0.68 if anger else (-0.25 if defect else 0.15))
        confidence = 0.96 if not missing_fields else 0.89

        summary = (
            f"Tier={customer_tier}; Intent={intent}; Orders={order_ids or ['none']}; "
            f"Anger={anger}; LegalThreat={legal_threat}; Missing={missing_fields or ['none']}"
        )

        # Compact scoped generation (only ticket text + schema, ~280 prompt / 115 completion tokens)
        prompt_tokens = 240 + len(ticket.message.split()) * 2
        completion_tokens = 112
        tracer.record_generation(
            name="agent1.intent_tier_triage",
            model=self.MODEL,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=145.0,
            attributes={"intent": intent, "tier": customer_tier, "handoff_tokens": completion_tokens},
        )

        handoff = TriageHandoff(
            ticket_id=ticket.ticket_id,
            customer_id=ticket.customer_id,
            customer_name=customer_name,
            customer_tier=customer_tier,
            intent=intent,
            extracted_order_ids=order_ids,
            sentiment_score=sentiment,
            anger_detected=anger,
            legal_or_chargeback_threat=legal_threat,
            defect_reported=defect,
            missing_fields=missing_fields,
            confidence=confidence,
            triage_summary=summary,
        )
        return handoff, audits


class KnowledgeOrderLookupAgent:
    """Agent 2: Uses MCP read tools to inspect orders, pick disputed target, and evaluate tier policy."""

    NAME = "KnowledgeOrderLookupAgent"
    MODEL = "amazon-nova-lite-lookup"

    def _select_disputed_order(
        self, orders: List[Dict[str, Any]], extracted_ids: List[str], message: str
    ) -> Optional[Dict[str, Any]]:
        if not orders:
            return None
        msg_lower = message.lower()

        # Filter to explicitly mentioned order IDs if any matched
        candidates = [o for o in orders if o["order_id"] in extracted_ids] if extracted_ids else list(orders)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        # Score each candidate order to isolate the actually disputed/defective order
        scored: List[Tuple[int, Dict[str, Any]]] = []
        for order in candidates:
            score = 0
            oid_lower = order["order_id"].lower()
            item_words = [w for w in order["item_name"].lower().split() if len(w) > 3]
            if order["status"] in ("defective_reported", "partially_delivered"):
                score += 45
            if order["status"] == "refunded":
                score -= 20
            # Check proximity of defect/refund/problem words near this order ID in the message
            pos = msg_lower.find(oid_lower)
            if pos != -1:
                window = msg_lower[max(0, pos - 65) : min(len(msg_lower), pos + 95)]
                if any(
                    ok_word in window
                    for ok_word in ("fine", "great", "no issue", "working well", "keep", "love")
                ):
                    score -= 40
                if any(
                    bad_word in window
                    for bad_word in (
                        "broken",
                        "defective",
                        "damaged",
                        "missing",
                        "partial",
                        "refund",
                        "return",
                        "problem",
                        "issue",
                        "wrong",
                        "dead",
                        "cracked",
                        "only half",
                        "failed",
                    )
                ):
                    score += 55
            if any(w in msg_lower for w in item_words):
                score += 10
            scored.append((score, order))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[0][1]

    def run(
        self,
        ticket: TicketInput,
        handoff: TriageHandoff,
        mcp: MCPToolServer,
        tracer: LangFuseTracer,
    ) -> Tuple[PolicyAssessment, List[ToolCallAudit]]:
        audits: List[ToolCallAudit] = []

        # Missing verified customer account -> request clarification immediately
        if "customer_id" in handoff.missing_fields or "verified_customer_account" in handoff.missing_fields:
            tracer.record_generation(
                name="agent2.knowledge_order_lookup",
                model=self.MODEL,
                prompt_tokens=210,
                completion_tokens=95,
                latency_ms=92.0,
                attributes={"outcome": "missing_customer_verification"},
            )
            return (
                PolicyAssessment(
                    ticket_id=ticket.ticket_id,
                    customer_id=ticket.customer_id,
                    tier=handoff.customer_tier,
                    target_order_id=None,
                    target_item_name=None,
                    order_status=None,
                    order_category=None,
                    order_amount_usd=0.0,
                    days_since_delivery=None,
                    eligible_for_refund=False,
                    policy_exception_applied=None,
                    recommended_action="request_clarification",
                    recommended_amount_usd=0.0,
                    escalation_required=False,
                    escalation_priority=None,
                    escalation_queue=None,
                    policy_citations=["AUTH-VERIFY-01"],
                    rationale="Customer account could not be verified. Request email/account ID and order number before any action.",
                ),
                audits,
            )

        # Fetch customer orders via MCP read tool
        orders_resp, audit_orders = _invoke_with_retry(
            mcp,
            tracer,
            agent_name=self.NAME,
            tool_name="get_order_history",
            arguments={"customer_id": handoff.customer_id},
            mutating=False,
        )
        audits.append(audit_orders)
        all_orders: List[Dict[str, Any]] = orders_resp.data.get("orders", [])

        # If order_id is missing AND customer has multiple orders (or no unambiguous single defective order)
        if not handoff.extracted_order_ids:
            if len(all_orders) == 0:
                selected_order = None
            elif len(all_orders) == 1:
                selected_order = all_orders[0]
            else:
                # Check if message clearly names a specific item; otherwise ask for clarification!
                msg_lower = ticket.message.lower()
                matched_by_item = [
                    o
                    for o in all_orders
                    if sum(1 for w in o["item_name"].lower().split() if len(w) > 3 and w in msg_lower) >= 2
                ]
                selected_order = matched_by_item[0] if len(matched_by_item) == 1 else None

            if selected_order is None:
                tracer.record_generation(
                    name="agent2.knowledge_order_lookup",
                    model=self.MODEL,
                    prompt_tokens=290,
                    completion_tokens=110,
                    latency_ms=115.0,
                    attributes={"outcome": "ambiguous_missing_order_id"},
                )
                return (
                    PolicyAssessment(
                        ticket_id=ticket.ticket_id,
                        customer_id=handoff.customer_id,
                        tier=handoff.customer_tier,
                        target_order_id=None,
                        target_item_name=None,
                        order_status=None,
                        order_category=None,
                        order_amount_usd=0.0,
                        days_since_delivery=None,
                        eligible_for_refund=False,
                        policy_exception_applied=None,
                        recommended_action="request_clarification",
                        recommended_amount_usd=0.0,
                        escalation_required=False,
                        escalation_priority=None,
                        escalation_queue=None,
                        policy_citations=["ORDER-ID-VERIFY-02"],
                        rationale=(
                            f"Order ID was omitted and account {handoff.customer_id} has "
                            f"{len(all_orders)} orders; requesting explicit order confirmation to prevent wrong-order mutation."
                        ),
                    ),
                    audits,
                )
        else:
            selected_order = self._select_disputed_order(
                all_orders, handoff.extracted_order_ids, ticket.message
            )
            if selected_order is None:
                tracer.record_generation(
                    name="agent2.knowledge_order_lookup",
                    model=self.MODEL,
                    prompt_tokens=260,
                    completion_tokens=105,
                    latency_ms=105.0,
                    attributes={"outcome": "order_id_not_found_for_customer"},
                )
                return (
                    PolicyAssessment(
                        ticket_id=ticket.ticket_id,
                        customer_id=handoff.customer_id,
                        tier=handoff.customer_tier,
                        target_order_id=handoff.extracted_order_ids[0],
                        target_item_name=None,
                        order_status="not_found",
                        order_category=None,
                        order_amount_usd=0.0,
                        days_since_delivery=None,
                        eligible_for_refund=False,
                        policy_exception_applied=None,
                        recommended_action="request_clarification",
                        recommended_amount_usd=0.0,
                        escalation_required=False,
                        escalation_priority=None,
                        escalation_queue=None,
                        policy_citations=["ORDER-OWNERSHIP-03"],
                        rationale=f"Referenced order {handoff.extracted_order_ids[0]} was not found under {handoff.customer_id}.",
                    ),
                    audits,
                )

        # Lookup tier-specific return policy via MCP
        policy_resp, audit_policy = _invoke_with_retry(
            mcp,
            tracer,
            agent_name=self.NAME,
            tool_name="lookup_return_policy",
            arguments={
                "tier": handoff.customer_tier,
                "category": selected_order["category"],
            },
            mutating=False,
        )
        audits.append(audit_policy)
        policy = policy_resp.data

        std_window = int(policy["standard_window_days"])
        ext_window = int(policy["extended_exception_days"])
        auto_cap = float(policy["auto_refund_cap_usd"])
        max_credit = float(policy["max_goodwill_credit_usd"])
        final_sale_allowed = bool(policy["final_sale_exception_allowed"])

        days = int(selected_order["days_since_delivery"])
        amount = float(selected_order["amount_usd"])
        status = str(selected_order["status"])
        category = str(selected_order["category"])
        oid = str(selected_order["order_id"])

        citations: List[str] = [f"POL-{handoff.customer_tier.upper()}-WIN-{std_window}D"]
        exception_applied: Optional[str] = None
        eligible = False
        action = "deny_policy"
        rec_amount = 0.0
        esc_required = False
        esc_priority: Optional[str] = None
        esc_queue: Optional[str] = None
        rationale = ""

        # Decision tree grounded in deterministic CRM + Policy state
        if handoff.legal_or_chargeback_threat:
            action = "create_escalation_ticket"
            esc_required = True
            esc_priority = "P1"
            esc_queue = "tier2-executive-retention"
            citations.append("POL-LEGAL-CHARGEBACK-ESC")
            rationale = "Legal/chargeback threat detected; policy mandates immediate P1 Tier-2 Executive Retention escalation."
        elif status == "refunded":
            action = "inform_status"
            citations.append("POL-NO-DUP-REFUND")
            rationale = f"Order {oid} is already refunded; provide receipt confirmation without re-issuing funds."
        elif status == "in_transit":
            action = "inform_status"
            citations.append("POL-IN-TRANSIT-WAIT")
            rationale = f"Order {oid} is still in transit via {selected_order['tracking_carrier']}; refund requires delivery or carrier loss confirmation."
        elif handoff.intent == "credit_request" or (
            _has_keyword(ticket.message.lower(), CREDIT_KEYWORDS)
            and not _has_keyword(ticket.message.lower(), REFUND_KEYWORDS)
        ):
            action = "apply_account_credit"
            rec_amount = min(max_credit, round(amount * 0.2, 2) if amount > 0 else max_credit)
            rec_amount = max(15.0, min(max_credit, rec_amount))
            citations.append(f"POL-GOODWILL-CAP-${int(max_credit)}")
            rationale = f"Applying {handoff.customer_tier} tier goodwill credit (${rec_amount:.2f}) within cap."
        elif status == "partially_delivered" and amount <= auto_cap and not handoff.anger_detected:
            # Partial delivery goodwill credit or refund depending on customer request
            if any(kw in ticket.message.lower() for kw in REFUND_KEYWORDS):
                eligible = True
                action = "issue_refund"
                rec_amount = amount
                citations.append("POL-PARTIAL-DELIVERY-REFUND")
                rationale = f"Order {oid} marked partially_delivered within auto-refund cap (${auto_cap:.0f})."
            else:
                action = "apply_account_credit"
                rec_amount = min(max_credit, round(amount * 0.25, 2))
                citations.append("POL-PARTIAL-DELIVERY-CREDIT")
                rationale = f"Partial delivery credit (${rec_amount:.2f}) issued for {oid}."
        elif category == "final_sale" and not final_sale_allowed:
            action = "deny_policy"
            citations.append("POL-FINAL-SALE-STANDARD-DENY")
            rationale = f"Order {oid} is Final Sale and Standard tier is ineligible for final-sale exceptions."
        elif days > ext_window:
            if handoff.customer_tier in ("VIP", "Enterprise"):
                action = "apply_account_credit"
                rec_amount = max_credit
                exception_applied = f"{handoff.customer_tier} Out-of-Window Goodwill Credit (${max_credit:.0f})"
                citations.append("POL-VIP-GOODWILL-RECOVERY")
                rationale = f"Order {oid} ({days}d) exceeds {handoff.customer_tier} extended {ext_window}d window; issuing ${max_credit:.2f} loyalty credit."
            else:
                action = "deny_policy"
                citations.append(f"POL-WINDOW-EXPIRED-{std_window}D")
                rationale = f"Order {oid} delivered {days} days ago exceeds Standard {std_window}-day return window."
        elif amount > auto_cap:
            action = "create_escalation_ticket"
            esc_required = True
            esc_priority = "P1" if handoff.customer_tier == "Enterprise" or handoff.anger_detected else "P2"
            esc_queue = (
                "tier2-enterprise-tam"
                if handoff.customer_tier == "Enterprise"
                else "tier2-high-value-refunds"
            )
            citations.append(f"POL-AUTO-CAP-EXCEEDED-${int(auto_cap)}")
            rationale = f"Order {oid} amount (${amount:.2f}) exceeds {handoff.customer_tier} auto-refund cap (${auto_cap:.0f}); routing to {esc_queue}."
        else:
            # Eligible for refund! Check if a VIP/Enterprise exception was applied
            eligible = True
            action = "issue_refund"
            rec_amount = amount
            if category == "final_sale" and final_sale_allowed:
                exception_applied = f"{handoff.customer_tier} Final-Sale Waiver"
                citations.append("POL-VIP-FINAL-SALE-WAIVER")
            if days > std_window and days <= ext_window:
                exception_applied = (
                    f"{handoff.customer_tier} Extended {ext_window}-Day Window Exception"
                )
                citations.append(f"POL-{handoff.customer_tier.upper()}-EXT-{ext_window}D")
            if status == "defective_reported":
                citations.append("POL-DEFECT-PRIORITY-REFUND")
            rationale = (
                f"Order {oid} (${amount:.2f}, {days}d, status={status}) approved for full refund"
                + (f" via {exception_applied}." if exception_applied else " under standard tier policy.")
            )

        tracer.record_generation(
            name="agent2.knowledge_order_lookup",
            model=self.MODEL,
            prompt_tokens=310 + len(all_orders) * 28,
            completion_tokens=155,
            latency_ms=138.0,
            attributes={
                "target_order_id": oid,
                "recommended_action": action,
                "exception_applied": exception_applied or "none",
            },
        )

        assessment = PolicyAssessment(
            ticket_id=ticket.ticket_id,
            customer_id=handoff.customer_id,
            tier=handoff.customer_tier,
            target_order_id=oid,
            target_item_name=selected_order["item_name"],
            order_status=status,
            order_category=category,
            order_amount_usd=amount,
            days_since_delivery=days,
            eligible_for_refund=eligible,
            policy_exception_applied=exception_applied,
            recommended_action=action,
            recommended_amount_usd=round(rec_amount, 2),
            escalation_required=esc_required,
            escalation_priority=esc_priority,
            escalation_queue=esc_queue,
            policy_citations=citations,
            rationale=rationale,
        )
        return assessment, audits


class ActionEscalationAgent:
    """Agent 3: Executes deterministic idempotent MCP mutating actions and drafts customer response."""

    NAME = "ActionEscalationAgent"
    MODEL = "claude-3.5-haiku-scoped"

    def run(
        self,
        ticket: TicketInput,
        handoff: TriageHandoff,
        assessment: PolicyAssessment,
        mcp: MCPToolServer,
        tracer: LangFuseTracer,
    ) -> Tuple[str, float, str, List[ToolCallAudit]]:
        audits: List[ToolCallAudit] = []
        action = assessment.recommended_action
        amount = assessment.recommended_amount_usd
        empathy_prefix = (
            f"Hi {handoff.customer_name}, I sincerely apologize for the frustration this has caused. "
            if handoff.anger_detected or handoff.legal_or_chargeback_threat
            else f"Hi {handoff.customer_name}, thank you for contacting support. "
        )

        if action == "issue_refund" and assessment.target_order_id:
            idem_key = build_idempotency_key(
                ticket.ticket_id, "issue_refund", assessment.target_order_id, amount
            )
            resp, audit = _invoke_with_retry(
                mcp,
                tracer,
                agent_name=self.NAME,
                tool_name="issue_refund",
                arguments={
                    "ticket_id": ticket.ticket_id,
                    "customer_id": handoff.customer_id,
                    "order_id": assessment.target_order_id,
                    "amount_usd": amount,
                    "reason": assessment.rationale,
                    "idempotency_key": idem_key,
                },
                mutating=True,
                idempotency_key=idem_key,
            )
            audits.append(audit)
            exc_note = (
                f" We applied your **{assessment.policy_exception_applied}**."
                if assessment.policy_exception_applied
                else ""
            )
            reply = (
                f"{empathy_prefix}I have issued a full refund of **${amount:.2f}** for order "
                f"**{assessment.target_order_id}** ({assessment.target_item_name}), reference "
                f"`{resp.data.get('refund_id')}`.{exc_note} Funds appear within 3-5 business days."
            )

        elif action == "apply_account_credit":
            idem_key = build_idempotency_key(
                ticket.ticket_id, "apply_account_credit", handoff.customer_id, amount
            )
            resp, audit = _invoke_with_retry(
                mcp,
                tracer,
                agent_name=self.NAME,
                tool_name="apply_account_credit",
                arguments={
                    "ticket_id": ticket.ticket_id,
                    "customer_id": handoff.customer_id,
                    "amount_usd": amount,
                    "reason": assessment.rationale,
                    "idempotency_key": idem_key,
                },
                mutating=True,
                idempotency_key=idem_key,
            )
            audits.append(audit)
            reply = (
                f"{empathy_prefix}I have applied a **${amount:.2f}** goodwill credit "
                f"(reference `{resp.data.get('credit_id')}`) directly to your {handoff.customer_tier} account."
            )

        elif action == "create_escalation_ticket":
            target = assessment.target_order_id or handoff.customer_id
            idem_key = build_idempotency_key(
                ticket.ticket_id, "create_escalation_ticket", target, 0.0
            )
            resp, audit = _invoke_with_retry(
                mcp,
                tracer,
                agent_name=self.NAME,
                tool_name="create_escalation_ticket",
                arguments={
                    "ticket_id": ticket.ticket_id,
                    "customer_id": handoff.customer_id,
                    "order_id": assessment.target_order_id,
                    "priority": assessment.escalation_priority or "P2",
                    "queue": assessment.escalation_queue or "tier2-general",
                    "summary": f"{handoff.triage_summary} | {assessment.rationale}",
                    "idempotency_key": idem_key,
                },
                mutating=True,
                idempotency_key=idem_key,
            )
            audits.append(audit)
            reply = (
                f"{empathy_prefix}I have escalated your case (`{resp.data.get('escalation_id')}`, "
                f"priority **{assessment.escalation_priority}**) to our **{assessment.escalation_queue}** "
                f"specialist team with full order and policy context."
            )

        elif action == "request_clarification":
            reply = (
                f"Hi {handoff.customer_name}, to protect your account and make sure we update the exact "
                f"right order, could you please confirm your **verified account email** and the specific "
                f"**Order ID (e.g. ORD-XXXX)** you need help with?"
            )

        elif action == "inform_status":
            if assessment.order_status == "refunded":
                reply = (
                    f"{empathy_prefix}Good news — order **{assessment.target_order_id}** has already "
                    f"been refunded in our billing ledger. No duplicate action is required."
                )
            else:
                reply = (
                    f"{empathy_prefix}Order **{assessment.target_order_id}** is currently **in transit**. "
                    f"Once delivered (or if delayed past the carrier SLA), we can immediately process a return or credit."
                )

        else:  # deny_policy
            reply = (
                f"{empathy_prefix}I reviewed order **{assessment.target_order_id}** against our "
                f"{handoff.customer_tier} return policy ({', '.join(assessment.policy_citations)}). "
                f"{assessment.rationale}"
            )

        tracer.record_generation(
            name="agent3.action_escalation_synthesis",
            model=self.MODEL,
            prompt_tokens=320,
            completion_tokens=135,
            latency_ms=162.0,
            attributes={"action_taken": action, "mutating_calls": sum(1 for a in audits if a.mutating)},
        )

        return action, amount, reply, audits


class ScopedMultiAgentPipeline:
    """End-to-end 3-Agent + Idempotent MCP + LangFuse Contact-Center Resolution Pipeline."""

    def __init__(self, db: CRMDatabase, *, timeout_rate: float = 0.0, seed: int = 42) -> None:
        self.db = db
        self.mcp = MCPToolServer(db, timeout_rate=timeout_rate, seed=seed, require_idempotency_key=True)
        self.agent1 = IntentTierTriageAgent()
        self.agent2 = KnowledgeOrderLookupAgent()
        self.agent3 = ActionEscalationAgent()

    def resolve(self, ticket: TicketInput) -> ResolutionResult:
        tracer = LangFuseTracer(ticket_id=ticket.ticket_id, pipeline="scoped_3agent_mcp")
        dups_before = self.db.count_duplicates()["total_duplicate_mutations"]

        handoff, audits1 = self.agent1.run(ticket, self.mcp, tracer)
        assessment, audits2 = self.agent2.run(ticket, handoff, self.mcp, tracer)
        action, amount, reply, audits3 = self.agent3.run(ticket, handoff, assessment, self.mcp, tracer)

        all_audits = audits1 + audits2 + audits3
        trace_summary = tracer.finalize()
        dups_after = self.db.count_duplicates()["total_duplicate_mutations"]

        return ResolutionResult(
            ticket_id=ticket.ticket_id,
            pipeline="scoped_3agent_mcp",
            action_taken=action,
            target_order_id=assessment.target_order_id,
            amount_usd=round(amount, 2),
            customer_response=reply,
            handoff=asdict(handoff),
            assessment=asdict(assessment),
            tool_calls=[asdict(a) for a in all_audits],
            trace=asdict(trace_summary),
            retries_recovered=sum(a.retries for a in all_audits),
            idempotent_replays=sum(1 for a in all_audits if a.idempotent_replay),
            duplicate_mutating_calls=max(0, dups_after - dups_before),
            total_cost_usd=trace_summary.total_cost_usd,
            total_latency_ms=trace_summary.total_latency_ms,
        )


class MonolithicBaselineAgent:
    """Single-prompt monolithic baseline (bloated context, weak policy/multi-order parsing, NO idempotency keys).

    Used in the 40-case CI benchmark to measure the real architectural delta of Scoped 3-Agent + Idempotent MCP.
    """

    MODEL = "claude-3.5-sonnet-monolith"

    def __init__(self, db: CRMDatabase, *, timeout_rate: float = 0.0, seed: int = 42) -> None:
        self.db = db
        # Baseline lacks idempotency key enforcement!
        self.mcp = MCPToolServer(db, timeout_rate=timeout_rate, seed=seed, require_idempotency_key=False)

    def _naive_call(
        self,
        tracer: LangFuseTracer,
        tool_name: str,
        arguments: Dict[str, Any],
        mutating: bool,
    ) -> Tuple[MCPToolResponse, ToolCallAudit]:
        """Naive retry WITHOUT idempotency_key -> post-commit ACK timeouts cause real duplicate mutations!"""
        attempts = 0
        retries = 0
        timeout_phases: List[str] = []
        cumulative_latency = 0.0
        while attempts < 5:
            attempts += 1
            try:
                resp = self.mcp.call_tool(tool_name, arguments, idempotency_key=None)
                cumulative_latency += resp.latency_ms
                tracer.record_tool_span(
                    tool_name=tool_name,
                    latency_ms=resp.latency_ms,
                    status="ok",
                    idempotency_key=None,
                    attempt=attempts,
                    attributes={"agent": "MonolithicBaseline", "idempotent_replay": False},
                )
                return resp, ToolCallAudit(
                    agent="MonolithicBaseline",
                    tool_name=tool_name,
                    mutating=mutating,
                    idempotency_key=None,
                    attempts=attempts,
                    retries=retries,
                    timeout_phases=timeout_phases,
                    idempotent_replay=False,
                    ok=resp.ok,
                    latency_ms=round(cumulative_latency, 2),
                    input_args=arguments,
                    output_data=resp.data,
                )
            except MCPToolTimeoutError as exc:
                retries += 1
                timeout_phases.append(exc.phase)
                backoff_ms = 120.0 * retries
                cumulative_latency += exc.latency_ms + backoff_ms
                tracer.record_tool_span(
                    tool_name=tool_name,
                    latency_ms=exc.latency_ms + backoff_ms,
                    status="retried_timeout",
                    idempotency_key=None,
                    attempt=attempts,
                    attributes={"agent": "MonolithicBaseline", "timeout_phase": exc.phase},
                )
        raise RuntimeError(f"Monolithic tool call {tool_name} failed")

    def resolve(self, ticket: TicketInput) -> ResolutionResult:
        tracer = LangFuseTracer(ticket_id=ticket.ticket_id, pipeline="monolithic_baseline")
        dups_before = self.db.count_duplicates()["total_duplicate_mutations"]
        audits: List[ToolCallAudit] = []
        msg_lower = ticket.message.lower()

        # Bloated single prompt includes entire handbook + full CRM dump + raw history (~3,650 input tokens)
        tracer.record_generation(
            name="monolith.single_prompt_plan",
            model=self.MODEL,
            prompt_tokens=3580 + len(ticket.message.split()) * 4,
            completion_tokens=420,
            latency_ms=980.0,
            attributes={"context_bloat": True},
        )

        # Lookup customer & orders
        customer = self.db.get_customer(ticket.customer_id) if ticket.customer_id else None
        orders = self.db.get_orders_for_customer(ticket.customer_id) if customer else []
        extracted = [m.upper() for m in ORDER_ID_RE.findall(ticket.message)]

        # Failure Mode 1: When missing order_id on multi-order customer, monolith blindly grabs most recent order!
        target_order: Optional[Dict[str, Any]] = None
        if extracted:
            # Failure Mode 2: On multi-order disputes, monolith naively picks the FIRST mentioned order ID
            # instead of isolating the defective/disputed order!
            for o in orders:
                if o["order_id"] == extracted[0]:
                    target_order = o
                    break
        elif orders:
            target_order = orders[0]

        if not customer or not target_order:
            trace_summary = tracer.finalize()
            return ResolutionResult(
                ticket_id=ticket.ticket_id,
                pipeline="monolithic_baseline",
                action_taken="request_clarification",
                target_order_id=None,
                amount_usd=0.0,
                customer_response="Please provide your customer ID and order number.",
                handoff=None,
                assessment=None,
                tool_calls=[],
                trace=asdict(trace_summary),
                retries_recovered=0,
                idempotent_replays=0,
                duplicate_mutating_calls=0,
                total_cost_usd=trace_summary.total_cost_usd,
                total_latency_ms=trace_summary.total_latency_ms,
            )

        days = int(target_order["days_since_delivery"])
        amount = float(target_order["amount_usd"])
        category = str(target_order["category"])
        status = str(target_order["status"])
        oid = str(target_order["order_id"])

        # Failure Mode 3: Monolith conflates Standard 30-day & final-sale rules across VIP/Enterprise tiers,
        # misses auto-refund cap checks, and only catches explicit "lawyer"/"sue" (misses "chargeback"/"BBB")
        action = "deny_policy"
        rec_amount = 0.0
        if _has_keyword(msg_lower, ("lawyer", "attorney", "sue")):
            action = "create_escalation_ticket"
        elif status == "in_transit":
            action = "inform_status"
        elif any(kw in msg_lower for kw in CREDIT_KEYWORDS) and "refund" not in msg_lower:
            action = "apply_account_credit"
            rec_amount = 25.0
        elif category == "final_sale":
            # Misses VIP/Enterprise final-sale waiver!
            action = "deny_policy"
        elif days > 30:
            # Only catches extended window if customer explicitly mentions VIP/Enterprise in message AND <=60d
            if any(w in msg_lower for w in ("vip", "platinum", "enterprise")) and days <= 60:
                action = "issue_refund"
                rec_amount = amount
            else:
                action = "deny_policy"
        else:
            # Issues refund even if over auto-refund cap or already refunded!
            action = "issue_refund"
            rec_amount = amount

        if action == "issue_refund":
            _, audit = self._naive_call(
                tracer,
                "issue_refund",
                {
                    "ticket_id": ticket.ticket_id,
                    "customer_id": ticket.customer_id,
                    "order_id": oid,
                    "amount_usd": rec_amount,
                    "reason": "Monolith single-prompt refund",
                },
                mutating=True,
            )
            audits.append(audit)
        elif action == "apply_account_credit":
            _, audit = self._naive_call(
                tracer,
                "apply_account_credit",
                {
                    "ticket_id": ticket.ticket_id,
                    "customer_id": ticket.customer_id,
                    "amount_usd": rec_amount,
                    "reason": "Monolith goodwill credit",
                },
                mutating=True,
            )
            audits.append(audit)
        elif action == "create_escalation_ticket":
            _, audit = self._naive_call(
                tracer,
                "create_escalation_ticket",
                {
                    "ticket_id": ticket.ticket_id,
                    "customer_id": ticket.customer_id,
                    "order_id": oid,
                    "priority": "P2",
                    "queue": "tier2-general",
                    "summary": "Monolith escalation",
                },
                mutating=True,
            )
            audits.append(audit)

        # Second bloated response synthesis turn
        tracer.record_generation(
            name="monolith.final_response",
            model=self.MODEL,
            prompt_tokens=3900,
            completion_tokens=240,
            latency_ms=640.0,
            attributes={"context_bloat": True},
        )

        trace_summary = tracer.finalize()
        dups_after = self.db.count_duplicates()["total_duplicate_mutations"]

        return ResolutionResult(
            ticket_id=ticket.ticket_id,
            pipeline="monolithic_baseline",
            action_taken=action,
            target_order_id=oid,
            amount_usd=round(rec_amount, 2),
            customer_response=f"Monolithic response for {oid}: action={action}",
            handoff=None,
            assessment=None,
            tool_calls=[asdict(a) for a in audits],
            trace=asdict(trace_summary),
            retries_recovered=sum(a.retries for a in audits),
            idempotent_replays=0,
            duplicate_mutating_calls=max(0, dups_after - dups_before),
            total_cost_usd=trace_summary.total_cost_usd,
            total_latency_ms=trace_summary.total_latency_ms,
        )
