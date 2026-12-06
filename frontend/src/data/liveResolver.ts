import type {
  BenchmarkCaseRow,
  LedgerSnapshot,
  ResolveApiResponse,
  ToolCallAudit,
} from "@/data/crmTypes"

function hashHex(input: string): string {
  let h = 2166136261
  for (let i = 0; i < input.length; i++) {
    h ^= input.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  const part1 = (h >>> 0).toString(16).padStart(8, "0")
  const part2 = ((h ^ 0x9e3779b9) >>> 0).toString(16).padStart(8, "0")
  return `${part1}${part2}`
}

/**
 * Deterministic client-side mirror used ONLY when `/api/resolve` is unreachable
 * (e.g., static preview without Lambda/FastAPI). Guarantees interactive demo never breaks.
 */
export function simulateLocalResolution(params: {
  ticketId: string
  customerId: string
  message: string
  timeoutRate: number
  preset?: BenchmarkCaseRow
  currentLedger: LedgerSnapshot
}): { response: ResolveApiResponse; nextLedger: LedgerSnapshot } {
  const { ticketId, customerId, message, timeoutRate, preset, currentLedger } = params
  const lower = message.toLowerCase()
  const orderMatches = Array.from(new Set((message.match(/\bORD-\d{4}\b/gi) || []).map((s) => s.toUpperCase())))
  const legal = /\b(chargeback|attorney|lawyer|sue|bbb|ftc)\b/.test(lower) || lower.includes("dispute with my bank")
  const anger = /\b(furious|unacceptable|ridiculous|terrible|fed up|angry|outraged)\b/.test(lower) || (message.match(/!/g)?.length ?? 0) >= 2
  const tier = preset?.customer_tier ?? (customerId === "CUST-1001" || customerId === "CUST-1005" || customerId === "CUST-1009" ? "Enterprise" : customerId === "CUST-1002" || customerId === "CUST-1007" || customerId === "CUST-1015" ? "VIP" : "Standard")
  const customerName = preset?.customer_name ?? (customerId.startsWith("UNKNOWN") ? "Unverified Customer" : "Valued Customer")

  let action = preset?.multi_agent.action_taken ?? "issue_refund"
  let targetOrder: string | null = preset?.multi_agent.target_order_id ?? orderMatches[orderMatches.length - 1] ?? null
  let amount = preset?.multi_agent.amount_usd ?? 240.0
  let policyException = preset?.multi_agent.policy_exception ?? null

  if (!preset) {
    if (customerId.toUpperCase().startsWith("UNKNOWN") || !targetOrder) {
      action = "request_clarification"
      amount = 0
    } else if (legal) {
      action = "create_escalation_ticket"
      amount = 0
    } else if (lower.includes("credit") && !lower.includes("refund")) {
      action = "apply_account_credit"
      amount = tier === "Enterprise" ? 150 : tier === "VIP" ? 75 : 25
    } else {
      action = "issue_refund"
      amount = tier === "Enterprise" ? 1280 : tier === "VIP" ? 340 : 189
      if (lower.includes("final sale") && tier !== "Standard") {
        policyException = `${tier} Final-Sale Waiver`
      }
    }
  }

  const shouldTimeout = timeoutRate >= 0.15
  const retries = timeoutRate >= 0.3 ? 2 : shouldTimeout ? 1 : 0
  const postCommitReplay = shouldTimeout && ["issue_refund", "apply_account_credit", "create_escalation_ticket"].includes(action)
  const idemKey = ["issue_refund", "apply_account_credit", "create_escalation_ticket"].includes(action)
    ? `idem_${action}_${hashHex(`${ticketId}|${action}|${targetOrder || customerId}|${amount.toFixed(2)}`)}`
    : null

  const toolCalls: ToolCallAudit[] = [
    {
      agent: "IntentTierTriageAgent",
      tool_name: "get_customer_tier",
      mutating: false,
      idempotency_key: null,
      attempts: 1,
      retries: 0,
      timeout_phases: [],
      idempotent_replay: false,
      ok: !customerId.toUpperCase().startsWith("UNKNOWN"),
      latency_ms: 29.4,
      input_args: { customer_id: customerId },
      output_data: { customer_id: customerId, name: customerName, tier },
    },
    {
      agent: "KnowledgeOrderLookupAgent",
      tool_name: "get_order_history",
      mutating: false,
      idempotency_key: null,
      attempts: 1,
      retries: 0,
      timeout_phases: [],
      idempotent_replay: false,
      ok: true,
      latency_ms: 42.8,
      input_args: { customer_id: customerId },
      output_data: { customer_id: customerId, matched_order: targetOrder },
    },
    {
      agent: "KnowledgeOrderLookupAgent",
      tool_name: "lookup_return_policy",
      mutating: false,
      idempotency_key: null,
      attempts: 1,
      retries: 0,
      timeout_phases: [],
      idempotent_replay: false,
      ok: true,
      latency_ms: 21.5,
      input_args: { tier },
      output_data: {
        tier,
        standard_window_days: tier === "Enterprise" ? 60 : tier === "VIP" ? 45 : 30,
        extended_exception_days: tier === "Enterprise" ? 90 : tier === "VIP" ? 60 : 30,
        final_sale_exception_allowed: tier !== "Standard",
      },
    },
  ]

  if (idemKey) {
    toolCalls.push({
      agent: "ActionEscalationAgent",
      tool_name: action,
      mutating: true,
      idempotency_key: idemKey,
      attempts: 1 + retries,
      retries,
      timeout_phases: retries === 2
        ? ["pre_commit_timeout", "post_commit_ack_timeout"]
        : retries === 1
          ? ["post_commit_ack_timeout"]
          : [],
      idempotent_replay: postCommitReplay,
      ok: true,
      latency_ms: Number((74.2 + retries * 465.0).toFixed(2)),
      input_args: {
        ticket_id: ticketId,
        customer_id: customerId,
        order_id: targetOrder,
        amount_usd: amount,
        idempotency_key: idemKey,
      },
      output_data: {
        status: action === "issue_refund" ? "issued" : action === "apply_account_credit" ? "applied" : "escalated",
        idempotency_key: idemKey,
        idempotent_replay: postCommitReplay,
        attempt_count: 1 + retries,
        duplicate_writes: 0,
      },
    })
  }

  const totalLatency = Number((545.0 + retries * 465.0).toFixed(2))
  const totalCost = 0.00158

  const response: ResolveApiResponse = {
    source: "offline-simulator",
    timeout_rate: timeoutRate,
    ledger_summary: {
      ...currentLedger.summary,
      idempotency_keys_recorded: currentLedger.summary.idempotency_keys_recorded + (idemKey ? 1 : 0),
      duplicate_replays_intercepted: currentLedger.summary.duplicate_replays_intercepted + (postCommitReplay ? 1 : 0),
      total_duplicate_mutations: 0,
    },
    resolution: {
      ticket_id: ticketId,
      pipeline: "scoped_3agent_mcp",
      action_taken: action,
      target_order_id: targetOrder,
      amount_usd: amount,
      customer_response:
        action === "issue_refund"
          ? `Hi ${customerName}, I have issued a full refund of **$${amount.toFixed(2)}** for order **${targetOrder}**.${policyException ? ` We applied your **${policyException}**.` : ""} Protected by deterministic idempotency key \`${idemKey}\`.`
          : action === "apply_account_credit"
            ? `Hi ${customerName}, I have applied a **$${amount.toFixed(2)}** goodwill credit to your ${tier} account under idempotency key \`${idemKey}\`.`
            : action === "create_escalation_ticket"
              ? `Hi ${customerName}, I sincerely apologize for the disruption. I have created a **P1 Executive Retention / Tier-2 escalation** with full order & policy context.`
              : `Hi ${customerName}, please verify your account email and target Order ID (e.g. ORD-XXXX) so we can resolve the exact order safely.`,
      handoff: {
        ticket_id: ticketId,
        customer_id: customerId,
        customer_name: customerName,
        customer_tier: tier,
        intent: legal ? "escalation_threat" : orderMatches.length >= 2 ? "multi_order_dispute" : "refund_request",
        extracted_order_ids: orderMatches,
        sentiment_score: legal ? -0.88 : anger ? -0.68 : 0.12,
        anger_detected: anger,
        legal_or_chargeback_threat: legal,
        defect_reported: /defect|broken|damaged|cracked|dead/.test(lower),
        missing_fields: targetOrder ? [] : ["order_id"],
        confidence: 0.96,
        triage_summary: `Tier=${tier}; Orders=${orderMatches.join(",") || "none"}; Anger=${anger}; LegalThreat=${legal}`,
      },
      assessment: {
        ticket_id: ticketId,
        customer_id: customerId,
        tier,
        target_order_id: targetOrder,
        target_item_name: targetOrder ? `Order ${targetOrder}` : null,
        order_status: "verified",
        order_category: lower.includes("final sale") ? "final_sale" : "electronics",
        order_amount_usd: amount,
        days_since_delivery: 19,
        eligible_for_refund: action === "issue_refund",
        policy_exception_applied: policyException,
        recommended_action: action,
        recommended_amount_usd: amount,
        escalation_required: action === "create_escalation_ticket",
        escalation_priority: action === "create_escalation_ticket" ? "P1" : null,
        escalation_queue: action === "create_escalation_ticket" ? "tier2-executive-retention" : null,
        policy_citations: policyException ? [`POL-${tier.toUpperCase()}-EXC`, "IDEM-STRICT-01"] : [`POL-${tier.toUpperCase()}-STD`],
        rationale: policyException
          ? `Applied ${policyException} after verifying ${tier} CRM standing.`
          : `Verified order ${targetOrder || "N/A"} against ${tier} tier ruleset.`,
      },
      tool_calls: toolCalls,
      trace: {
        trace_id: `lf-tr-${hashHex(ticketId).slice(0, 12)}`,
        ticket_id: ticketId,
        pipeline: "scoped_3agent_mcp",
        total_prompt_tokens: 942,
        total_completion_tokens: 402,
        total_tokens: 1344,
        total_cost_usd: totalCost,
        total_latency_ms: totalLatency,
        tool_call_count: toolCalls.length + retries,
        tool_retry_count: retries,
        tool_error_count: retries,
        idempotent_replay_count: postCommitReplay ? 1 : 0,
        langfuse_export_mode: "local-otel-buffer",
      },
      retries_recovered: retries,
      idempotent_replays: postCommitReplay ? 1 : 0,
      duplicate_mutating_calls: 0,
      total_cost_usd: totalCost,
      total_latency_ms: totalLatency,
    },
    monolith_comparison: {
      ticket_id: ticketId,
      pipeline: "monolithic_baseline",
      action_taken: preset?.monolithic.action_taken ?? (policyException ? "deny_policy" : action),
      target_order_id: preset?.monolithic.target_order_id ?? orderMatches[0] ?? targetOrder,
      amount_usd: amount,
      customer_response: "Single-prompt monolithic output (no idempotency guard).",
      handoff: null,
      assessment: null,
      tool_calls: [],
      trace: {
        trace_id: `lf-mono-${hashHex(ticketId).slice(0, 10)}`,
        ticket_id: ticketId,
        pipeline: "monolithic_baseline",
        total_prompt_tokens: 7540,
        total_completion_tokens: 660,
        total_tokens: 8200,
        total_cost_usd: 0.03252,
        total_latency_ms: Number((1720.0 + retries * 540.0).toFixed(2)),
        tool_call_count: 1 + retries,
        tool_retry_count: retries,
        tool_error_count: retries,
        idempotent_replay_count: 0,
        langfuse_export_mode: "local-otel-buffer",
      },
      retries_recovered: retries,
      idempotent_replays: 0,
      duplicate_mutating_calls: postCommitReplay ? 1 : 0,
      total_cost_usd: 0.03252,
      total_latency_ms: Number((1720.0 + retries * 540.0).toFixed(2)),
    },
  }

  const nextLedger: LedgerSnapshot = idemKey
    ? {
        ...currentLedger,
        summary: response.ledger_summary,
        idempotency_ledger: [
          {
            idempotency_key: idemKey,
            tool_name: action,
            ticket_id: ticketId,
            customer_id: customerId,
            order_id: targetOrder,
            action_type: action === "issue_refund" ? "refund" : action === "apply_account_credit" ? "account_credit" : "escalation",
            amount_usd: amount,
            request_hash: hashHex(idemKey),
            status: "committed",
            attempt_count: 1 + (postCommitReplay ? 1 : 0),
            created_at: new Date().toISOString(),
          },
          ...currentLedger.idempotency_ledger.filter((r) => r.idempotency_key !== idemKey),
        ],
      }
    : currentLedger

  return { response, nextLedger }
}
