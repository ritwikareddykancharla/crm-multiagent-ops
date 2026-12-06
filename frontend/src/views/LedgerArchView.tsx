import * as React from "react"
import {
  RiDatabase2Line,
  RiGitBranchLine,
  RiLock2Line,
  RiRefreshLine,
  RiRestartLine,
  RiShieldCheckLine,
} from "@create-ui/assets/icons"

import type { LedgerSnapshot } from "@/data/crmTypes"
import { Badge } from "@/components/ui/badge"
import { Button, ButtonLabel } from "@/components/ui/button"
import { Table } from "@/components/ui/table"
import { toast } from "@/components/ui/toast"

const MCP_TOOLS = [
  {
    name: "get_customer_tier",
    mode: "READ",
    idempotency: "Naturally Idempotent",
    desc: "Fetch CRM tier (Standard/VIP/Enterprise), LTV, and SLA hours.",
  },
  {
    name: "get_order_history",
    mode: "READ",
    idempotency: "Naturally Idempotent",
    desc: "List customer orders, delivery age, warranty flag, and carrier status.",
  },
  {
    name: "lookup_return_policy",
    mode: "READ",
    idempotency: "Naturally Idempotent",
    desc: "Resolve tier return windows, final-sale waivers, and auto-refund caps.",
  },
  {
    name: "issue_refund",
    mode: "MUTATING",
    idempotency: "SHA-256 idempotency_key + UNIQUE SQLite/Postgres Constraint",
    desc: "Commit refund to refund_ledger and deduplicate post-commit ACK retries.",
  },
  {
    name: "apply_account_credit",
    mode: "MUTATING",
    idempotency: "SHA-256 idempotency_key + Request Hash Verification",
    desc: "Apply loyalty/goodwill credit within tier cap with payload tamper detection.",
  },
  {
    name: "create_escalation_ticket",
    mode: "MUTATING",
    idempotency: "SHA-256 idempotency_key + UNIQUE Queue Record",
    desc: "Create P1/P2 Tier-2 Executive Retention or Enterprise TAM escalation.",
  },
]

