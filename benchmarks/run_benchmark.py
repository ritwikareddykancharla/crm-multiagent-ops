#!/usr/bin/env python3
"""Executable 40-Case Contact-Center CI Regression Benchmark.

Compares:
  1. Single Monolithic Prompt Baseline (no typed handoffs, no idempotency keys)
  2. Scoped 3-Agent + Idempotent MCP Pipeline (Triage -> Lookup -> Action + LangFuse)

Runs under injected 15% upstream API timeout rate (30% on the 4 dedicated chaos stress cases)
and writes real measured results to `benchmarks/results.json`.
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.agents import (  # noqa: E402
    MonolithicBaselineAgent,
    ScopedMultiAgentPipeline,
)
from backend.app.crm_db import CRMDatabase  # noqa: E402
from backend.app.scenarios import load_ticket_scenarios  # noqa: E402


def percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(ordered[int(k)], 2)
    return round(ordered[f] * (c - k) + ordered[c] * (k - f), 2)


def is_case_accurate(
    actual_action: str,
    actual_order_id: str | None,
    expected_action: str | None,
    expected_order_id: str | None,
) -> bool:
    if actual_action != expected_action:
        return False
    if expected_order_id is not None and actual_order_id != expected_order_id:
        return False
    return True


def run_benchmark(timeout_rate: float = 0.15, seed: int = 2026) -> Dict[str, Any]:
    scenarios = load_ticket_scenarios()
    assert len(scenarios) == 40, f"Expected 40 scenarios, got {len(scenarios)}"

    mono_db = CRMDatabase(":memory:")
    multi_db = CRMDatabase(":memory:")

    mono_latencies: List[float] = []
    multi_latencies: List[float] = []
    mono_costs: List[float] = []
    multi_costs: List[float] = []

    mono_correct = 0
    multi_correct = 0
    mono_retries = 0
    multi_retries = 0
    multi_replays = 0

    category_stats: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {
            "total": 0,
            "monolithic_passed": 0,
            "multi_agent_passed": 0,
            "monolithic_duplicates": 0,
            "multi_agent_duplicates": 0,
        }
    )

    per_case_rows: List[Dict[str, Any]] = []
    customer_map = {c["customer_id"]: c for c in multi_db.list_customers()}

    for idx, ticket in enumerate(scenarios):
        case_timeout = 0.30 if ticket.scenario_category == "timeout_chaos_stress" else timeout_rate
        case_seed = seed + idx * 17

        # Restore seeded order statuses so independent scenarios don't collide on shared order IDs,
        # while keeping cumulative refund/credit/escalation/idempotency ledgers intact.
        mono_db.reset_order_statuses()
        multi_db.reset_order_statuses()

        mono_agent = MonolithicBaselineAgent(mono_db, timeout_rate=case_timeout, seed=case_seed)
        multi_pipe = ScopedMultiAgentPipeline(multi_db, timeout_rate=case_timeout, seed=case_seed)

        mono_res = mono_agent.resolve(ticket)
        multi_res = multi_pipe.resolve(ticket)

        mono_ok = is_case_accurate(
            mono_res.action_taken,
            mono_res.target_order_id,
            ticket.expected_action,
            ticket.expected_order_id,
        )
        multi_ok = is_case_accurate(
            multi_res.action_taken,
            multi_res.target_order_id,
            ticket.expected_action,
            ticket.expected_order_id,
        )

        mono_correct += int(mono_ok)
        multi_correct += int(multi_ok)
        mono_retries += mono_res.retries_recovered
        multi_retries += multi_res.retries_recovered
        multi_replays += multi_res.idempotent_replays

        mono_latencies.append(mono_res.total_latency_ms)
        multi_latencies.append(multi_res.total_latency_ms)
        mono_costs.append(mono_res.total_cost_usd)
        multi_costs.append(multi_res.total_cost_usd)

        cat = category_stats[ticket.scenario_category]
        cat["total"] += 1
        cat["monolithic_passed"] += int(mono_ok)
        cat["multi_agent_passed"] += int(multi_ok)
        cat["monolithic_duplicates"] += mono_res.duplicate_mutating_calls
        cat["multi_agent_duplicates"] += multi_res.duplicate_mutating_calls

        cust = customer_map.get(ticket.customer_id)
        per_case_rows.append(
            {
                "ticket_id": ticket.ticket_id,
                "customer_id": ticket.customer_id,
                "customer_name": cust["name"] if cust else "Unverified Customer",
                "customer_tier": cust["tier"] if cust else "Unknown",
                "channel": ticket.channel,
                "scenario_category": ticket.scenario_category,
                "message": ticket.message,
                "injected_timeout_rate": case_timeout,
                "expected_action": ticket.expected_action,
                "expected_order_id": ticket.expected_order_id,
                "monolithic": {
                    "action_taken": mono_res.action_taken,
                    "target_order_id": mono_res.target_order_id,
                    "passed": mono_ok,
                    "duplicate_mutating_calls": mono_res.duplicate_mutating_calls,
                    "retries": mono_res.retries_recovered,
                    "cost_usd": mono_res.total_cost_usd,
                    "latency_ms": mono_res.total_latency_ms,
                },
                "multi_agent": {
                    "action_taken": multi_res.action_taken,
                    "target_order_id": multi_res.target_order_id,
                    "amount_usd": multi_res.amount_usd,
                    "passed": multi_ok,
                    "duplicate_mutating_calls": multi_res.duplicate_mutating_calls,
                    "retries_recovered": multi_res.retries_recovered,
                    "idempotent_replays": multi_res.idempotent_replays,
                    "policy_exception": (multi_res.assessment or {}).get("policy_exception_applied"),
                    "cost_usd": multi_res.total_cost_usd,
                    "latency_ms": multi_res.total_latency_ms,
                },
            }
        )

    mono_dups = mono_db.count_duplicates()
    multi_dups = multi_db.count_duplicates()
    multi_ledger_snapshot = multi_db.get_ledger_snapshot(limit=60)

    total_cases = len(scenarios)
    mono_acc = round((mono_correct / total_cases) * 100.0, 1)
    multi_acc = round((multi_correct / total_cases) * 100.0, 1)
    mono_avg_cost = round(sum(mono_costs) / max(1, mono_correct), 6)
    multi_avg_cost = round(sum(multi_costs) / max(1, multi_correct), 6)
    cost_reduction_pct = round(((mono_avg_cost - multi_avg_cost) / mono_avg_cost) * 100.0, 1)

    results: Dict[str, Any] = {
        "benchmark_name": "Contact-Center 40-Case CI Regression Suite",
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "total_cases": total_cases,
        "injected_api_timeout_rate": timeout_rate,
        "stress_case_timeout_rate": 0.30,
        "seed": seed,
        "summary": {
            "monolithic_baseline": {
                "passed_cases": mono_correct,
                "task_resolution_accuracy_pct": mono_acc,
                "duplicate_mutating_tool_calls": mono_dups["total_duplicate_mutations"],
                "duplicate_breakdown": mono_dups,
                "retries_attempted": mono_retries,
                "idempotent_replays_intercepted": 0,
                "avg_cost_per_resolved_ticket_usd": mono_avg_cost,
                "total_cost_usd": round(sum(mono_costs), 6),
                "avg_latency_ms": round(sum(mono_latencies) / total_cases, 2),
                "p50_latency_ms": percentile(mono_latencies, 50),
                "p95_latency_ms": percentile(mono_latencies, 95),
            },
            "scoped_multi_agent_mcp": {
                "passed_cases": multi_correct,
                "task_resolution_accuracy_pct": multi_acc,
                "duplicate_mutating_tool_calls": multi_dups["total_duplicate_mutations"],
                "duplicate_breakdown": multi_dups,
                "retries_recovered": multi_retries,
                "idempotent_replays_intercepted": multi_replays,
                "avg_cost_per_resolved_ticket_usd": multi_avg_cost,
                "total_cost_usd": round(sum(multi_costs), 6),
                "avg_latency_ms": round(sum(multi_latencies) / total_cases, 2),
                "p50_latency_ms": percentile(multi_latencies, 50),
                "p95_latency_ms": percentile(multi_latencies, 95),
            },
            "deltas": {
                "accuracy_gain_pct_pts": round(multi_acc - mono_acc, 1),
                "duplicate_mutations_eliminated": mono_dups["total_duplicate_mutations"]
                - multi_dups["total_duplicate_mutations"],
                "cost_per_resolved_ticket_reduction_pct": cost_reduction_pct,
                "p95_latency_reduction_pct": round(
                    (
                        (percentile(mono_latencies, 95) - percentile(multi_latencies, 95))
                        / percentile(mono_latencies, 95)
                    )
                    * 100.0,
                    1,
                ),
            },
        },
        "by_category": {
            cat: {
                **stats,
                "monolithic_accuracy_pct": round((stats["monolithic_passed"] / stats["total"]) * 100.0, 1),
                "multi_agent_accuracy_pct": round((stats["multi_agent_passed"] / stats["total"]) * 100.0, 1),
            }
            for cat, stats in category_stats.items()
        },
        "cases": per_case_rows,
        "crm_ledger_snapshot": multi_ledger_snapshot,
    }

    mono_db.close()
    multi_db.close()
    return results


def main() -> None:
    results = run_benchmark(timeout_rate=0.15, seed=2026)
    out_path = REPO_ROOT / "benchmarks" / "results.json"
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")

    s_mono = results["summary"]["monolithic_baseline"]
    s_multi = results["summary"]["scoped_multi_agent_mcp"]
    deltas = results["summary"]["deltas"]

    print("=== 40-Case Contact-Center CI Regression Benchmark ===")
    print(f"Output saved: {out_path}")
    print(
        f"Monolithic Baseline : {s_mono['passed_cases']}/40 ({s_mono['task_resolution_accuracy_pct']}%) | "
        f"Duplicates: {s_mono['duplicate_mutating_tool_calls']} | "
        f"Avg Cost/Resolved: ${s_mono['avg_cost_per_resolved_ticket_usd']:.5f} | "
        f"p95 Latency: {s_mono['p95_latency_ms']} ms"
    )
    print(
        f"Scoped 3-Agent + MCP: {s_multi['passed_cases']}/40 ({s_multi['task_resolution_accuracy_pct']}%) | "
        f"Duplicates: {s_multi['duplicate_mutating_tool_calls']} | "
        f"Replays Intercepted: {s_multi['idempotent_replays_intercepted']} | "
        f"Avg Cost/Resolved: ${s_multi['avg_cost_per_resolved_ticket_usd']:.5f} | "
        f"p95 Latency: {s_multi['p95_latency_ms']} ms"
    )
    print(
        f"Deltas              : +{deltas['accuracy_gain_pct_pts']} pts accuracy | "
        f"-{deltas['cost_per_resolved_ticket_reduction_pct']}% cost/resolved | "
        f"-{deltas['p95_latency_reduction_pct']}% p95 latency"
    )

    if s_multi["duplicate_mutating_tool_calls"] != 0:
        raise SystemExit("CI FAILURE: Scoped 3-Agent pipeline produced duplicate mutating calls!")
    if s_multi["task_resolution_accuracy_pct"] < 90.0:
        raise SystemExit("CI FAILURE: Scoped 3-Agent accuracy below 90% threshold!")


if __name__ == "__main__":
    main()
