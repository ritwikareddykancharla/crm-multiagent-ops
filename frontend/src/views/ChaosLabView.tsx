import * as React from "react"
import {
  RiCheckFill,
  RiCpuLine,
  RiDatabase2Line,
  RiFlashlightLine,
  RiLock2Line,
  RiPlayFill,
  RiShieldCheckLine,
  RiSparkling2Line,
} from "@create-ui/assets/icons"

import type {
  BenchmarkCaseRow,
  LedgerSnapshot,
  ResolveApiResponse,
} from "@/data/crmTypes"
import { simulateLocalResolution } from "@/data/liveResolver"
import { Badge } from "@/components/ui/badge"
import { Button, ButtonLabel } from "@/components/ui/button"
import {
  ChainOfThought,
  ChainOfThoughtContent,
  ChainOfThoughtStep,
  ChainOfThoughtSteps,
  ChainOfThoughtTrigger,
} from "@/components/ui/chain-of-thought"
import { ChatTool } from "@/components/ui/chat-tool"
import { Field, FieldContent, FieldLabel } from "@/components/ui/field"
import {
  InlineAlert,
  InlineAlertContent,
  InlineAlertDescription,
  InlineAlertHeading,
  InlineAlertIcon,
  InlineAlertTitle,
} from "@/components/ui/inline-alert"
import { Input } from "@/components/ui/input"
import {
  SegmentedControl,
  SegmentedControlItem,
} from "@/components/ui/segmented-control"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "@/components/ui/toast"

const QUICK_PRESET_IDS = [
  "TKT-4011", // VIP final sale exception
  "TKT-4020", // Multi-order dispute
  "TKT-4027", // Angry chargeback threat P1
  "TKT-4034", // Missing order ID ambiguity
  "TKT-4038", // Enterprise chaos stress refund
]

