"""Shadow-mode copy of every AI call for the hosted guardrail (guradrail-framework).

The texts of a call are sent for checking in the background, and its decisions show
on the guardrail's dashboard. Nothing here changes, delays or fails an AI call: when
the guardrail is slow, down or refuses the key, CVTailora carries on. Off until
GUARDRAIL_URL and GUARDRAIL_KEY are set.
"""
import asyncio
import inspect
import logging
import re
import uuid
from contextvars import ContextVar
from typing import Optional

import httpx

from config import settings

logger = logging.getLogger("cvtailora.guardrail")

# Checks waiting at once; beyond it new ones are dropped, so a guardrail that hangs can't fill memory.
_MAX_WAITING = 200
# A check takes milliseconds, or a few seconds with the guardrail's AI review on.
_TIMEOUT_SECONDS = 20

# Every prompt puts the job advert under one of these headings. It is third-party text,
# so it is checked as such; the rest of the prompt is checked as the user's input.
_JOB_SECTION = re.compile(r"^(?:## |=== TARGET )JOB DESCRIPTION.*\n((?:(?!## |=== ).*(?:\n|\Z))*)", re.MULTILINE)

# (trace id, texts already sent) of the current CV Score or Build: its calls share one
# trace on the dashboard, and the CV they all carry is checked once.
_run: ContextVar[Optional[tuple[str, set]]] = ContextVar("guardrail_run", default=None)
_waiting: set[asyncio.Task] = set()
_client: Optional[httpx.AsyncClient] = None
_failing = False


def enabled() -> bool:
    return bool(settings.guardrail_url and settings.guardrail_key)


def start_run(run_id: str) -> None:
    _run.set((run_id, set()))


def watch(prompt_parts: list[str], answer: str) -> None:
    """Send one finished AI call for checking and return at once."""
    if not enabled():
        return
    trace, sent = _run.get() or (uuid.uuid4().hex, set())
    texts = []
    for part in prompt_parts:
        texts += [("RETRIEVAL", job, {"provenance": "third_party"}) for job in _JOB_SECTION.findall(part)]
        texts.append(("INPUT", _JOB_SECTION.sub("", part), {}))
    texts.append(("OUTPUT", answer, {}))
    for direction, text, attributes in texts:
        if not text.strip() or (direction, text) in sent:
            continue
        sent.add((direction, text))
        if len(_waiting) >= _MAX_WAITING:
            logger.warning("[guardrail] too many checks waiting, one was dropped")
            continue
        task = asyncio.create_task(_check({"direction": direction, "content": text, "traceId": trace,
                                           "attributes": attributes}))
        _waiting.add(task)
        task.add_done_callback(_waiting.discard)


async def _check(body: dict) -> None:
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
    except Exception as exc:
        # Once per outage, and only the kind of error: never the text or the key.
        if not _failing:
            status = getattr(getattr(exc, "response", None), "status_code", "")
            logger.warning("[guardrail] checks are failing: %s %s", type(exc).__name__, status)
        _failing = True


def watch_llm_call() -> None:
    """Also watch the AI calls that do not use the gateway. All of them, LangChain's included, go
    through this one library method, so no feature has to remember to do it."""
    from anthropic.resources.messages import AsyncMessages
    original = AsyncMessages.create

    async def create(self, *args, **kwargs):
        response = await original(self, *args, **kwargs)
        try:
            message = response.parse() if hasattr(response, "parse") else response  # LangChain asks for the raw response
            if inspect.isawaitable(message):
                message = await message
            parts = []
            for m in kwargs.get("messages") or []:
                content = m["content"]
                parts += [content] if isinstance(content, str) else [b["text"] for b in content if b.get("type") == "text"]
            watch(parts, "\n".join(b.text for b in message.content if b.type == "text"))
        except Exception as exc:
            logger.warning("[guardrail] an AI call was not checked: %s", type(exc).__name__)
        return response

    AsyncMessages.create = create
