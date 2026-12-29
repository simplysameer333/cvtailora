"""Unit tests for the LLM gateway (services/llm/gateway.py).

Pure helpers are tested directly. `complete()` is tested against an httpx
MockTransport so no network or API key is exercised — it verifies the request
shape (cache breakpoints on system + shared context, plain task suffix) and the
usage/cost parsing.
"""
import asyncio
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
import pytest

from config import settings
from services.llm.gateway import LLMGateway, _parse_usage, _pricing, estimate_cost, use_tier


def test_pricing_matches_by_substring():
    assert _pricing("anthropic/claude-sonnet-4.5")["in"] == 3.00
    assert _pricing("anthropic/claude-3.5-haiku")["in"] == 1.00
    assert _pricing("anthropic/claude-opus-4.1")["in"] == 15.00
    # unknown slug -> sonnet default economics
    assert _pricing("some/unknown-model")["in"] == 3.00


def test_estimate_cost_bills_cached_tokens_cheaply():
    # 1000 fresh input @ $3/M, 500 output @ $15/M
    base = estimate_cost("sonnet", 1000, 500)
    assert round(base, 6) == round((1000 * 3 + 500 * 15) / 1_000_000, 6)
    # cached reads are ~0.1x input, so a cached call costs less than a fresh one
    cached = estimate_cost("sonnet", 0, 500, cache_read=1000)
    assert cached < base


def test_parse_usage_splits_fresh_from_cached():
    usage = {
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "prompt_tokens_details": {"cached_tokens": 600},
        "cache_creation_input_tokens": 100,
    }
    fresh, out, cread, cwrite = _parse_usage(usage)
    assert fresh == 300          # 1000 - 600 read - 100 write
    assert out == 200
    assert cread == 600
    assert cwrite == 100


def test_parse_usage_handles_missing_details():
    fresh, out, cread, cwrite = _parse_usage({"prompt_tokens": 50, "completion_tokens": 10})
    assert (fresh, out, cread, cwrite) == (50, 10, 0, 0)


def test_complete_builds_cached_prefix_and_parses_usage(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "hello world"}}],
            "usage": {
                "prompt_tokens": 500, "completion_tokens": 40,
                "prompt_tokens_details": {"cached_tokens": 400},
            },
        })

    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(settings, "primary_model", "anthropic/claude-sonnet-4.5")
    monkeypatch.setattr(settings, "graph_dev_mode", False)  # use primary_model, not dev

    g = LLMGateway()
    g._client = httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                  base_url=settings.openrouter_base_url)

    async def _run():
        use_tier("pro")
        r = await g.complete(system="SYS", cached_context="SHARED CORPUS",
                             task="do X", max_tokens=256)
        await g.aclose()
        return r

    result = asyncio.run(_run())

    # Request shape: system carries a cache breakpoint; user has a cached shared
    # block followed by a plain (uncached) task block.
    body = captured["body"]
    assert captured["auth"] == "Bearer test-key"
    assert body["models"] == ["anthropic/claude-sonnet-4.5"]
    assert body["provider"] == {"data_collection": "deny"}   # CVs never go to a provider that trains on them
    assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    user_parts = body["messages"][1]["content"]
    assert user_parts[0]["cache_control"] == {"type": "ephemeral"}   # shared corpus cached
    assert user_parts[0]["text"] == "SHARED CORPUS"
    assert "cache_control" not in user_parts[1]                       # task NOT cached
    assert user_parts[1]["text"] == "do X"

    # Usage parsing: 500 prompt - 400 cached = 100 fresh input.
    assert result.text == "hello world"
    assert result.input_tokens == 100
    assert result.cache_read_tokens == 400
    assert result.output_tokens == 40
    assert result.cost_usd > 0


def test_complete_requires_api_key(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_api_key", "")
    g = LLMGateway()
    try:
        asyncio.run(g.complete(system="s", task="t"))
        assert False, "expected RuntimeError for missing key"
    except RuntimeError as exc:
        assert "OPENROUTER_API_KEY" in str(exc)



def _asked(monkeypatch, tier, statuses=(200,), usage=None, **call):
    """One gateway call for a user on `tier`; returns (request bodies, result)."""
    bodies, answers = [], list(statuses)

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(answers.pop(0), json={"model": "used/model", "choices": [{"message": {"content": "ok"}}], "usage": usage or {}})
    monkeypatch.setattr(settings, "openrouter_api_key", "k")
    monkeypatch.setattr(settings, "graph_dev_mode", False)
    instantly = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _s: instantly(0))
    g = LLMGateway()
    g._client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://ai.test")

    async def go():
        if tier:
            use_tier(tier)
        return await g.complete(system="s", task="t", **call)
    return bodies, asyncio.run(go())


@pytest.mark.parametrize("tier", [None, "free"])
def test_free_users_and_guests_never_get_the_asked_for_paid_model(monkeypatch, tier):
    bodies, _ = _asked(monkeypatch, tier, model=settings.writing_model, max_tokens=3500)
    assert bodies[0]["max_tokens"] > 3500   # room to think, or long answers are cut off
    assert bodies[0]["models"] == settings.free_models.split(",") and bodies[0]["models"][0].endswith(":free")
    assert settings.writing_model not in bodies[0]["models"]


@pytest.mark.parametrize("tier", ["plus", "pro"])
def test_paying_users_get_the_asked_for_model(monkeypatch, tier):
    assert _asked(monkeypatch, tier, model=settings.writing_model)[0][0]["models"] == [settings.writing_model]


def test_busy_provider_is_tried_again_and_refusals_are_not(monkeypatch):
    bodies, result = _asked(monkeypatch, "pro", statuses=(429, 503, 200))
    assert len(bodies) == 3 and result.text == "ok"
    with pytest.raises(httpx.HTTPStatusError):
        _asked(monkeypatch, "pro", statuses=(401, 200))


def test_cost_is_what_openrouter_charged(monkeypatch):
    _, result = _asked(monkeypatch, "free", usage={"prompt_tokens": 1000, "completion_tokens": 1000, "cost": 0.0})
    assert result.cost_usd == 0.0 and result.model == "used/model"


def test_no_ai_call_bypasses_the_gateway():
    """Every AI call must go through the gateway: it is what checks, prices and limits them."""
    backend = Path(__file__).parent.parent
    direct = re.compile(r"^\s*(?:from|import) (?:anthropic|openai|google\.genai|google\.generativeai|langchain\w*)\b"
                        r"|api\.anthropic\.com|api\.openai\.com|openrouter\.ai/api", re.MULTILINE)
    found = [str(p.relative_to(backend)) for folder in ("routers", "services", "dependencies", "models")
             for p in (backend / folder).rglob("*.py") if direct.search(p.read_text(encoding="utf-8"))]
    assert found == []


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
