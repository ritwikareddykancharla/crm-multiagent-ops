import * as React from "react"
import {
  RiFlashlightLine,
  RiPlayFill,
  RiSearch2Line,
} from "@create-ui/assets/icons"

import {
  CATEGORY_LABELS,
  type BenchmarkCaseRow,
  type CategoryKey,
} from "@/data/crmTypes"
import { Badge } from "@/components/ui/badge"
import { Button, ButtonLabel } from "@/components/ui/button"
import { Chip } from "@/components/ui/chip"
import {
  InputGroup,
  InputGroupControl,
  InputGroupSlot,
} from "@/components/ui/input-group"
import { Table } from "@/components/ui/table"

const FILTER_KEYS: ("all" | CategoryKey)[] = [
  "all",
  "refund_eligibility",
  "vip_tier_exceptions",
  "multi_order_disputes",
  "angry_deescalation",
  "missing_account_info",
  "timeout_chaos_stress",
]

export function RegressionSuiteView({
  cases,
  onTestInLab,
}: {
  cases: BenchmarkCaseRow[]
  onTestInLab: (ticket: BenchmarkCaseRow) => void
}) {
  const [query, setQuery] = React.useState("")
  const [category, setCategory] = React.useState<"all" | CategoryKey>("all")

  const filtered = React.useMemo(() => {
    const q = query.trim().toLowerCase()
    return cases.filter((c) => {
      const catOk = category === "all" || c.scenario_category === category
      const qOk =
        !q ||
        c.ticket_id.toLowerCase().includes(q) ||
        c.customer_name.toLowerCase().includes(q) ||
        c.customer_tier.toLowerCase().includes(q) ||
        c.message.toLowerCase().includes(q) ||
        (c.expected_order_id || "").toLowerCase().includes(q) ||
        c.expected_action.toLowerCase().includes(q)
      return catOk && qOk
    })
  }, [cases, category, query])

  const multiPassed = filtered.filter((c) => c.multi_agent.passed).length
  const monoPassed = filtered.filter((c) => c.monolithic.passed).length

  return (
    <div className="flex flex-col gap-5">
      {/* Search + Category Chip Filter Bar */}
      <div className="border-light bg-static shadow-neutral-xs flex flex-col gap-4 rounded-2xl border p-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="w-full max-w-md">
            <InputGroup size="sm">
              <InputGroupSlot>
                <RiSearch2Line />
                <InputGroupControl
                  type="search"
                  placeholder="Search ticket ID, customer, order ID, or message..."
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  aria-label="Search 40-case CI suite"
                />
              </InputGroupSlot>
            </InputGroup>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="success" appearance="soft" size="sm">
              3-Agent MCP: {multiPassed}/{filtered.length}
            </Badge>
            <Badge variant="neutral" appearance="soft" size="sm">
              Monolith: {monoPassed}/{filtered.length}
            </Badge>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {FILTER_KEYS.map((key) => (
            <Chip
              key={key}
              selected={category === key}
              onClick={() => setCategory(key)}
            >
              {key === "all" ? `All (${cases.length})` : CATEGORY_LABELS[key]}
            </Chip>
          ))}
        </div>
      </div>

      {/* 40-Case CI Regression Table */}
      <div className="border-light bg-static shadow-neutral-xs overflow-x-auto rounded-2xl border p-5">
        <Table.Container resizable={false} className="min-w-[960px]">
          <Table aria-label="40-Case Contact-Center CI Regression Suite">
            <Table.Header>
              <Table.Column id="ticket" isRowHeader>
                Ticket & Customer
              </Table.Column>
              <Table.Column id="category">Category</Table.Column>
              <Table.Column id="expected">Expected</Table.Column>
              <Table.Column id="monolith">Monolith Baseline</Table.Column>
              <Table.Column id="multi">Scoped 3-Agent + MCP</Table.Column>
              <Table.Column id="telemetry" numeric>
                Cost / Latency
              </Table.Column>
              <Table.Column id="action">Lab</Table.Column>
            </Table.Header>
            <Table.Body items={filtered}>
              {(row) => (
                <Table.Row id={row.ticket_id}>
                  <Table.Cell>
                    <div className="flex max-w-xs flex-col gap-0.5">
                      <div className="flex items-center gap-1.5">
                        <span className="font-mono text-body-xs text-strongest font-semibold">
                          {row.ticket_id}
                        </span>
                        <Badge
                          variant={
                            row.customer_tier === "Enterprise"
                              ? "primary"
                              : row.customer_tier === "VIP"
                                ? "info"
                                : "neutral"
                          }
                          appearance="soft"
                          size="xs"
                        >
                          {row.customer_tier}
                        </Badge>
                      </div>
                      <span className="text-ui-caption-xs text-body">
                        {row.customer_name} ({row.customer_id})
                      </span>
                      <span className="text-ui-caption-xs text-placeholder line-clamp-1">
                        {row.message}
                      </span>
                    </div>
                  </Table.Cell>
                  <Table.Cell>
                    <Badge variant="neutral" appearance="soft" size="xs">
                      {CATEGORY_LABELS[row.scenario_category]}
                    </Badge>
                  </Table.Cell>
                  <Table.Cell>
                    <div className="flex flex-col gap-0.5 font-mono text-xs">
                      <span className="text-strongest">
                        {row.expected_action}
                      </span>
                      <span className="text-placeholder">
                        {row.expected_order_id || "—"}
                      </span>
                    </div>
                  </Table.Cell>
                  <Table.Cell>
                    <div className="flex flex-col gap-1">
                      <div className="flex items-center gap-1.5">
                        <Badge
                          variant={row.monolithic.passed ? "success" : "danger"}
                          appearance="soft"
                          size="xs"
                        >
                          {row.monolithic.passed ? "PASS" : "FAIL"}
                        </Badge>
                        <span className="font-mono text-xs text-body">
                          {row.monolithic.action_taken}
                        </span>
                      </div>
                      {row.monolithic.duplicate_mutating_calls > 0 ? (
                        <Badge variant="danger" appearance="solid" size="xs" className="w-fit">
                          +{row.monolithic.duplicate_mutating_calls} DUPLICATE
                          MUTATION
                        </Badge>
                      ) : null}
                    </div>
                  </Table.Cell>
                  <Table.Cell>
                    <div className="flex flex-col gap-1">
                      <div className="flex items-center gap-1.5">
                        <Badge
                          variant={
                            row.multi_agent.passed ? "success" : "danger"
                          }
                          appearance="soft"
                          size="xs"
                        >
                          {row.multi_agent.passed ? "PASS" : "FAIL"}
                        </Badge>
                        <span className="font-mono text-xs text-strongest">
                          {row.multi_agent.action_taken}
                        </span>
                      </div>
                      <div className="flex flex-wrap gap-1">
                        {row.multi_agent.policy_exception ? (
                          <Badge variant="primary" appearance="soft" size="xs">
                            {row.multi_agent.policy_exception}
                          </Badge>
                        ) : null}
                        {row.multi_agent.idempotent_replays > 0 ? (
                          <Badge variant="info" appearance="soft" size="xs">
                            <RiFlashlightLine className="mr-0.5 size-3" />
                            {row.multi_agent.idempotent_replays} replay
                          </Badge>
                        ) : null}
                      </div>
                    </div>
                  </Table.Cell>
                  <Table.Cell numeric>
                    <div className="flex flex-col items-end font-mono text-xs tabular-nums">
                      <span className="text-strongest">
                        ${row.multi_agent.cost_usd.toFixed(5)}
                      </span>
                      <span className="text-placeholder">
                        {Math.round(row.multi_agent.latency_ms)} ms
                      </span>
                    </div>
                  </Table.Cell>
                  <Table.Cell>
                    <Button
                      size="xs"
                      variant="neutral-light"
                      appearance="outline"
                      onClick={() => onTestInLab(row)}
                    >
                      <RiPlayFill />
                      <ButtonLabel>Inspect</ButtonLabel>
                    </Button>
                  </Table.Cell>
                </Table.Row>
              )}
            </Table.Body>
          </Table>
        </Table.Container>
      </div>
    </div>
  )
}
