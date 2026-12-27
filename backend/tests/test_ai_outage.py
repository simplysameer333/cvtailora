"""When the AI provider is down, a run must fail visibly, never "complete" with a score of 0."""
import asyncio

import pytest
from bson import ObjectId

from services.graph.cv_build_graph import run_cv_build_graph
from services.graph.cv_score_graph import run_cv_score_graph
from services.resume_checker_service import extract_full_profile
from tests.test_graph_end_to_end import FakeGateway


class DownGateway:
    async def complete(self, **_k):
        raise RuntimeError("401 Unauthorized")


class ReviewDownGateway(FakeGateway):
    async def complete(self, *, task, **k):
        if "Category to score:" in task:
            raise RuntimeError("401 Unauthorized")
        return await super().complete(task=task, **k)


@pytest.mark.parametrize("llm", [DownGateway(), ReviewDownGateway()])
@pytest.mark.parametrize("graph", [run_cv_score_graph, run_cv_build_graph])
def test_graphs_fail_instead_of_scoring_zero(graph, llm, monkeypatch):
    from services.graph import store
    saved = []

    async def save(run, _db=None):
        saved.append(run.status)
    monkeypatch.setattr(store, "save", save)
    with pytest.raises(RuntimeError):
        asyncio.run(graph("CV text", "Job", llm=llm))
    assert saved[-1] == "failed"      # what a polling page sees


def test_cv_check_job_reports_failure_and_saves_no_score(db, monkeypatch):
    from services import cv_check_flow as flow
    alerts, instantly = [], asyncio.sleep

    async def down(*_a, **_k):
        raise RuntimeError("no quality category could be scored")

    async def alert(*a):
        alerts.append(a)
    monkeypatch.setattr(flow, "run_cv_score_graph", down)
    monkeypatch.setattr(flow, "send_error_alert", alert)
    monkeypatch.setattr(flow.asyncio, "sleep", lambda _s: instantly(0))
    db.generation_jobs.docs.append({"_id": ObjectId(), "session_id": "cvcheck:h", "status": "running"})

    async def go():
        await flow.run_cv_check_job("h", "CV text", ".pdf", None)
        await instantly(0)
    asyncio.run(go())
    assert db.generation_jobs.docs[0]["status"] == "failed"
    assert not db.cv_check_results.docs and len(alerts) == 1


@pytest.mark.parametrize("phone", ["07700 900123", "+44 7700 900123", "(020) 7946 0958", "555-123-4567"])
def test_phone_keeps_every_digit(phone):
    assert extract_full_profile(f"Jane Doe\n{phone} | London\n2013-2016")["phone"] == phone