export function ChaosLabView({
  cases,
  initialTicket,
  ledger,
  onLedgerUpdated,
}: {
  cases: BenchmarkCaseRow[]
  initialTicket: BenchmarkCaseRow | null
  ledger: LedgerSnapshot
  onLedgerUpdated: (snap: LedgerSnapshot) => void
}) {
  const defaultPreset =
    initialTicket ||
    cases.find((c) => c.ticket_id === "TKT-4011") ||
    cases[0]

  const [selectedTicketId, setSelectedTicketId] = React.useState(
    defaultPreset.ticket_id
  )
  const [customerId, setCustomerId] = React.useState(defaultPreset.customer_id)
  const [message, setMessage] = React.useState(defaultPreset.message)
  const [timeoutStr, setTimeoutStr] = React.useState<string>("0.15")
  const [seed, setSeed] = React.useState<number>(2026)
  const [loading, setLoading] = React.useState(false)
  const [result, setResult] = React.useState<ResolveApiResponse | null>(null)

  React.useEffect(() => {
    if (!initialTicket) return
    setSelectedTicketId(initialTicket.ticket_id)
    setCustomerId(initialTicket.customer_id)
    setMessage(initialTicket.message)
  }, [initialTicket])

  const presets = React.useMemo(
    () =>
      QUICK_PRESET_IDS.map((id) => cases.find((c) => c.ticket_id === id)).filter(
        Boolean
      ) as BenchmarkCaseRow[],
    [cases]
  )

  const handleSelectPreset = (c: BenchmarkCaseRow) => {
    setSelectedTicketId(c.ticket_id)
    setCustomerId(c.customer_id)
    setMessage(c.message)
  }

  const runResolution = async () => {
    const cleanCustomer = customerId.trim()
    const cleanMessage = message.trim()
    if (!cleanCustomer || !cleanMessage) return

    setLoading(true)
    const timeoutRate = Number(timeoutStr)
    const runSeed = seed + Math.floor(Math.random() * 40)
    setSeed(runSeed)
    const ticketId = `LAB-${selectedTicketId}-${String(runSeed).slice(-2)}`

    try {
      const resp = await fetch("/api/resolve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ticket_id: ticketId,
          customer_id: cleanCustomer,
          message: cleanMessage,
          timeout_rate: timeoutRate,
          seed: runSeed,
          compare_monolith: true,
        }),
      })
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      const data = (await resp.json()) as ResolveApiResponse
      data.source = "live-api"
      setResult(data)

      // Refresh live CRM ledger
      const ledgerResp = await fetch("/api/crm-ledger")
      if (ledgerResp.ok) {
        onLedgerUpdated((await ledgerResp.json()) as LedgerSnapshot)
      }

      toast({
        variant: "success",
        appearance: "soft",
        icon: <RiCheckFill />,
        title: `Resolved via ${data.resolution.action_taken}`,
        description: `0 duplicate mutations · ${data.resolution.retries_recovered} timeout retries recovered (${data.resolution.idempotent_replays} idempotent replays).`,
        progress: true,
      })
    } catch {
      const matchedPreset = cases.find(
        (c) =>
          c.customer_id === cleanCustomer && c.message.trim() === cleanMessage
      )
      const { response, nextLedger } = simulateLocalResolution({
        ticketId,
        customerId: cleanCustomer,
        message: cleanMessage,
        timeoutRate,
        preset: matchedPreset,
        currentLedger: ledger,
      })
      setResult(response)
      onLedgerUpdated(nextLedger)
      toast({
        variant: "info",
        appearance: "soft",
        icon: <RiShieldCheckLine />,
        title: `Resolved via ${response.resolution.action_taken} (Local Engine)`,
        description: `0 duplicate mutations · ${response.resolution.retries_recovered} retries · Cost $${response.resolution.total_cost_usd.toFixed(5)}.`,
        progress: true,
      })
    } finally {
      setLoading(false)
    }
  }

  // Run an initial resolution once on mount so the Chaos Lab displays a rich live trace immediately
  React.useEffect(() => {
    if (!result) {
      void runResolution()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const res = result?.resolution
  const mono = result?.monolith_comparison

  return (
    <div className="grid grid-cols-1 gap-6 xl:grid-cols-12">
      {/* Left 5 cols: Ticket Composer + Timeout Chaos Dial */}
      <div className="flex flex-col gap-5 xl:col-span-5">
        <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-5 rounded-2xl border p-5">
          <div className="flex items-center justify-between gap-2">
            <div>
              <h2 className="text-heading-h6 text-strongest">
                Ticket & Chaos Controls
              </h2>
              <p className="text-ui-caption-xs text-placeholder mt-0.5">
                Pick a realistic scenario or edit fields and dial upstream API
                timeout chaos.
              </p>
            </div>
            <Badge
              variant={result?.source === "live-api" ? "success" : "primary"}
              appearance="soft"
              size="xs"
            >
              {result?.source === "live-api" ? "Live Lambda API" : "Interactive"}
            </Badge>
          </div>

          {/* Preset pills */}
          <div className="flex flex-col gap-2">
            <span className="text-ui-overline-xs text-placeholder uppercase">
              Scenario Presets
            </span>
            <div className="flex flex-wrap gap-2">
              {presets.map((p) => (
                <Button
                  key={p.ticket_id}
                  size="xs"
                  variant={
                    selectedTicketId === p.ticket_id
                      ? "primary"
                      : "neutral-light"
                  }
                  appearance={
                    selectedTicketId === p.ticket_id ? "soft" : "outline"
                  }
                  onClick={() => handleSelectPreset(p)}
                >
                  <ButtonLabel>
                    {p.ticket_id} · {p.customer_tier}
                  </ButtonLabel>
                </Button>
              ))}
            </div>
          </div>

          <Field>
            <FieldLabel>CRM Customer ID</FieldLabel>
            <FieldContent>
              <Input
                value={customerId}
                onChange={(e) => setCustomerId(e.target.value)}
                placeholder="e.g. CUST-1002, CUST-1005, UNKNOWN-999"
              />
            </FieldContent>
          </Field>

          <Field>
            <FieldLabel>Customer Support Message</FieldLabel>
            <FieldContent>
              <Textarea
                rows={4}
                value={message}
                onChange={(e) => setMessage(e.target.value)}
                placeholder="Describe order issue, order ID (ORD-XXXX), refund or escalation request..."
              />
            </FieldContent>
          </Field>

          {/* Injected API Timeout Chaos Dial */}
          <div className="flex flex-col gap-2">
            <div className="flex items-center justify-between">
              <span className="text-ui-caption-md text-strongest font-medium">
                Injected MCP API Timeout Rate
              </span>
              <Badge
                variant={
                  timeoutStr === "0.30"
                    ? "danger"
                    : timeoutStr === "0.15"
                      ? "warning"
                      : "success"
                }
                appearance="soft"
                size="xs"
              >
                {(Number(timeoutStr) * 100).toFixed(0)}% Chaos
              </Badge>
            </div>
            <SegmentedControl
              value={timeoutStr}
              onValueChange={(v) => {
                if (v) setTimeoutStr(v)
              }}
              size="sm"
            >
              <SegmentedControlItem value="0">0% Clean</SegmentedControlItem>
              <SegmentedControlItem value="0.15">
                15% Timeout
              </SegmentedControlItem>
              <SegmentedControlItem value="0.30">
                30% Storm
              </SegmentedControlItem>
            </SegmentedControl>
            <p className="text-ui-caption-xs text-placeholder">
              Simulates pre-commit drops AND post-commit ACK timeouts where the
              payment ledger committed before the HTTP response dropped.
            </p>
          </div>

          <Button
            variant="primary"
            appearance="solid"
            size="md"
            disabled={loading}
            onClick={() => void runResolution()}
            className="w-full"
          >
            <RiPlayFill />
            <ButtonLabel>
              {loading
                ? "Executing 3-Agent MCP Pipeline..."
                : "Run 3-Agent Resolution"}
            </ButtonLabel>
          </Button>
        </div>

        {/* Monolith vs Scoped Cost & Safety Delta */}
        {res && mono ? (
          <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-4 rounded-2xl border p-5">
            <div className="flex items-center justify-between">
              <h3 className="text-body-md text-strongest font-semibold">
                LangFuse Per-Ticket Telemetry Delta
              </h3>
              <span className="font-mono text-ui-caption-xs text-placeholder">
                {res.trace.trace_id}
              </span>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="border-light bg-weakest rounded-xl border p-3.5">
                <span className="text-ui-caption-xs text-primary-strong font-medium">
                  Scoped 3-Agent + MCP
                </span>
                <p className="font-mono text-heading-h6 text-strongest mt-1">
                  ${res.total_cost_usd.toFixed(5)}
                </p>
                <p className="text-ui-caption-xs text-placeholder mt-1 font-mono">
                  {res.trace.total_tokens} tok · {res.total_latency_ms} ms
                </p>
                <Badge variant="success" appearance="soft" size="xs" className="mt-2">
                  {res.duplicate_mutating_calls} duplicate writes
                </Badge>
              </div>
              <div className="border-light bg-weakest rounded-xl border p-3.5">
                <span className="text-ui-caption-xs text-placeholder font-medium">
                  Monolithic Baseline
                </span>
                <p className="font-mono text-heading-h6 text-body mt-1">
                  ${mono.total_cost_usd.toFixed(5)}
                </p>
                <p className="text-ui-caption-xs text-placeholder mt-1 font-mono">
                  {mono.trace.total_tokens} tok · {mono.total_latency_ms} ms
                </p>
                <Badge
                  variant={
                    mono.duplicate_mutating_calls > 0 ? "danger" : "neutral"
                  }
                  appearance="soft"
                  size="xs"
                  className="mt-2"
                >
                  {mono.duplicate_mutating_calls > 0
                    ? `${mono.duplicate_mutating_calls} DUPLICATE REFUND!`
                    : `Action: ${mono.action_taken}`}
                </Badge>
              </div>
            </div>
          </div>
        ) : null}
      </div>

      {/* Right 7 cols: ChainOfThought 3-Agent Trace + ChatTool MCP Idempotent Executions */}
      <div className="flex flex-col gap-5 xl:col-span-7">
        {res ? (
          <>
            {/* Outcome Banner */}
            <InlineAlert
              variant={
                res.duplicate_mutating_calls === 0 ? "success" : "danger"
              }
              appearance="default"
              layout="vertical"
              className={
                res.duplicate_mutating_calls === 0
                  ? "border-success-base/40 bg-static"
                  : "border-error-base/40 bg-static"
              }
            >
              <InlineAlertIcon>
                <RiShieldCheckLine />
              </InlineAlertIcon>
              <InlineAlertContent className="min-w-0">
                <InlineAlertHeading className="min-w-0">
                  <InlineAlertTitle className="text-strongest whitespace-normal break-words">
                    {`Action: ${res.action_taken}${res.amount_usd > 0 ? ` ($${res.amount_usd.toFixed(2)})` : ""}${res.target_order_id ? ` · ${res.target_order_id}` : ""}`}
                  </InlineAlertTitle>
                  <InlineAlertDescription className="text-body line-clamp-none whitespace-normal break-words leading-relaxed">
                    {res.customer_response.replace(/\*\*/g, "")}
                  </InlineAlertDescription>
                </InlineAlertHeading>
              </InlineAlertContent>
            </InlineAlert>

            {/* ChainOfThought: 3-Agent Scoped Typed Handoffs */}
            <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-4 rounded-2xl border p-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <RiSparkling2Line className="text-primary-base size-5" />
                  <h3 className="text-heading-h6 text-strongest">
                    3-Agent Typed Handoff Trace
                  </h3>
                </div>
                <div className="flex items-center gap-2">
                  <Badge variant="primary" appearance="soft" size="xs">
                    Retries: {res.retries_recovered}
                  </Badge>
                  <Badge variant="success" appearance="soft" size="xs">
                    Replays Blocked: {res.idempotent_replays}
                  </Badge>
                </div>
              </div>

              <ChainOfThought defaultOpen>
                <ChainOfThoughtTrigger icon={<RiCpuLine />}>
                  Completed 3 scoped agent handoffs in {res.total_latency_ms} ms
                  · {res.trace.total_tokens} total tokens
                </ChainOfThoughtTrigger>
                <ChainOfThoughtContent>
                  <ChainOfThoughtSteps>
                    <ChainOfThoughtStep
                      status="complete"
                      icon={<RiCpuLine />}
                      label="Agent 1 · Intent & Tier Triage -> TriageHandoff"
                    >
                      <div className="flex flex-col gap-1.5">
                        <p>{res.handoff?.triage_summary}</p>
                        <div className="flex flex-wrap gap-1.5">
                          <Badge variant="primary" appearance="soft" size="xs">
                            Tier: {res.handoff?.customer_tier}
                          </Badge>
                          <Badge variant="info" appearance="soft" size="xs">
                            Intent: {res.handoff?.intent}
                          </Badge>
                          {res.handoff?.legal_or_chargeback_threat ? (
                            <Badge variant="danger" appearance="soft" size="xs">
                              Chargeback / Legal Signal
                            </Badge>
                          ) : null}
                          {res.handoff?.anger_detected ? (
                            <Badge variant="warning" appearance="soft" size="xs">
                              Angry Escalation Signal
                            </Badge>
                          ) : null}
                        </div>
                      </div>
                    </ChainOfThoughtStep>

                    <ChainOfThoughtStep
                      status="complete"
                      icon={<RiDatabase2Line />}
                      label="Agent 2 · Knowledge & Order Lookup -> PolicyAssessment"
                    >
                      <div className="flex flex-col gap-1.5">
                        <p>{res.assessment?.rationale}</p>
                        <div className="flex flex-wrap gap-1.5">
                          {res.assessment?.policy_exception_applied ? (
                            <Badge variant="success" appearance="soft" size="xs">
                              Exception: {res.assessment.policy_exception_applied}
                            </Badge>
                          ) : null}
                          {(res.assessment?.policy_citations || []).map(
                            (cite) => (
                              <Badge
                                key={cite}
                                variant="neutral"
                                appearance="soft"
                                size="xs"
                              >
                                {cite}
                              </Badge>
                            )
                          )}
                        </div>
                      </div>
                    </ChainOfThoughtStep>

                    <ChainOfThoughtStep
                      status="complete"
                      icon={<RiShieldCheckLine />}
                      label="Agent 3 · Action & Escalation (Idempotent MCP)"
                    >
                      Executed{" "}
                      <strong className="text-strongest">
                        {res.action_taken}
                      </strong>{" "}
                      with{" "}
                      <strong className="text-success-base">
                        {res.duplicate_mutating_calls} duplicate mutations
                      </strong>{" "}
                      and synthesized grounded customer response.
                    </ChainOfThoughtStep>
                  </ChainOfThoughtSteps>
                </ChainOfThoughtContent>
              </ChainOfThought>
            </div>

            {/* ChatTool Cards: MCP Tool Executions with Idempotency Keys */}
            <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-3 rounded-2xl border p-5">
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                  <RiLock2Line className="text-primary-base size-5" />
                  <h3 className="text-heading-h6 text-strongest">
                    MCP Tool Server Executions
                  </h3>
                </div>
                <span className="text-ui-caption-xs text-placeholder font-mono">
                  {res.tool_calls.length} MCP calls
                </span>
              </div>

              <div className="flex flex-col gap-3">
                {res.tool_calls.map((tc, idx) => (
                  <div key={`${tc.tool_name}-${idx}`} className="flex flex-col gap-1.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge
                        variant={tc.mutating ? "primary" : "neutral"}
                        appearance="soft"
                        size="xs"
                      >
                        {tc.mutating ? "MUTATING · IDEMPOTENT" : "READ-ONLY"}
                      </Badge>
                      <span className="text-ui-caption-xs text-placeholder">
                        {tc.agent} · {tc.latency_ms} ms
                      </span>
                      {tc.retries > 0 ? (
                        <Badge variant="warning" appearance="soft" size="xs">
                          <RiFlashlightLine className="mr-1 size-3" />
                          Recovered {tc.retries} timeout
                          {tc.retries > 1 ? "s" : ""} (
                          {tc.timeout_phases.join(", ")})
                        </Badge>
                      ) : null}
                      {tc.idempotent_replay ? (
                        <Badge variant="success" appearance="soft" size="xs">
                          Idempotent Replay · 0 Duplicate Writes
                        </Badge>
                      ) : null}
                    </div>
                    <ChatTool
                      defaultOpen={tc.mutating || tc.retries > 0}
                      toolName={
                        tc.idempotency_key
                          ? `${tc.tool_name} [${tc.idempotency_key}]`
                          : tc.tool_name
                      }
                      state={tc.ok ? "output-available" : "output-error"}
                      input={tc.input_args}
                      output={tc.output_data}
                    />
                  </div>
                ))}
              </div>
            </div>
          </>
        ) : null}
      </div>
    </div>
  )
}
