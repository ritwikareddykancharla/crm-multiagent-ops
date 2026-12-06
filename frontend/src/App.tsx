import * as React from "react"
import {
  RiArrowRightSLine,
  RiDashboard2Line,
  RiDatabase2Line,
  RiFlashlightLine,
  RiMoonLine,
  RiShieldCheckLine,
  RiSidebarFoldLine,
  RiSidebarUnfoldLine,
  RiSunLine,
  RiTableLine,
} from "@create-ui/assets/icons"

import benchmarkSeedRaw from "@/data/benchmarkSeed.json"
import type {
  BenchmarkCaseRow,
  BenchmarkResults,
  LedgerSnapshot,
  NavView,
} from "@/data/crmTypes"
import { ChaosLabView } from "@/views/ChaosLabView"
import { LedgerArchView } from "@/views/LedgerArchView"
import { OverviewView } from "@/views/OverviewView"
import { RegressionSuiteView } from "@/views/RegressionSuiteView"
import { Badge } from "@/components/ui/badge"
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbSeparator,
} from "@/components/ui/breadcrumb"
import { Button, ButtonLabel } from "@/components/ui/button"
import {
  Sidebar,
  SidebarBrand,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarTrigger,
} from "@/components/ui/sidebar"
import { Toaster } from "@/components/ui/toast"

const INITIAL_BENCHMARK = benchmarkSeedRaw as unknown as BenchmarkResults

const VIEW_META: Record<NavView, { title: string; subtitle: string; crumb: string }> = {
  overview: {
    title: "Contact-Center & LangFuse Cost Overview",
    subtitle:
      "Scoped 3-Agent + Idempotent MCP benchmark metrics vs. Monolithic Baseline under 15% API timeout chaos",
    crumb: "Overview",
  },
  "chaos-lab": {
    title: "Live Ticket Triage & Timeout Chaos Lab",
    subtitle:
      "Inspect 3-agent typed handoffs, dial injected MCP API timeouts (0%–30%), and verify 0 duplicate refunds",
    crumb: "Chaos Lab",
  },
  regression: {
    title: "40-Case CI Regression Suite",
    subtitle:
      "Searchable, filterable evaluation across Refund Eligibility, VIP Exceptions, Multi-Order, Angry De-escalation, Missing Info & Chaos Stress",
    crumb: "40-Case Suite",
  },
  ledger: {
    title: "CRM Idempotency Ledger & Architecture",
    subtitle:
      "Deterministic SHA-256 deduplication ledger, MCP Tool Server schema catalog, and 3-agent handoff topology",
    crumb: "Ledger & Architecture",
  },
}

