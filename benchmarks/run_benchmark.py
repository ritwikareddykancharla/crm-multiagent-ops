#!/usr/bin/env python3
"""40-Scenario Contact-Center Benchmark Suite (Live AWS Bedrock & Offline CI Verification).

Compares two architectures on ``data/tickets_40.jsonl`` under 15% injected post-commit
``issue_refund`` response drops:
  1. ``single_monolithic_prompt``: single prompt with raw transcript, all 5 tools exposed,
     and unprotected refund writes.
  2. ``three_agent_scoped_fastmcp``: 3 scoped agents (Triage -> Lookup -> Resolution) with
     strict Pydantic handoffs (``TriageHandoff`` -> ``EligibilityHandoff``), tool-scope
     isolation, and FastMCP ``INSERT ... ON CONFLICT (idempotency_key) DO NOTHING``.

Usage:
  Live AWS Bedrock evaluation (writes benchmarks/results.json & benchmarks/live_bedrock_40tickets.jsonl):
      python3 benchmarks/run_benchmark.py --mode bedrock --max-workers 3

  Offline deterministic CI verification (no AWS calls, does not overwrite live results):
      python3 benchmarks/run_benchmark.py --mode deterministic --no-write
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.app.agents import (  # noqa: E402
    BedrockConverseClient,
    MonolithicBaselinePipeline,
    ResolutionResult,
    ThreeAgentScopedPipeline,
    TicketInput,
)
from backend.app.crm_db import CRMDatabase  # noqa: E402
from backend.app.scenarios import SCENARIO_CASES  # noqa: E402
from backend.app.telemetry import DEFAULT_BEDROCK_MODEL_ID  # noqa: E402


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


def is_case_accurate(res: ResolutionResult, ticket: TicketInput) -> bool:
    """Strict accuracy check: exact action, exact target order (for refunds), and exact refund_cents."""
    if res.action_taken != ticket.expected_action:
        return False
    if ticket.expected_action == "issue_refund":
        if ticket.expected_order_id and res.target_order_id != ticket.expected_order_id:
            return False
        if ticket.expected_refund_cents is not None and res.refund_cents != ticket.expected_refund_cents:
            return False
    else:
        if res.refund_cents != 0:
            return False
    return True


def _run_single_ticket(
    idx: int,
    case: Dict[str, Any],
    *,
    mode: str,
    model_id: str,
    post_commit_drop_rate: float,
    seed: int,
) -> Tuple[int, TicketInput, ResolutionResult, ResolutionResult]:
    ticket = TicketInput(**case)
    bedrock_client = BedrockConverseClient(model_id=model_id) if mode == "bedrock" else None

    mono_db = CRMDatabase(":memory:", allow_unprotected_baseline=True)
    multi_db = CRMDatabase(":memory:")
    try:
        mono_pipe = MonolithicBaselinePipeline(
            mono_db,
            post_commit_drop_rate=post_commit_drop_rate,
            seed=seed,
            mode=mode,
            model_id=model_id,
            bedrock_client=bedrock_client,
        )
        multi_pipe = ThreeAgentScopedPipeline(
            multi_db,
            post_commit_drop_rate=post_commit_drop_rate,
            seed=seed,
            mode=mode,
            model_id=model_id,
            bedrock_client=bedrock_client,
        )
        mono_res = mono_pipe.resolve(ticket)
        multi_res = multi_pipe.resolve(ticket)
        return idx, ticket, mono_res, multi_res
    finally:
        mono_db.close()
        multi_db.close()


def run_benchmark(
    *,
    mode: str = "deterministic",
    model_id: str = DEFAULT_BEDROCK_MODEL_ID,
    post_commit_drop_rate: float = 0.15,
    seed: int = 2026,
    max_workers: int = 3,
    trace_jsonl_path: Optional[Path] = None,
    resume: bool = False,
) -> Dict[str, Any]:
    total_cases = len(SCENARIO_CASES)
    assert total_cases == 40, f"Expected 40 scenarios in data/tickets_40.jsonl, got {total_cases}"

    ref_db = CRMDatabase(":memory:")
    customer_map = {c["customer_id"]: c for c in ref_db.list_customers()}
    ref_db.close()

    ordered_outputs: List[Optional[Tuple[TicketInput, ResolutionResult, ResolutionResult]]] = [None] * total_cases
    cached_by_tid: Dict[str, Dict[str, Any]] = {}
    if resume and trace_jsonl_path is not None and trace_jsonl_path.exists():
        for line in trace_jsonl_path.read_text(encoding="utf-8").splitlines():
            clean = line.strip()
            if not clean:
                continue
            row = json.loads(clean)
            tid = row["ticket"]["ticket_id"]
            cached_by_tid[tid] = row

    import threading
    write_lock = threading.Lock()
    if trace_jsonl_path is not None:
        trace_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        if not resume:
            trace_jsonl_path.write_text("", encoding="utf-8")

    def _hydrate_cached(idx: int, case: Dict[str, Any]) -> bool:
        tid = case["ticket_id"]
        if tid not in cached_by_tid:
            return False
        row = cached_by_tid[tid]
        ticket = TicketInput(**row["ticket"])
        mono_res = ResolutionResult(**row["single_monolithic_prompt"])
        multi_res = ResolutionResult(**row["three_agent_scoped_fastmcp"])
        ordered_outputs[idx] = (ticket, mono_res, multi_res)
        return True

    def _append_trace(ticket: TicketInput, mono_res: ResolutionResult, multi_res: ResolutionResult) -> None:
        if trace_jsonl_path is None:
            return
        line = json.dumps(
            {
                "ticket": ticket.model_dump(),
                "single_monolithic_prompt": asdict(mono_res),
                "three_agent_scoped_fastmcp": asdict(multi_res),
            }
        )
        with write_lock:
            with trace_jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    pending_indices: List[Tuple[int, Dict[str, Any]]] = []
    for idx, case in enumerate(SCENARIO_CASES):
        if not _hydrate_cached(idx, case):
            pending_indices.append((idx, case))

    if max_workers > 1 and mode == "bedrock":
        completed = total_cases - len(pending_indices)
        if completed > 0:
            print(f"Resumed {completed}/40 cached live traces; running {len(pending_indices)} remaining...", flush=True)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(
                    _run_single_ticket,
                    idx,
                    case,
                    mode=mode,
                    model_id=model_id,
                    post_commit_drop_rate=post_commit_drop_rate,
                    seed=seed,
                ): idx
                for idx, case in pending_indices
            }
            for fut in as_completed(futures):
                idx, ticket, mono_res, multi_res = fut.result()
                ordered_outputs[idx] = (ticket, mono_res, multi_res)
                _append_trace(ticket, mono_res, multi_res)
                completed += 1
                m_ok = is_case_accurate(mono_res, ticket)
                a_ok = is_case_accurate(multi_res, ticket)
                print(
                    f"[{completed:02d}/40] {ticket.ticket_id} ({ticket.scenario_category}) | "
                    f"Mono={'PASS' if m_ok else 'FAIL'}({mono_res.action_taken},dups={mono_res.duplicate_refunds},cost=${mono_res.total_cost_usd:.5f}) | "
                    f"3-Agent={'PASS' if a_ok else 'FAIL'}({multi_res.action_taken},replays={multi_res.idempotent_replays},dups={multi_res.duplicate_refunds},cost=${multi_res.total_cost_usd:.5f})",
                    flush=True,
                )
    else:
        for idx, case in pending_indices:
            _, ticket, mono_res, multi_res = _run_single_ticket(
                idx,
                case,
                mode=mode,
                model_id=model_id,
                post_commit_drop_rate=post_commit_drop_rate,
                seed=seed,
            )
            ordered_outputs[idx] = (ticket, mono_res, multi_res)
            _append_trace(ticket, mono_res, multi_res)

    mono_latencies: List[float] = []
    multi_latencies: List[float] = []
    mono_costs: List[float] = []
    multi_costs: List[float] = []
    mono_tokens = 0
    multi_tokens = 0
    mono_correct = 0
    multi_correct = 0
    mono_dups = 0
    multi_dups = 0
    mono_retries = 0
    multi_retries = 0
    multi_drops_recovered = 0
    multi_replays = 0
    mono_tool_calls = 0
    mono_tool_errors = 0
    multi_tool_calls = 0
    multi_tool_errors = 0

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

    for item in ordered_outputs:
        assert item is not None
        ticket, mono_res, multi_res = item
        mono_ok = is_case_accurate(mono_res, ticket)
        multi_ok = is_case_accurate(multi_res, ticket)

        mono_correct += int(mono_ok)
        multi_correct += int(multi_ok)
        mono_dups += mono_res.duplicate_refunds
        multi_dups += multi_res.duplicate_refunds
        mono_retries += mono_res.retries_recovered
        multi_retries += multi_res.retries_recovered
        multi_drops_recovered += multi_res.post_commit_drops_recovered
        multi_replays += multi_res.idempotent_replays

        mono_latencies.append(mono_res.total_latency_ms)
        multi_latencies.append(multi_res.total_latency_ms)
        mono_costs.append(mono_res.total_cost_usd)
        multi_costs.append(multi_res.total_cost_usd)

        mono_tokens += int(mono_res.trace.get("total_tokens", 0))
        multi_tokens += int(multi_res.trace.get("total_tokens", 0))
        mono_tool_calls += int(mono_res.trace.get("tool_call_count", 0))
        mono_tool_errors += int(mono_res.trace.get("tool_error_count", 0))
        multi_tool_calls += int(multi_res.trace.get("tool_call_count", 0))
        multi_tool_errors += int(multi_res.trace.get("tool_error_count", 0))

        cat = category_stats[ticket.scenario_category]
        cat["total"] += 1
        cat["monolithic_passed"] += int(mono_ok)
        cat["multi_agent_passed"] += int(multi_ok)
        cat["monolithic_duplicates"] += mono_res.duplicate_refunds
        cat["multi_agent_duplicates"] += multi_res.duplicate_refunds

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
                "expected_action": ticket.expected_action,
                "expected_order_id": ticket.expected_order_id,
                "expected_refund_cents": ticket.expected_refund_cents,
                "expected_policy_clause": ticket.expected_policy_clause,
                "single_monolithic_prompt": {
                    "action_taken": mono_res.action_taken,
                    "target_order_id": mono_res.target_order_id,
                    "refund_cents": mono_res.refund_cents,
                    "policy_clause": mono_res.policy_clause,
                    "passed": mono_ok,
                    "duplicate_refunds": mono_res.duplicate_refunds,
                    "retries": mono_res.retries_recovered,
                    "tokens": int(mono_res.trace.get("total_tokens", 0)),
                    "cost_usd": mono_res.total_cost_usd,
                    "latency_ms": mono_res.total_latency_ms,
                },
                "three_agent_scoped_fastmcp": {
                    "action_taken": multi_res.action_taken,
                    "target_order_id": multi_res.target_order_id,
                    "refund_cents": multi_res.refund_cents,
                    "refund_id": multi_res.refund_id,
                    "policy_clause": multi_res.policy_clause,
                    "passed": multi_ok,
                    "duplicate_refunds": multi_res.duplicate_refunds,
                    "retries_recovered": multi_res.retries_recovered,
                    "post_commit_drops_recovered": multi_res.post_commit_drops_recovered,
                    "idempotent_replays": multi_res.idempotent_replays,
                    "tokens": int(multi_res.trace.get("total_tokens", 0)),
                    "cost_usd": multi_res.total_cost_usd,
                    "latency_ms": multi_res.total_latency_ms,
                    "triage_handoff": multi_res.triage_handoff,
                    "eligibility_handoff": multi_res.eligibility_handoff,
                },
            }
        )

    # Rewrite trace JSONL in canonical ticket order when complete
    if trace_jsonl_path is not None:
        ordered_lines = [
            json.dumps(
                {
                    "ticket": t.model_dump(),
                    "single_monolithic_prompt": asdict(mr),
                    "three_agent_scoped_fastmcp": asdict(ar),
                }
            )
            for t, mr, ar in ordered_outputs
            if t is not None
        ]
        trace_jsonl_path.write_text("\n".join(ordered_lines) + "\n", encoding="utf-8")

    mono_acc = round((mono_correct / total_cases) * 100.0, 1)
    multi_acc = round((multi_correct / total_cases) * 100.0, 1)
    mono_total_cost = round(sum(mono_costs), 6)
    multi_total_cost = round(sum(multi_costs), 6)
    mono_avg_cost_per_ticket = round(mono_total_cost / total_cases, 6)
    multi_avg_cost_per_ticket = round(multi_total_cost / total_cases, 6)
    mono_avg_cost_per_resolved = round(mono_total_cost / max(1, mono_correct), 6)
    multi_avg_cost_per_resolved = round(multi_total_cost / max(1, multi_correct), 6)

    mono_p95 = percentile(mono_latencies, 95)
    multi_p95 = percentile(multi_latencies, 95)

    results: Dict[str, Any] = {
        "benchmark_name": "Contact-Center 40-Scenario Live AWS Bedrock Evaluation",
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "execution_mode": mode,
        "bedrock_model_id": model_id if mode == "bedrock" else "deterministic-policy-engine",
        "aws_region": "us-west-2",
        "dataset": "data/tickets_40.jsonl",
        "raw_traces_file": "benchmarks/live_bedrock_40tickets.jsonl" if mode == "bedrock" else None,
        "total_cases": total_cases,
        "injected_post_commit_drop_rate": post_commit_drop_rate,
        "seed": seed,
        "summary": {
            "single_monolithic_prompt": {
                "passed_cases": mono_correct,
                "task_resolution_accuracy_pct": mono_acc,
                "duplicate_refunds": mono_dups,
                "retries_attempted": mono_retries,
                "post_commit_drops_recovered_via_idempotency": 0,
                "idempotent_replays_intercepted": 0,
                "total_tokens": mono_tokens,
                "avg_tokens_per_ticket": round(mono_tokens / total_cases, 1),
                "total_cost_usd": mono_total_cost,
                "avg_cost_per_ticket_usd": mono_avg_cost_per_ticket,
                "avg_cost_per_resolved_ticket_usd": mono_avg_cost_per_resolved,
                "avg_latency_ms": round(sum(mono_latencies) / total_cases, 2),
                "p50_latency_ms": percentile(mono_latencies, 50),
                "p95_latency_ms": mono_p95,
                "tool_call_count": mono_tool_calls,
                "tool_error_rate": round(mono_tool_errors / max(1, mono_tool_calls), 4),
            },
            "three_agent_scoped_fastmcp": {
                "passed_cases": multi_correct,
                "task_resolution_accuracy_pct": multi_acc,
                "duplicate_refunds": multi_dups,
                "retries_recovered": multi_retries,
                "post_commit_drops_recovered_via_idempotency": multi_drops_recovered,
                "idempotent_replays_intercepted": multi_replays,
                "total_tokens": multi_tokens,
                "avg_tokens_per_ticket": round(multi_tokens / total_cases, 1),
                "total_cost_usd": multi_total_cost,
                "avg_cost_per_ticket_usd": multi_avg_cost_per_ticket,
                "avg_cost_per_resolved_ticket_usd": multi_avg_cost_per_resolved,
                "avg_latency_ms": round(sum(multi_latencies) / total_cases, 2),
                "p50_latency_ms": percentile(multi_latencies, 50),
                "p95_latency_ms": multi_p95,
                "tool_call_count": multi_tool_calls,
                "tool_error_rate": round(multi_tool_errors / max(1, multi_tool_calls), 4),
            },
            "deltas": {
                "accuracy_gain_pct_pts": round(multi_acc - mono_acc, 1),
                "duplicate_refunds_eliminated": mono_dups - multi_dups,
                "cost_per_resolved_delta_pct": round(
                    ((mono_avg_cost_per_resolved - multi_avg_cost_per_resolved) / max(1e-9, mono_avg_cost_per_resolved))
                    * 100.0,
                    1,
                )
                if mono_avg_cost_per_resolved > 0
                else 0.0,
                "p95_latency_delta_ms": round(multi_p95 - mono_p95, 2),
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
    }
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 40-scenario contact-center benchmark")
    parser.add_argument("--mode", choices=["bedrock", "deterministic"], default="deterministic")
    parser.add_argument("--model-id", default=DEFAULT_BEDROCK_MODEL_ID)
    parser.add_argument("--drop-rate", type=float, default=0.15)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--max-workers", type=int, default=3)
    parser.add_argument("--resume", action="store_true", help="Resume from existing live_bedrock_40tickets.jsonl")
    parser.add_argument("--no-write", action="store_true", help="Do not overwrite benchmarks/results.json")
    args = parser.parse_args()

    trace_path = (
        REPO_ROOT / "benchmarks" / "live_bedrock_40tickets.jsonl"
        if args.mode == "bedrock" and not args.no_write
        else None
    )
    results = run_benchmark(
        mode=args.mode,
        model_id=args.model_id,
        post_commit_drop_rate=args.drop_rate,
        seed=args.seed,
        max_workers=args.max_workers,
        trace_jsonl_path=trace_path,
        resume=args.resume,
    )

    if not args.no_write:
        out_path = REPO_ROOT / "benchmarks" / "results.json"
        out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
        print(f"Saved results -> {out_path}")
        if trace_path:
            print(f"Saved raw traces -> {trace_path}")

    s_mono = results["summary"]["single_monolithic_prompt"]
    s_multi = results["summary"]["three_agent_scoped_fastmcp"]
    print(f"=== 40-Scenario Benchmark ({args.mode} | {results['bedrock_model_id']}) ===")
    print(
        f"Single Monolithic Prompt : {s_mono['passed_cases']}/40 ({s_mono['task_resolution_accuracy_pct']}%) | "
        f"Dup Refunds: {s_mono['duplicate_refunds']} | Avg Cost/Resolved: ${s_mono['avg_cost_per_resolved_ticket_usd']:.5f} | "
        f"p95: {s_mono['p95_latency_ms']} ms"
    )
    print(
        f"3-Agent Scoped + FastMCP : {s_multi['passed_cases']}/40 ({s_multi['task_resolution_accuracy_pct']}%) | "
        f"Dup Refunds: {s_multi['duplicate_refunds']} | Drops Recovered: {s_multi['post_commit_drops_recovered_via_idempotency']} | "
        f"Avg Cost/Resolved: ${s_multi['avg_cost_per_resolved_ticket_usd']:.5f} | p95: {s_multi['p95_latency_ms']} ms"
    )

    if s_multi["duplicate_refunds"] != 0:
        raise SystemExit("CI FAILURE: 3-Agent Scoped + FastMCP produced duplicate refunds!")
    if s_multi["task_resolution_accuracy_pct"] < 90.0:
        raise SystemExit("CI FAILURE: 3-Agent Scoped + FastMCP accuracy below 90% threshold!")


if __name__ == "__main__":
    main()
