export type NavView = "overview" | "chaos-lab" | "regression" | "ledger"

export type CategoryKey =
  | "refund_eligibility"
  | "vip_tier_exceptions"
  | "multi_order_disputes"
  | "angry_deescalation"
  | "missing_account_info"
  | "timeout_chaos_stress"

export const CATEGORY_LABELS: Record<CategoryKey, string> = {
  refund_eligibility: "Refund Eligibility",
  vip_tier_exceptions: "VIP Tier Exceptions",
  multi_order_disputes: "Multi-Order Disputes",
  angry_deescalation: "Angry De-escalation",
  missing_account_info: "Missing Account Info",
  timeout_chaos_stress: "Timeout Chaos Stress",
}

export interface PipelineSummaryMetrics {
  passed_cases: number
  task_resolution_accuracy_pct: number
  duplicate_mutating_tool_calls: number
  duplicate_breakdown: {
    duplicate_refunds: number
    duplicate_credits: number
    duplicate_escalations: number
    total_duplicate_mutations: number
  }
  retries_attempted?: number
  retries_recovered?: number
  idempotent_replays_intercepted: number
  avg_cost_per_resolved_ticket_usd: number
  total_cost_usd: number
  avg_latency_ms: number
  p50_latency_ms: number
  p95_latency_ms: number
}

export interface BenchmarkCaseRow {
  ticket_id: string
  customer_id: string
  customer_name: string
  customer_tier: string
  channel: string
  scenario_category: CategoryKey
  message: string
  injected_timeout_rate: number
  expected_action: string
  expected_order_id: string | null
  monolithic: {
    action_taken: string
    target_order_id: string | null
    passed: boolean
    duplicate_mutating_calls: number
    retries: number
    cost_usd: number
    latency_ms: number
  }
  multi_agent: {
    action_taken: string
    target_order_id: string | null
    amount_usd: number
    passed: boolean
    duplicate_mutating_calls: number
    retries_recovered: number
    idempotent_replays: number
    policy_exception: string | null
    cost_usd: number
    latency_ms: number
  }
}

export interface IdempotencyLedgerRow {
  idempotency_key: string
  tool_name: string
  ticket_id: string
  customer_id: string
  order_id: string | null
  action_type: string
  amount_usd: number
  request_hash: string
  status: string
  attempt_count: number
  created_at: string
}

export interface LedgerSnapshot {
  summary: {
    idempotency_keys_recorded: number
    refunds_committed: number
    credits_committed: number
    escalations_committed: number
    duplicate_replays_intercepted: number
    duplicate_refunds: number
    duplicate_credits: number
    duplicate_escalations: number
    total_duplicate_mutations: number
  }
  idempotency_ledger: IdempotencyLedgerRow[]
  refund_ledger: Record<string, unknown>[]
  credit_ledger: Record<string, unknown>[]
  escalation_tickets: Record<string, unknown>[]
}

export interface BenchmarkResults {
  benchmark_name: string
  generated_at: string
  total_cases: number
  injected_api_timeout_rate: number
  stress_case_timeout_rate: number
  seed: number
  summary: {
    monolithic_baseline: PipelineSummaryMetrics
    scoped_multi_agent_mcp: PipelineSummaryMetrics
    deltas: {
      accuracy_gain_pct_pts: number
      duplicate_mutations_eliminated: number
      cost_per_resolved_ticket_reduction_pct: number
      p95_latency_reduction_pct: number
    }
  }
  by_category: Record<
    CategoryKey,
    {
      total: number
      monolithic_passed: number
      multi_agent_passed: number
      monolithic_duplicates: number
      multi_agent_duplicates: number
      monolithic_accuracy_pct: number
      multi_agent_accuracy_pct: number
    }
  >
  cases: BenchmarkCaseRow[]
  crm_ledger_snapshot: LedgerSnapshot
}

export interface ToolCallAudit {
  agent: string
  tool_name: string
  mutating: boolean
  idempotency_key: string | null
  attempts: number
  retries: number
  timeout_phases: string[]
  idempotent_replay: boolean
  ok: boolean
  latency_ms: number
  input_args: Record<string, unknown>
  output_data: Record<string, unknown>
}

export interface ResolutionData {
  ticket_id: string
  pipeline: string
  action_taken: string
  target_order_id: string | null
  amount_usd: number
  customer_response: string
  handoff: {
    ticket_id: string
    customer_id: string
    customer_name: string
    customer_tier: string
    intent: string
    extracted_order_ids: string[]
    sentiment_score: number
    anger_detected: boolean
    legal_or_chargeback_threat: boolean
    defect_reported: boolean
    missing_fields: string[]
    confidence: number
    triage_summary: string
  } | null
  assessment: {
    ticket_id: string
    customer_id: string
    tier: string
    target_order_id: string | null
    target_item_name: string | null
    order_status: string | null
    order_category: string | null
    order_amount_usd: number
    days_since_delivery: number | null
    eligible_for_refund: boolean
    policy_exception_applied: string | null
    recommended_action: string
    recommended_amount_usd: number
    escalation_required: boolean
    escalation_priority: string | null
    escalation_queue: string | null
    policy_citations: string[]
    rationale: string
  } | null
  tool_calls: ToolCallAudit[]
  trace: {
    trace_id: string
    ticket_id: string
    pipeline: string
    total_prompt_tokens: number
    total_completion_tokens: number
    total_tokens: number
    total_cost_usd: number
    total_latency_ms: number
    tool_call_count: number
    tool_retry_count: number
    tool_error_count: number
    idempotent_replay_count: number
    langfuse_export_mode: string
  }
  retries_recovered: number
  idempotent_replays: number
  duplicate_mutating_calls: number
  total_cost_usd: number
  total_latency_ms: number
}

export interface ResolveApiResponse {
  resolution: ResolutionData
  timeout_rate: number
  ledger_summary: LedgerSnapshot["summary"]
  monolith_comparison?: ResolutionData
  source?: "live-api" | "offline-simulator"
}
