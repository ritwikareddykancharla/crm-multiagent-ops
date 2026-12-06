"""Langfuse & OpenTelemetry per-ticket instrumentation.

Groups every agent hop and FastMCP tool execution under ``session_id = ticket_id``.
When ``LANGFUSE_PUBLIC_KEY`` and ``LANGFUSE_SECRET_KEY`` are configured, spans are
forwarded to Langfuse via the ``langfuse.Langfuse`` SDK; otherwise structured
OpenTelemetry-compatible JSON spans are captured in-process for API responses,
benchmark artifacts, and CI assertions.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

try:
    from langfuse import Langfuse
except ImportError:  # pragma: no cover - optional in slim Lambda runtime
    Langfuse = None  # type: ignore[assignment]


DEFAULT_BEDROCK_MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"

# AWS Bedrock on-demand pricing (USD per 1M tokens, us-west-2)
MODEL_PRICING_USD_PER_1M: Dict[str, Dict[str, float]] = {
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": {"input": 1.00, "output": 5.00},
    "anthropic.claude-haiku-4-5-20251001-v1:0": {"input": 1.00, "output": 5.00},
    "deterministic-policy-engine": {"input": 0.0, "output": 0.0},
}


def compute_token_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    pricing = MODEL_PRICING_USD_PER_1M.get(model, {"input": 1.00, "output": 5.00})
    cost = (input_tokens / 1_000_000.0) * pricing["input"] + (
        output_tokens / 1_000_000.0
    ) * pricing["output"]
    return round(cost, 6)


_LANGFUSE_CLIENT: Optional[Any] = None


def _get_langfuse_client() -> Optional[Any]:
    global _LANGFUSE_CLIENT
    if _LANGFUSE_CLIENT is not None:
        return _LANGFUSE_CLIENT
    if Langfuse is None:
        return None
    pub = os.getenv("LANGFUSE_PUBLIC_KEY")
    sec = os.getenv("LANGFUSE_SECRET_KEY")
    if not pub or not sec:
        return None
    try:
        _LANGFUSE_CLIENT = Langfuse(
            public_key=pub,
            secret_key=sec,
            host=os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL"),
        )
    except Exception:
        _LANGFUSE_CLIENT = None
    return _LANGFUSE_CLIENT


@dataclass
class SpanRecord:
    span_id: str
    trace_id: str
    session_id: str
    parent_span_id: Optional[str]
    name: str
    kind: str  # "agent_generation" | "mcp_tool" | "handoff"
    model: Optional[str]
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: float
    status: str  # "ok" | "retried_post_commit_drop" | "idempotent_replay" | "error"
    attributes: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TraceSummary:
    trace_id: str
    session_id: str
    ticket_id: str
    pipeline: str
    model_id: str
    total_input_tokens: int
    total_output_tokens: int
    total_tokens: int
    total_cost_usd: float
    total_latency_ms: float
    tool_call_count: int
    tool_retry_count: int
    tool_error_count: int
    tool_error_rate: float
    post_commit_drops_recovered: int
    idempotent_replay_count: int
    langfuse_export_mode: str
    spans: List[Dict[str, Any]]


class LangfuseTicketTracer:
    """Collects Langfuse + OTel spans for a single contact-center ticket (``session_id = ticket_id``)."""

    def __init__(
        self,
        ticket_id: str,
        pipeline: str,
        *,
        model_id: str = DEFAULT_BEDROCK_MODEL_ID,
    ) -> None:
        self.trace_id = f"lf-{uuid.uuid4().hex[:16]}"
        self.session_id = ticket_id
        self.ticket_id = ticket_id
        self.pipeline = pipeline
        self.model_id = model_id
        self.spans: List[SpanRecord] = []
        self.tool_call_count = 0
        self.tool_retry_count = 0
        self.tool_error_count = 0
        self.post_commit_drops_recovered = 0
        self.idempotent_replay_count = 0
        self._started = time.perf_counter()
        self._lf_client = _get_langfuse_client()
        self.export_mode = "langfuse-sdk-live" if self._lf_client is not None else "structured-otel-json"

    def _emit_langfuse_observation(self, span: SpanRecord) -> None:
        if self._lf_client is None:
            return
        try:
            obs_type = "generation" if span.kind == "agent_generation" else "tool"
            obs = self._lf_client.start_observation(
                name=span.name,
                as_type=obs_type,
                model=span.model,
                metadata={
                    "session_id": self.session_id,
                    "ticket_id": self.ticket_id,
                    "pipeline": self.pipeline,
                    "status": span.status,
                    "cost_usd": span.cost_usd,
                    "latency_ms": span.latency_ms,
                    **span.attributes,
                },
            )
            if span.kind == "agent_generation":
                obs.update(
                    usage_details={
                        "input": span.input_tokens,
                        "output": span.output_tokens,
                        "total": span.input_tokens + span.output_tokens,
                    }
                )
            obs.end()
        except Exception:
            # Telemetry must never break production ticket resolution
            pass

    def record_generation(
        self,
        *,
        name: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: float,
        parent_span_id: Optional[str] = None,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> SpanRecord:
        cost = compute_token_cost_usd(model, input_tokens, output_tokens)
        span = SpanRecord(
            span_id=f"sp-{uuid.uuid4().hex[:8]}",
            trace_id=self.trace_id,
            session_id=self.session_id,
            parent_span_id=parent_span_id,
            name=name,
            kind="agent_generation",
            model=model,
            input_tokens=int(input_tokens),
            output_tokens=int(output_tokens),
            cost_usd=cost,
            latency_ms=round(float(latency_ms), 2),
            status="ok",
            attributes={
                "langfuse.session.id": self.session_id,
                "langfuse.observation.type": "generation",
                "gen_ai.system": "aws.bedrock",
                "gen_ai.request.model": model,
                "gen_ai.usage.input_tokens": int(input_tokens),
                "gen_ai.usage.output_tokens": int(output_tokens),
                **(attributes or {}),
            },
        )
        self.spans.append(span)
        self._emit_langfuse_observation(span)
        return span

    def record_tool_span(
        self,
        *,
        tool_name: str,
        latency_ms: float,
        status: str,
        idempotency_key: Optional[str] = None,
        attempt: int = 1,
        parent_span_id: Optional[str] = None,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> SpanRecord:
        self.tool_call_count += 1
        if status == "retried_post_commit_drop":
            self.tool_retry_count += 1
            self.tool_error_count += 1
        elif status == "error":
            self.tool_error_count += 1
        elif status == "idempotent_replay":
            self.idempotent_replay_count += 1
            self.post_commit_drops_recovered += 1

        span = SpanRecord(
            span_id=f"sp-{uuid.uuid4().hex[:8]}",
            trace_id=self.trace_id,
            session_id=self.session_id,
            parent_span_id=parent_span_id,
            name=f"fastmcp.{tool_name}",
            kind="mcp_tool",
            model=None,
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
            latency_ms=round(float(latency_ms), 2),
            status=status,
            attributes={
                "langfuse.session.id": self.session_id,
                "langfuse.observation.type": "tool",
                "mcp.tool.name": tool_name,
                "mcp.tool.attempt": attempt,
                "mcp.tool.idempotency_key": idempotency_key or "none",
                **(attributes or {}),
            },
        )
        self.spans.append(span)
        self._emit_langfuse_observation(span)
        return span

    def finalize(self, *, wall_clock_ms: Optional[float] = None) -> TraceSummary:
        total_in = sum(s.input_tokens for s in self.spans)
        total_out = sum(s.output_tokens for s in self.spans)
        total_cost = round(sum(s.cost_usd for s in self.spans), 6)
        span_sum_ms = round(sum(s.latency_ms for s in self.spans), 2)
        elapsed_ms = (
            span_sum_ms
            if span_sum_ms > 0.0
            else (
                round(float(wall_clock_ms), 2)
                if wall_clock_ms is not None
                else round((time.perf_counter() - self._started) * 1000.0, 2)
            )
        )
        err_rate = round(
            self.tool_error_count / float(self.tool_call_count), 4
        ) if self.tool_call_count > 0 else 0.0

        return TraceSummary(
            trace_id=self.trace_id,
            session_id=self.session_id,
            ticket_id=self.ticket_id,
            pipeline=self.pipeline,
            model_id=self.model_id,
            total_input_tokens=total_in,
            total_output_tokens=total_out,
            total_tokens=total_in + total_out,
            total_cost_usd=total_cost,
            total_latency_ms=elapsed_ms,
            tool_call_count=self.tool_call_count,
            tool_retry_count=self.tool_retry_count,
            tool_error_count=self.tool_error_count,
            tool_error_rate=err_rate,
            post_commit_drops_recovered=self.post_commit_drops_recovered,
            idempotent_replay_count=self.idempotent_replay_count,
            langfuse_export_mode=self.export_mode,
            spans=[asdict(s) for s in self.spans],
        )


__all__ = [
    "DEFAULT_BEDROCK_MODEL_ID",
    "MODEL_PRICING_USD_PER_1M",
    "SpanRecord",
    "TraceSummary",
    "LangfuseTicketTracer",
    "compute_token_cost_usd",
]
