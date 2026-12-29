"""Per-request LLM telemetry — call count, token usage, and estimated cost.

A resume generation fans out into many LLM calls (1 job-analyzer + per cycle:
1 generator + N evaluators, across up to several refine cycles). To answer
"how many calls / how much did this cost" we accumulate usage for every call in
the request and summarise it once at the end.

Design
------
- A contextvar holds a per-request list of call records. asyncio.gather copies
  the context into each child task but the *list object* is shared, so usage
  recorded inside concurrently-gathered evaluators still lands in the same
  bucket. start_capture() resets it at the top of a request.
- record() is called right after each agent's gateway call with its LLMResult.
- summary() collapses the bucket into a flat dict suitable for logging, session
  persistence, and the admin audit log.
"""
from __future__ import annotations
import contextvars

from services.llm.gateway import LLMResult

_calls: contextvars.ContextVar = contextvars.ContextVar("llm_calls", default=None)


def start_capture() -> None:
    """Begin a fresh per-request capture. Call once before the pipeline runs."""
    _calls.set([])


def record(agent: str, result: LLMResult) -> None:
    """Record one gateway call's usage + cost into the active capture (no-op if none)."""
    bucket = _calls.get()
    if bucket is None:
        return
    bucket.append({
        "agent": agent,
        "model": result.model,
        "input_tokens": result.input_tokens + result.cache_read_tokens + result.cache_write_tokens,
        "output_tokens": result.output_tokens,
        "cache_read_tokens": result.cache_read_tokens,
        "cache_creation_tokens": result.cache_write_tokens,
        "cost_usd": result.cost_usd,
    })


def summary() -> dict:
    """Collapse the capture into totals for logging / audit / persistence."""
    bucket = _calls.get() or []
    return {
        "llm_calls": len(bucket),
        "input_tokens": sum(c["input_tokens"] for c in bucket),
        "output_tokens": sum(c["output_tokens"] for c in bucket),
        "cache_read_tokens": sum(c["cache_read_tokens"] for c in bucket),
        "est_cost_usd": round(sum(c["cost_usd"] for c in bucket), 4),
        "calls": bucket,
    }
