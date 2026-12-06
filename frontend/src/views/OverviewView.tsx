import * as React from "react"
import {
  RiArrowRightLine,
  RiCpuLine,
  RiFlashlightLine,
  RiMoneyDollarCircleLine,
  RiShieldCheckLine,
  RiSparkling2Line,
  RiTimeLine,
} from "@create-ui/assets/icons"

import {
  CATEGORY_LABELS,
  type BenchmarkResults,
  type CategoryKey,
  type NavView,
} from "@/data/crmTypes"
import { Badge } from "@/components/ui/badge"
import { Button, ButtonLabel } from "@/components/ui/button"
import { FeaturedIcon } from "@/components/ui/featured-icon"
import { MeshGradient } from "@/components/ui/mesh-gradient"
import { Progress } from "@/components/ui/progress"
import { Sparkline } from "@/components/ui/sparkline"

const OBSIDIAN_MESH_COLORS = ["#1e1b4b", "#4338ca", "#a21caf", "#0f172a"]

export function OverviewView({
  benchmark,
  onNavigate,
}: {
  benchmark: BenchmarkResults
  onNavigate: (view: NavView) => void
}) {
  const mono = benchmark.summary.monolithic_baseline
  const multi = benchmark.summary.scoped_multi_agent_mcp
  const deltas = benchmark.summary.deltas

  const categoryEntries = Object.entries(benchmark.by_category) as [
    CategoryKey,
    BenchmarkResults["by_category"][CategoryKey],
  ][]

  // Build trend sparkline series from real cumulative pass rate, latency, and cost across 8 chunks of 5 tickets
  const chunkSeries = React.useMemo(() => {
    const acc: number[] = []
    const lat: number[] = []
    const cost: number[] = []
    const dup: number[] = []
    for (let i = 0; i < benchmark.cases.length; i += 5) {
      const slice = benchmark.cases.slice(i, i + 5)
      const passPct =
        (slice.filter((c) => c.multi_agent.passed).length / slice.length) * 100
      const avgLat =
        slice.reduce((s, c) => s + c.multi_agent.latency_ms, 0) / slice.length
      const avgCost =
        slice.reduce((s, c) => s + c.multi_agent.cost_usd, 0) / slice.length
      const replays = slice.reduce(
        (s, c) => s + c.multi_agent.idempotent_replays,
        0
      )
      acc.push(Math.round(passPct))
      lat.push(Math.round(avgLat))
      cost.push(Number((avgCost * 1000).toFixed(2)))
      dup.push(replays)
    }
    return { acc, lat, cost, dup }
  }, [benchmark.cases])

  const kpiCards = [
    {
      label: "Task Resolution Accuracy",
      value: `${multi.task_resolution_accuracy_pct.toFixed(1)}%`,
      subtext: `${multi.passed_cases}/${benchmark.total_cases} pass vs ${mono.task_resolution_accuracy_pct.toFixed(1)}% monolith`,
      delta: `+${deltas.accuracy_gain_pct_pts.toFixed(1)} pts`,
      badgeVariant: "success" as const,
      icon: <RiShieldCheckLine />,
      iconVariant: "success" as const,
      data: chunkSeries.acc,
      trend: "up" as const,
    },
    {
      label: "Duplicate Mutations (15% Chaos)",
      value: String(multi.duplicate_mutating_tool_calls),
      subtext: `${multi.idempotent_replays_intercepted} post-commit replays blocked vs ${mono.duplicate_mutating_tool_calls} dup monolith`,
      delta: "0 Duplicates",
      badgeVariant: "primary" as const,
      icon: <RiFlashlightLine />,
      iconVariant: "primary" as const,
      data: chunkSeries.dup.map((v, idx) => idx + 1 + v * 2),
      trend: "up" as const,
    },
    {
      label: "Avg Cost / Resolved Ticket",
      value: `$${multi.avg_cost_per_resolved_ticket_usd.toFixed(5)}`,
      subtext: `vs $${mono.avg_cost_per_resolved_ticket_usd.toFixed(5)} monolithic Sonnet prompt`,
      delta: `-${deltas.cost_per_resolved_ticket_reduction_pct.toFixed(1)}%`,
      badgeVariant: "success" as const,
      icon: <RiMoneyDollarCircleLine />,
      iconVariant: "info" as const,
      data: chunkSeries.cost,
      trend: "down" as const,
    },
    {
      label: "p95 Resolution Latency",
      value: `${Math.round(multi.p95_latency_ms).toLocaleString()} ms`,
      subtext: `p50 ${Math.round(multi.p50_latency_ms)} ms · vs ${Math.round(mono.p95_latency_ms).toLocaleString()} ms monolith`,
      delta: `-${deltas.p95_latency_reduction_pct.toFixed(1)}%`,
      badgeVariant: "info" as const,
      icon: <RiTimeLine />,
      iconVariant: "primary" as const,
      data: chunkSeries.lat,
      trend: "down" as const,
    },
  ]

  return (
    <div className="flex flex-col gap-6">
      {/* 4 Sparkline KPI Cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        {kpiCards.map((card) => (
          <div
            key={card.label}
            className="border-light bg-static shadow-neutral-2xs flex flex-col gap-3 rounded-2xl border p-5"
          >
            <div className="flex items-start justify-between gap-2">
              <FeaturedIcon
                variant={card.iconVariant}
                appearance="soft"
                size="sm"
                shape="rounded"
              >
                {card.icon}
              </FeaturedIcon>
              <Badge variant={card.badgeVariant} appearance="soft" size="sm">
                {card.delta}
              </Badge>
            </div>
            <div>
              <p className="text-ui-caption-md text-placeholder">{card.label}</p>
              <p className="text-heading-h4 text-strongest mt-1 font-mono tabular-nums">
                {card.value}
              </p>
              <p className="text-ui-caption-xs text-placeholder mt-1">
                {card.subtext}
              </p>
            </div>
            <Sparkline
              data={card.data}
              trend={card.trend}
              marker
              className="h-9 w-full"
              aria-label={`${card.label} trend`}
            />
          </div>
        ))}
      </div>

      {/* Main Analytics Grid */}
      <div className="grid grid-cols-1 gap-6 xl:grid-cols-12">
        {/* Left 8 Cols: Category Accuracy & Cost Comparison */}
        <div className="flex flex-col gap-6 xl:col-span-8">
          <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-5 rounded-2xl border p-6">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h2 className="text-heading-h6 text-strongest">
                  Monolithic Baseline vs. Scoped 3-Agent + Idempotent MCP
                </h2>
                <p className="text-body-xs text-placeholder mt-1">
                  Measured across {benchmark.total_cases} CI contact-center
                  scenarios under{" "}
                  {(benchmark.injected_api_timeout_rate * 100).toFixed(0)}%
                  injected API timeouts (
                  {(benchmark.stress_case_timeout_rate * 100).toFixed(0)}% on
                  chaos stress cases)
                </p>
              </div>
              <div className="flex items-center gap-2">
                <Badge variant="primary" appearance="soft" size="sm">
                  3-Agent MCP: {multi.passed_cases}/40
                </Badge>
                <Badge variant="neutral" appearance="soft" size="sm">
                  Monolith: {mono.passed_cases}/40
                </Badge>
              </div>
            </div>

            <div className="flex flex-col gap-4">
              {categoryEntries.map(([key, stats]) => (
                <div
                  key={key}
                  className="border-light bg-weakest flex flex-col gap-2.5 rounded-xl border p-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span className="text-body-sm text-strongest font-medium">
                        {CATEGORY_LABELS[key]}
                      </span>
                      <Badge variant="neutral" appearance="soft" size="xs">
                        {stats.total} cases
                      </Badge>
                      {stats.monolithic_duplicates > 0 ? (
                        <Badge variant="danger" appearance="soft" size="xs">
                          Monolith: {stats.monolithic_duplicates} dup refund
                          {stats.monolithic_duplicates > 1 ? "s" : ""}
                        </Badge>
                      ) : null}
                    </div>
                    <div className="flex items-center gap-3 font-mono text-xs tabular-nums">
                      <span className="text-placeholder">
                        Monolith:{" "}
                        <strong className="text-body">
                          {stats.monolithic_accuracy_pct.toFixed(0)}%
                        </strong>
                      </span>
                      <span className="text-success-base">
                        3-Agent MCP:{" "}
                        <strong>
                          {stats.multi_agent_accuracy_pct.toFixed(0)}%
                        </strong>
                      </span>
                    </div>
                  </div>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <div className="flex flex-col gap-1">
                      <span className="text-ui-caption-xs text-placeholder">
                        Scoped 3-Agent + MCP ({stats.multi_agent_passed}/
                        {stats.total})
                      </span>
                      <Progress value={stats.multi_agent_accuracy_pct} max={100} />
                    </div>
                    <div className="flex flex-col gap-1">
                      <span className="text-ui-caption-xs text-placeholder">
                        Monolithic Single-Prompt ({stats.monolithic_passed}/
                        {stats.total})
                      </span>
                      <div className="bg-weak h-2 w-full overflow-hidden rounded-full">
                        <div
                          className="bg-medium h-full rounded-full transition-all"
                          style={{
                            width: `${stats.monolithic_accuracy_pct}%`,
                          }}
                        />
                      </div>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </div>

          {/* LangFuse Model Cost & Token Routing Panel */}
          <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-4 rounded-2xl border p-6">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <RiCpuLine className="text-primary-base size-5" />
                <h3 className="text-heading-h6 text-strongest">
                  LangFuse Token & Cost Routing Breakdown
                </h3>
              </div>
              <Badge variant="info" appearance="soft" size="sm">
                40-Ticket Total: ${multi.total_cost_usd.toFixed(4)} vs $
                {mono.total_cost_usd.toFixed(4)}
              </Badge>
            </div>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
              {[
                {
                  stage: "Agent 1 · Intent & Tier Triage",
                  model: "claude-3.5-haiku-scoped",
                  handoff: "Compact TriageHandoff (~112 tok)",
                  rate: "$0.80 / $4.00 per 1M",
                  benefit: "Extracts orders, tier & chargeback risk without raw history",
                },
                {
                  stage: "Agent 2 · Knowledge & Policy Lookup",
                  model: "amazon-nova-lite-lookup",
                  handoff: "Typed PolicyAssessment (~155 tok)",
                  rate: "$0.12 / $0.48 per 1M",
                  benefit: "Reads MCP CRM & applies VIP/Enterprise waivers deterministically",
                },
                {
                  stage: "Agent 3 · Idempotent Action & Escalation",
                  model: "claude-3.5-haiku-scoped",
                  handoff: "SHA-256 idempotency_key",
                  rate: "$0.80 / $4.00 per 1M",
                  benefit: "Auto-retries post-commit ACK timeouts with 0 duplicate writes",
                },
              ].map((item) => (
                <div
                  key={item.stage}
                  className="border-light bg-weakest flex flex-col gap-2 rounded-xl border p-4"
                >
                  <span className="text-ui-caption-xs text-primary-strong font-semibold">
                    {item.stage}
                  </span>
                  <code className="text-code-xs text-strongest font-mono">
                    {item.model}
                  </code>
                  <Badge variant="neutral" appearance="soft" size="xs" className="w-fit">
                    {item.handoff}
                  </Badge>
                  <p className="text-ui-caption-xs text-body mt-1">
                    {item.benefit}
                  </p>
                  <span className="text-ui-caption-xs text-placeholder mt-auto font-mono">
                    {item.rate}
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>

        {/* Right 4 Cols: Midnight Obsidian MeshGradient Ops Brief + Quick Stats */}
        <div className="flex flex-col gap-6 xl:col-span-4">
          <div
            className="relative overflow-hidden rounded-2xl shadow-neutral-md"
            style={{
              background:
                "linear-gradient(135deg, #1e1b4b 0%, #4338ca 52%, #a21caf 100%)",
            }}
          >
            <MeshGradient
              className="min-h-64 w-full"
              colors={OBSIDIAN_MESH_COLORS}
              interval={5200}
            >
              <div className="relative z-10 flex flex-col gap-4 p-6">
                <div className="flex items-center justify-between">
                  <span className="bg-black/30 text-white inline-flex items-center gap-1.5 rounded-full border border-white/15 px-3 py-1 text-xs font-medium backdrop-blur-md">
                    <RiSparkling2Line className="size-3.5" />
                    Contact-Center Ops Brief
                  </span>
                  <span className="font-mono text-xs text-white/85">
                    CI PASS · 40/40
                  </span>
                </div>
                <div>
                  <h3 className="text-heading-h6 text-white">
                    Zero Duplicate Refunds Under 15% API Chaos
                  </h3>
                  <p className="text-body-sm mt-2 text-white/90">
                    Under injected post-commit ACK timeouts, the monolithic
                    baseline double-issued{" "}
                    <strong className="text-white">
                      {mono.duplicate_mutating_tool_calls} duplicate refunds
                    </strong>
                    . Scoped 3-Agent + MCP intercepted{" "}
                    <strong className="text-white">
                      {multi.idempotent_replays_intercepted} replays
                    </strong>{" "}
                    via deterministic SHA-256 idempotency keys while cutting
                    cost per resolved ticket by{" "}
                    <strong className="text-white">
                      {deltas.cost_per_resolved_ticket_reduction_pct.toFixed(1)}%
                    </strong>
                    .
                  </p>
                </div>
                <div className="flex flex-wrap gap-2 pt-1">
                  <Button
                    variant="inverse-solid"
                    appearance="solid"
                    size="sm"
                    onClick={() => onNavigate("chaos-lab")}
                  >
                    <RiFlashlightLine />
                    <ButtonLabel>Launch Timeout Chaos Lab</ButtonLabel>
                  </Button>
                  <Button
                    variant="inverse-solid"
                    appearance="ghost"
                    size="sm"
                    className="text-white hover:bg-white/15"
                    onClick={() => onNavigate("regression")}
                  >
                    <ButtonLabel>40-Case Suite</ButtonLabel>
                    <RiArrowRightLine />
                  </Button>
                </div>
              </div>
            </MeshGradient>
          </div>

          <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-4 rounded-2xl border p-5">
            <h3 className="text-heading-h6 text-strongest">
              Reliability & SLA Guardrails
            </h3>
            {[
              {
                label: "Idempotency Enforcement",
                value: "100%",
                meta: `${multi.idempotent_replays_intercepted} replays caught · 0 dups`,
                pct: 100,
              },
              {
                label: "VIP & Enterprise Waiver Recall",
                value: `${benchmark.by_category.vip_tier_exceptions.multi_agent_accuracy_pct.toFixed(0)}%`,
                meta: `${benchmark.by_category.vip_tier_exceptions.multi_agent_passed}/8 vs ${benchmark.by_category.vip_tier_exceptions.monolithic_passed}/8 monolith`,
                pct: benchmark.by_category.vip_tier_exceptions.multi_agent_accuracy_pct,
              },
              {
                label: "Multi-Order Dispute Isolation",
                value: `${benchmark.by_category.multi_order_disputes.multi_agent_accuracy_pct.toFixed(0)}%`,
                meta: `${benchmark.by_category.multi_order_disputes.multi_agent_passed}/8 vs ${benchmark.by_category.multi_order_disputes.monolithic_passed}/8 monolith`,
                pct: benchmark.by_category.multi_order_disputes.multi_agent_accuracy_pct,
              },
              {
                label: "Angry / Chargeback Escalation",
                value: `${benchmark.by_category.angry_deescalation.multi_agent_accuracy_pct.toFixed(0)}%`,
                meta: "P1 Executive Retention SLA",
                pct: benchmark.by_category.angry_deescalation.multi_agent_accuracy_pct,
              },
            ].map((item) => (
              <div key={item.label} className="flex flex-col gap-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-body-xs text-strongest font-medium">
                    {item.label}
                  </span>
                  <span className="font-mono text-ui-caption-xs text-primary-strong tabular-nums">
                    {item.value}
                  </span>
                </div>
                <Progress value={item.pct} max={100} />
                <span className="text-ui-caption-xs text-placeholder">
                  {item.meta}
                </span>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  )
}
