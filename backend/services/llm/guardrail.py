"""Checks every AI call with the hosted guardrail (guradrail-framework).

GUARDRAIL_MODE=shadow (default): a copy of the texts is checked in the background and
nothing changes for the user. GUARDRAIL_MODE=enforce: the call also waits for the
decision, and a text the guardrail blocks raises GuardrailStopped. What is blocked is
chosen on the guardrail's dashboard. A text it only holds goes through and is logged, and
a guardrail that is slow, down or refuses the key never stops an AI call. Off until GUARDRAIL_URL and GUARDRAIL_KEY are set,
and with GUARDRAIL_CHECKS_ENABLED=false.
"""
import asyncio
import logging
import re
import uuid
from contextvars import ContextVar
from typing import Optional

import httpx
from fastapi import HTTPException

from config import settings
from services import tracing

logger = logging.getLogger("cvtailora.guardrail")

# Checks waiting at once; beyond it new ones are dropped, so a guardrail that hangs can't fill memory.
_MAX_WAITING = 200
# A check takes milliseconds, or with the guardrail's AI review up to about 6 seconds (measured 2026-12-29).
_TIMEOUT_SECONDS = 20
# The longest a user waits for a decision in enforce mode; after it the AI call goes on unchecked.
_MAX_DECISION_SECONDS = 10
# The address the website shows (frontend/src/lib/config.ts); settings.support_email is where our own alerts go.
_SUPPORT = "support@cvtailora.com"

# Every prompt puts the job advert under one of these headings. It is third-party text,
# so it is checked as such; the rest of the prompt is checked as the user's input.
_JOB_SECTION = re.compile(r"^(?:## |=== TARGET )JOB DESCRIPTION.*\n((?:(?!## |=== ).*(?:\n|\Z))*)", re.MULTILINE)

# (trace id, checks already sent) of the current CV Score or Build: its calls share one
# trace on the dashboard, and the CV they all carry is checked once.
_run: ContextVar[Optional[tuple[str, dict]]] = ContextVar("guardrail_run", default=None)
_waiting: set[asyncio.Task] = set()
_client: Optional[httpx.AsyncClient] = None
_failing = False


class GuardrailStopped(HTTPException):
    """The guardrail stopped a text. A 4xx, so jobs report it instead of retrying."""

    def __init__(self, reference: str) -> None:
        super().__init__(422, "Our safety check found a problem in what you tried, so we stopped it. Please remove "
                              "any instructions to an AI, commands or passwords from your CV and the job advert, "
                              f"then try again. For help, contact {_SUPPORT} and quote {reference}.")


def enabled() -> bool:
    return bool(settings.guardrail_checks_enabled and settings.guardrail_url and settings.guardrail_key)


def start_run(run_id: str) -> None:
    _run.set((tracing.trace_id() or run_id, {}))


def current_run() -> tuple[str, dict]:
    """Checks and steps of one request share an id, so the dashboard shows them together."""
    return _run.get() or (tracing.trace_id() or uuid.uuid4().hex, {})


def check_prompt(run: tuple[str, dict], parts: list[str]) -> list[asyncio.Task]:
    texts = []
    for part in parts:
        texts += [("RETRIEVAL", job, {"provenance": "third_party"}) for job in _JOB_SECTION.findall(part)]
        texts.append(("INPUT", _JOB_SECTION.sub("", part), {}))
    return _send(run, texts)


def check_answer(run: tuple[str, dict], answer: str) -> list[asyncio.Task]:
    return _send(run, [("OUTPUT", answer, {})])


def _send(run: tuple[str, dict], texts: list[tuple[str, str, dict]]) -> list[asyncio.Task]:
    """Start the checks and return at once."""
    if not enabled():
        return []
    trace, sent = run
    tasks = []
    for direction, text, attributes in texts:
        if not text.strip():
            continue
        task = sent.get((direction, text))
        if task is None:
            if len(_waiting) >= _MAX_WAITING:
                logger.warning("[guardrail] too many checks waiting, one was dropped")
                continue
            task = asyncio.create_task(_check({"direction": direction, "content": text, "traceId": trace,
                                               "attributes": attributes}))
            sent[(direction, text)] = task
            _waiting.add(task)
            task.add_done_callback(_waiting.discard)
        tasks.append(task)
    return tasks


async def stop_if_blocked(run: tuple[str, dict], checks: list[asyncio.Task]) -> None:
    """In enforce mode, wait for these checks and raise if one of the texts must not go on."""
    if settings.guardrail_mode != "enforce" or not checks:
        return
    done, late = await asyncio.wait(checks, timeout=_MAX_DECISION_SECONDS)
    if late:
        logger.warning("[guardrail] no decision in time, the AI call goes on")
    if any(task.result() == "BLOCKED" for task in done):
        # The user quotes the start of the trace id; support finds the whole one here and on the dashboard.
        logger.warning("[guardrail] stopped a request: %s", run[0])
        raise GuardrailStopped(run[0][:8])


async def _check(body: dict) -> str:
    """The guardrail's decision, or "" when there is none."""
    global _client, _failing
    headers = {"Authorization": f"Bearer {settings.guardrail_key}"}
    if settings.guardrail_project:
        headers["X-Guardrail-Project"] = settings.guardrail_project
    try:
        if _client is None:
            _client = httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)
        resp = await _client.post(f"{settings.guardrail_url.rstrip('/')}/v1/check", json=body, headers=headers)
        resp.raise_for_status()
        _failing = False
        decision = resp.json()
        if decision.get("outcome") == "HELD":
            # Held means nobody decided: the AI review was unsure, gave no answer or reached its daily
            # limit. Only a sure block may stop a user. The log never holds the text.
            logger.warning("[guardrail] held, but let through: %s %s %s", body["traceId"], body["direction"],
                           [(f.get("ruleId"), f.get("message")) for f in decision.get("findings", [])])
        return decision.get("outcome", "")
    except Exception as exc:
        # Once per outage, and only the kind of error: never the text or the key.
        if not _failing:
            status = getattr(getattr(exc, "response", None), "status_code", "")
            logger.warning("[guardrail] checks are failing: %s %s", type(exc).__name__, status)
        _failing = True
        return ""