export function App() {
  const [activeView, setActiveView] = React.useState<NavView>("overview")
  const [dark, setDark] = React.useState(true)
  const [benchmark, setBenchmark] =
    React.useState<BenchmarkResults>(INITIAL_BENCHMARK)
  const [ledger, setLedger] = React.useState<LedgerSnapshot>(
    INITIAL_BENCHMARK.crm_ledger_snapshot
  )
  const [selectedLabTicket, setSelectedLabTicket] =
    React.useState<BenchmarkCaseRow | null>(null)
  const [apiConnected, setApiConnected] = React.useState(false)

  // Apply Obsidian theme + dark mode toggle cleanly
  React.useEffect(() => {
    document.documentElement.setAttribute("data-theme", "obsidian")
    document.documentElement.classList.toggle("dark", dark)
  }, [dark])

  // Hydrate live benchmark & CRM ledger if backend API is reachable
  React.useEffect(() => {
    let active = true
    const hydrate = async () => {
      try {
        const [bRes, lRes] = await Promise.all([
          fetch("/api/benchmark"),
          fetch("/api/crm-ledger"),
        ])
        if (!active) return
        if (bRes.ok) {
          setBenchmark((await bRes.json()) as BenchmarkResults)
          setApiConnected(true)
        }
        if (lRes.ok) {
          const liveLedger = (await lRes.json()) as LedgerSnapshot
          if (liveLedger.idempotency_ledger.length > 0) {
            setLedger(liveLedger)
          }
        }
      } catch {
        // Offline / static preview seamlessly uses real benchmarkSeed.json
      }
    }
    void hydrate()
    return () => {
      active = false
    }
  }, [])

  const handleNavigate = (v: string) => {
    if (
      v === "overview" ||
      v === "chaos-lab" ||
      v === "regression" ||
      v === "ledger"
    ) {
      setActiveView(v)
    }
  }

  const handleTestInLab = (ticket: BenchmarkCaseRow) => {
    setSelectedLabTicket(ticket)
    setActiveView("chaos-lab")
  }

  const meta = VIEW_META[activeView]
  const multi = benchmark.summary.scoped_multi_agent_mcp

  return (
    <div className="bg-weakest text-body flex min-h-screen font-body antialiased">
      {/* Collapsible Create UI Pro Obsidian Sidebar */}
      <aside className="sticky top-0 h-screen shrink-0">
        <Sidebar className="h-full">
          <SidebarHeader>
            <SidebarBrand
              logo={
                <div className="flex size-8 items-center justify-center rounded-lg bg-gradient-to-br from-indigo-500 via-violet-600 to-fuchsia-600 text-white shadow-sm">
                  <RiShieldCheckLine className="size-4" />
                </div>
              }
              logoClassName="bg-transparent p-component-none"
              title="AegisCRM"
              subtitle="Multi-Agent MCP Ops"
            />
            <SidebarTrigger>
              <RiSidebarFoldLine className="group-data-[state=collapsed]/sidebar:hidden" />
              <RiSidebarUnfoldLine className="hidden group-data-[state=collapsed]/sidebar:block" />
            </SidebarTrigger>
          </SidebarHeader>

          <SidebarContent>
            <SidebarGroup>
              <SidebarGroupLabel>Operations Console</SidebarGroupLabel>
              <SidebarMenu value={activeView} onValueChange={handleNavigate}>
                <SidebarMenuItem>
                  <SidebarMenuButton
                    value="overview"
                    tooltip="Cost & KPI Overview"
                    leading={<RiDashboard2Line />}
                    trailing={<RiArrowRightSLine />}
                    label="Overview & LangFuse"
                  />
                </SidebarMenuItem>
                <SidebarMenuItem>
                  <SidebarMenuButton
                    value="chaos-lab"
                    tooltip="Live Chaos Lab"
                    leading={<RiFlashlightLine />}
                    trailing={<RiArrowRightSLine />}
                    label="Timeout Chaos Lab"
                  >
                    <Badge variant="primary" appearance="soft" size="xs">
                      Live
                    </Badge>
                  </SidebarMenuButton>
                </SidebarMenuItem>
                <SidebarMenuItem>
                  <SidebarMenuButton
                    value="regression"
                    tooltip="40-Case CI Suite"
                    leading={<RiTableLine />}
                    trailing={<RiArrowRightSLine />}
                    label="40-Case CI Suite"
                  >
                    <Badge numberOnly variant="success" appearance="soft" size="xs">
                      {benchmark.total_cases}
                    </Badge>
                  </SidebarMenuButton>
                </SidebarMenuItem>
                <SidebarMenuItem>
                  <SidebarMenuButton
                    value="ledger"
                    tooltip="Idempotency Ledger"
                    leading={<RiDatabase2Line />}
                    trailing={<RiArrowRightSLine />}
                    label="CRM Ledger & Arch"
                  />
                </SidebarMenuItem>
              </SidebarMenu>
            </SidebarGroup>
          </SidebarContent>

          <SidebarFooter>
            <div className="border-light bg-weakest flex flex-col gap-2 rounded-xl border p-3 group-data-[state=collapsed]/sidebar:hidden">
              <div className="flex items-center justify-between">
                <span className="text-ui-caption-xs text-strongest font-semibold">
                  Obsidian Console
                </span>
                <Badge
                  variant={apiConnected ? "success" : "primary"}
                  appearance="soft"
                  size="xs"
                >
                  {apiConnected ? "API Live" : "Seed + Sim"}
                </Badge>
              </div>
              <p className="text-ui-caption-xs text-placeholder">
                Deloitte US Req 376764 · Customer Agentic AI
              </p>
              <Button
                size="xs"
                variant="neutral-light"
                appearance="outline"
                onClick={() => setDark((d) => !d)}
                className="w-full"
              >
                {dark ? <RiSunLine /> : <RiMoonLine />}
                <ButtonLabel>
                  {dark ? "Switch to Light Mode" : "Switch to Dark Mode"}
                </ButtonLabel>
              </Button>
            </div>
          </SidebarFooter>
        </Sidebar>
      </aside>

      {/* Main Content Shell */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="border-light bg-static/90 sticky top-0 z-20 border-b px-6 py-4 backdrop-blur-md">
          <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4">
            <div className="flex flex-col gap-1">
              <Breadcrumb>
                <BreadcrumbItem>AegisCRM Ops</BreadcrumbItem>
                <BreadcrumbSeparator />
                <BreadcrumbItem aria-current="page">{meta.crumb}</BreadcrumbItem>
              </Breadcrumb>
              <h1 className="text-heading-h5 text-strongest">{meta.title}</h1>
              <p className="text-body-xs text-placeholder">{meta.subtitle}</p>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <Badge variant="success" appearance="soft" size="sm">
                <RiShieldCheckLine className="mr-1 size-3.5" />
                {multi.duplicate_mutating_tool_calls} Duplicates ·{" "}
                {multi.passed_cases}/{benchmark.total_cases} CI Pass
              </Badge>
              <Badge variant="primary" appearance="soft" size="sm">
                ${multi.avg_cost_per_resolved_ticket_usd.toFixed(5)} / ticket
              </Badge>
              <Button
                size="xs"
                variant="neutral-light"
                appearance="outline"
                onClick={() => setDark((d) => !d)}
                aria-label="Toggle light or dark mode"
              >
                {dark ? <RiSunLine /> : <RiMoonLine />}
                <ButtonLabel>{dark ? "Light" : "Dark"}</ButtonLabel>
              </Button>
            </div>
          </div>
        </header>

        <main className="mx-auto w-full max-w-7xl flex-1 p-6">
          {activeView === "overview" && (
            <OverviewView benchmark={benchmark} onNavigate={handleNavigate} />
          )}
          {activeView === "chaos-lab" && (
            <ChaosLabView
              cases={benchmark.cases}
              initialTicket={selectedLabTicket}
              ledger={ledger}
              onLedgerUpdated={setLedger}
            />
          )}
          {activeView === "regression" && (
            <RegressionSuiteView
              cases={benchmark.cases}
              onTestInLab={handleTestInLab}
            />
          )}
          {activeView === "ledger" && (
            <LedgerArchView ledger={ledger} onLedgerUpdated={setLedger} />
          )}
        </main>
      </div>

      <Toaster position="bottom-right" />
    </div>
  )
}

export default App