export function LedgerArchView({
  ledger,
  onLedgerUpdated,
}: {
  ledger: LedgerSnapshot
  onLedgerUpdated: (snap: LedgerSnapshot) => void
}) {
  const [refreshing, setRefreshing] = React.useState(false)

  const handleRefresh = async () => {
    setRefreshing(true)
    try {
      const resp = await fetch("/api/crm-ledger")
      if (!resp.ok) throw new Error("API offline")
      onLedgerUpdated((await resp.json()) as LedgerSnapshot)
      toast({
        variant: "success",
        appearance: "soft",
        icon: <RiShieldCheckLine />,
        title: "CRM Idempotency Ledger synced",
        description: "Loaded latest committed keys and replay counters from backend.",
      })
    } catch {
      toast({
        variant: "info",
        appearance: "soft",
        icon: <RiDatabase2Line />,
        title: "Showing benchmark seed ledger",
        description: "Start FastAPI or deploy CloudFront/Lambda to stream live ledger rows.",
      })
    } finally {
      setRefreshing(false)
    }
  }

  const handleReset = async () => {
    try {
      const resp = await fetch("/api/reset", { method: "POST" })
      if (resp.ok) {
        const lResp = await fetch("/api/crm-ledger")
        if (lResp.ok) onLedgerUpdated((await lResp.json()) as LedgerSnapshot)
        toast({
          variant: "info",
          appearance: "soft",
          icon: <RiRestartLine />,
          title: "CRM ledgers reset",
          description: "Cleared transient demo mutations and restored seeded order state.",
        })
      }
    } catch {
      toast({
        variant: "info",
        appearance: "soft",
        title: "Reset available with live API",
        description: "Local seed ledger remains read-only in static mode.",
      })
    }
  }

  return (
    <div className="flex flex-col gap-6">
      {/* Architecture Flow Card */}
      <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-4 rounded-2xl border p-6">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <RiGitBranchLine className="text-primary-base size-5" />
            <h2 className="text-heading-h6 text-strongest">
              Scoped 3-Agent + Idempotent MCP Architecture
            </h2>
          </div>
          <Badge variant="primary" appearance="soft" size="sm">
            Deloitte Req 376764 · Customer Agentic AI
          </Badge>
        </div>

        <div className="grid grid-cols-1 gap-3 md:grid-cols-4">
          {[
            {
              step: "01 · Agent 1",
              title: "Intent & Tier Triage",
              detail:
                "Extracts order IDs, verifies VIP/Enterprise tier via MCP, flags anger & chargeback threats -> compact TriageHandoff.",
              badge: "Haiku · ~112 tok",
            },
            {
              step: "02 · Agent 2",
              title: "Knowledge & Policy Lookup",
              detail:
                "Isolates disputed order in multi-order tickets, checks 30/60/90d windows, final-sale waivers & caps -> PolicyAssessment.",
              badge: "Nova Lite · ~155 tok",
            },
            {
              step: "03 · Agent 3",
              title: "Action & Escalation",
              detail:
                "Builds SHA-256 idempotency_key, executes mutating MCP tools with exponential backoff retry on timeouts.",
              badge: "0 Duplicate Writes",
            },
            {
              step: "04 · Observability",
              title: "LangFuse + CRM Ledger",
              detail:
                "SQLite/Postgres UNIQUE ledger deduplicates post-commit ACK retries; OTel spans record exact cost & p95 latency.",
              badge: "OTel + LangFuse",
            },
          ].map((node) => (
            <div
              key={node.step}
              className="border-light bg-weakest flex flex-col gap-2 rounded-xl border p-4"
            >
              <div className="flex items-center justify-between">
                <span className="font-mono text-ui-caption-xs text-primary-strong font-semibold">
                  {node.step}
                </span>
                <Badge variant="neutral" appearance="soft" size="xs">
                  {node.badge}
                </Badge>
              </div>
              <h3 className="text-body-sm text-strongest font-semibold">
                {node.title}
              </h3>
              <p className="text-ui-caption-xs text-body">{node.detail}</p>
            </div>
          ))}
        </div>
      </div>

      {/* Live CRM Idempotency Ledger Summary + Table */}
      <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-5 rounded-2xl border p-6">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <RiLock2Line className="text-primary-base size-5" />
            <div>
              <h2 className="text-heading-h6 text-strongest">
                CRM Idempotency Deduplication Ledger
              </h2>
              <p className="text-ui-caption-xs text-placeholder">
                Every mutating MCP call is keyed by deterministic SHA-256 hash
                of (ticket_id, tool, target, amount).
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Button
              size="xs"
              variant="neutral-light"
              appearance="outline"
              disabled={refreshing}
              onClick={() => void handleRefresh()}
            >
              <RiRefreshLine />
              <ButtonLabel>Sync Ledger</ButtonLabel>
            </Button>
            <Button
              size="xs"
              variant="neutral-light"
              appearance="ghost"
              onClick={() => void handleReset()}
            >
              <RiRestartLine />
              <ButtonLabel>Reset</ButtonLabel>
            </Button>
          </div>
        </div>

        <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
          {[
            {
              label: "Idempotency Keys",
              val: ledger.summary.idempotency_keys_recorded,
              tone: "text-strongest",
            },
            {
              label: "Refunds Committed",
              val: ledger.summary.refunds_committed,
              tone: "text-primary-strong",
            },
            {
              label: "Credits Committed",
              val: ledger.summary.credits_committed,
              tone: "text-info-base",
            },
            {
              label: "Replays Intercepted",
              val: ledger.summary.duplicate_replays_intercepted,
              tone: "text-warning-base",
            },
            {
              label: "Duplicate Mutations",
              val: ledger.summary.total_duplicate_mutations,
              tone: "text-success-base",
            },
          ].map((stat) => (
            <div
              key={stat.label}
              className="border-light bg-weakest rounded-xl border p-3.5"
            >
              <span className="text-ui-caption-xs text-placeholder">
                {stat.label}
              </span>
              <p className={`font-mono text-heading-h5 mt-1 tabular-nums ${stat.tone}`}>
                {stat.val}
              </p>
            </div>
          ))}
        </div>

        <div className="overflow-x-auto">
          <Table.Container resizable={false} className="min-w-[820px]">
            <Table aria-label="CRM Idempotency Ledger">
              <Table.Header>
                <Table.Column id="key" isRowHeader>
                  Idempotency Key
                </Table.Column>
                <Table.Column id="tool">MCP Tool</Table.Column>
                <Table.Column id="ticket">Ticket / Customer</Table.Column>
                <Table.Column id="order">Order</Table.Column>
                <Table.Column id="amount" numeric>
                  Amount
                </Table.Column>
                <Table.Column id="attempts">Attempts</Table.Column>
                <Table.Column id="status">Status</Table.Column>
              </Table.Header>
              <Table.Body items={ledger.idempotency_ledger.slice(0, 20)}>
                {(row) => (
                  <Table.Row id={row.idempotency_key}>
                    <Table.Cell>
                      <code className="text-code-xs text-primary-strong font-mono">
                        {row.idempotency_key}
                      </code>
                    </Table.Cell>
                    <Table.Cell>
                      <Badge variant="primary" appearance="soft" size="xs">
                        {row.tool_name}
                      </Badge>
                    </Table.Cell>
                    <Table.Cell>
                      <span className="font-mono text-xs text-strongest">
                        {row.ticket_id}
                      </span>{" "}
                      <span className="text-ui-caption-xs text-placeholder">
                        · {row.customer_id}
                      </span>
                    </Table.Cell>
                    <Table.Cell>
                      <span className="font-mono text-xs text-body">
                        {row.order_id || "—"}
                      </span>
                    </Table.Cell>
                    <Table.Cell numeric>
                      <span className="font-mono text-xs text-strongest tabular-nums">
                        {row.amount_usd > 0
                          ? `$${row.amount_usd.toFixed(2)}`
                          : "—"}
                      </span>
                    </Table.Cell>
                    <Table.Cell>
                      <Badge
                        variant={row.attempt_count > 1 ? "warning" : "neutral"}
                        appearance="soft"
                        size="xs"
                      >
                        {row.attempt_count > 1
                          ? `${row.attempt_count}x (${row.attempt_count - 1} replay blocked)`
                          : "1x"}
                      </Badge>
                    </Table.Cell>
                    <Table.Cell>
                      <Badge variant="success" appearance="soft" size="xs">
                        {row.status}
                      </Badge>
                    </Table.Cell>
                  </Table.Row>
                )}
              </Table.Body>
            </Table>
          </Table.Container>
        </div>
      </div>

      {/* MCP Tool Catalog */}
      <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-4 rounded-2xl border p-6">
        <h3 className="text-heading-h6 text-strongest">
          MCP Tool Server Registry (`mcp/2025-03`)
        </h3>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-3">
          {MCP_TOOLS.map((tool) => (
            <div
              key={tool.name}
              className="border-light bg-weakest flex flex-col gap-2 rounded-xl border p-4"
            >
              <div className="flex items-center justify-between gap-2">
                <code className="text-code-xs text-strongest font-mono font-semibold">
                  {tool.name}
                </code>
                <Badge
                  variant={tool.mode === "MUTATING" ? "primary" : "neutral"}
                  appearance="soft"
                  size="xs"
                >
                  {tool.mode}
                </Badge>
              </div>
              <p className="text-ui-caption-xs text-body">{tool.desc}</p>
              <span className="text-ui-caption-xs text-placeholder mt-auto font-mono">
                {tool.idempotency}
              </span>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
