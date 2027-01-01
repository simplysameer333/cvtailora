"""The steps of each AI run reach the guardrail's dashboard: complete, under one id, and without any text."""
import ast
import asyncio
import json
from pathlib import Path

import httpx
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from config import settings
from services import cv_check_flow, tracing
from services.graph.cv_build_graph import run_cv_build_graph
from services.graph.cv_score_graph import run_cv_score_graph
from services.llm import guardrail
from services.llm.gateway import LLMGateway
from tests.test_graph_end_to_end import _fake_reply

CV = "Jane Secretname, jane@private.example. Built APIs."
JOB = "Python engineer wanted at Hiddencorp."


@pytest.fixture
def steps(monkeypatch):
    """Tracing switched on; returns a function that gives the finished steps."""
    for name, value in {"guardrail_evals_enabled": True, "guardrail_url": "http://guardrail.test",
                        "guardrail_key": "k", "guardrail_checks_enabled": False, "openrouter_api_key": "k"}.items():
        monkeypatch.setattr(settings, name, value)
    memory = InMemorySpanExporter()
    tracing.start(memory)

    def finished():
        tracing._provider.force_flush()
        return memory.get_finished_spans()
    yield finished
    tracing.stop()


def _gateway(monkeypatch, answer=None):
    """The real gateway over a pretend OpenRouter."""
    def reply(request):
        user = json.loads(request.content)["messages"][1]["content"]
        text = _fake_reply(user[-1]["text"], user[0]["text"])
        return httpx.Response(200, json={
            "model": "model-b", "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 60}}})
    gateway = LLMGateway()
    gateway._client = httpx.AsyncClient(transport=httpx.MockTransport(answer or reply), base_url="http://ai.test")
    return gateway


async def _score(gateway, **kwargs):
    with tracing.step("Score a CV"):
        return await run_cv_score_graph(CV, JOB, persist=False, llm=gateway, **kwargs)


def test_one_run_is_one_tree_without_any_text(steps, monkeypatch):
    asyncio.run(_score(_gateway(monkeypatch), pass_threshold=95, max_iterations=2))
    done = steps()
    ids = {s.context.span_id: s for s in done}
    assert len({s.context.trace_id for s in done}) == 1
    assert [s.name for s in done if s.parent is None] == ["Score a CV"]
    assert all(s.parent is None or s.parent.span_id in ids for s in done), "no step is lost"
    assert {"Score Skills", "Update (refine)", "Verification Agent"} <= {s.name for s in done}
    assert all(ids[s.parent.span_id].name != "Score a CV" for s in done if s.name == "chat"), "each AI call is in its step"
    sent = " ".join(s.to_json() for s in done)
    for private in ("Secretname", "private.example", "Hiddencorp", "Quantify impact"):
        assert private not in sent


def test_an_ai_call_says_its_model_and_tokens(steps, monkeypatch):
    asyncio.run(_gateway(monkeypatch).complete(system="s", task="t", model="model-a"))
    about = dict(steps()[0].attributes)
    assert about["gen_ai.operation.name"] == "chat"
    assert about["gen_ai.response.model"] == "model-b"
    assert (about["gen_ai.usage.input_tokens"], about["gen_ai.usage.cache_read.input_tokens"],
            about["gen_ai.usage.output_tokens"]) == (100, 60, 20)


def test_a_failed_step_says_only_what_kind_of_error(steps):
    async def go():
        with pytest.raises(ValueError):
            with tracing.step("Read the file"):
                raise ValueError(f"cannot read {CV}")
    asyncio.run(go())
    (only,) = steps()
    assert only.attributes["error.type"] == "ValueError"
    assert not only.status.is_ok and "Secretname" not in only.to_json()


def test_a_job_that_hides_its_error_is_still_marked(steps, monkeypatch):
    async def stopped(*_):
        raise guardrail.GuardrailStopped("abc")

    async def nothing(*_):
        return None
    monkeypatch.setattr(cv_check_flow, "_cv_check_body", stopped)
    monkeypatch.setattr(cv_check_flow, "get_db", lambda: None)
    monkeypatch.setattr(cv_check_flow.jobs, "fail", nothing)
    asyncio.run(cv_check_flow.run_cv_check_job("hash", CV, "pdf", None))
    (job,) = steps()
    assert (job.name, job.attributes["error.type"], job.status.is_ok) == ("Score a CV", "GuardrailStopped", False)


def test_checks_and_steps_share_one_id(steps):
    async def go():
        with tracing.step("Build a CV"):
            guardrail.start_run("id-of-the-run")
            return guardrail.current_run()[0]
    used = asyncio.run(go())
    assert used == f"{steps()[0].context.trace_id:032x}"


@pytest.mark.parametrize("name, value", [("guardrail_evals_enabled", False), ("guardrail_key", "")])
def test_off_changes_nothing(monkeypatch, name, value):
    for key, on in {"guardrail_evals_enabled": True, "guardrail_url": "http://g.test", "guardrail_key": "k",
                    "openrouter_api_key": "k", name: value}.items():
        monkeypatch.setattr(settings, key, on)
    monkeypatch.setattr(settings, "guardrail_checks_enabled", False)
    tracing.start()
    assert tracing._provider is None

    async def go():
        with tracing.step("Build a CV"):
            assert tracing.trace_id() is None
            guardrail.start_run("id-of-the-run")
            assert guardrail.current_run()[0] == "id-of-the-run"
        return await run_cv_build_graph(CV, JOB, persist=False, llm=_gateway(monkeypatch), max_iterations=1)
    assert asyncio.run(go()).status == "completed"


def test_every_ai_feature_has_a_name():
    """A new function that calls the AI needs @traced, or its request shows as a bare "chat"."""
    root = Path(__file__).parent.parent
    missing = []
    for file in [*(root / "services").rglob("*.py"), *(root / "routers").rglob("*.py")]:
        for fn in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(fn, ast.AsyncFunctionDef) and "gateway.complete(" in ast.unparse(fn) \
                    and not any("traced(" in ast.unparse(d) for d in fn.decorator_list):
                missing.append(f"{file.name}: {fn.name}")
    assert missing == []
