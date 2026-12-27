"""Shared API-test fixtures: the real FastAPI app over a tiny in-memory Mongo fake.

Settings are fixed BEFORE config is imported so a developer's .env can never
point these tests at a real database, provider or auth bypass.
"""
import os

os.environ.update({
    "MONGODB_URI": "mongodb://invalid.localhost/test", "ANTHROPIC_API_KEY": "test",
    "OPENROUTER_API_KEY": "", "BREVO_API_KEY": "", "RAPIDAPI_KEY": "", "LANGSMITH_API_KEY": "",
    "JWT_SECRET": "test-secret-that-is-at-least-32-bytes", "DEV_BYPASS_AUTH": "false",
    "GOOGLE_CLIENT_ID": "test-client-id",
})

from types import SimpleNamespace

import pytest
from bson import ObjectId


class FakeCollection:
    """Equality filters and $set/$inc only — enough for route tests."""

    def __init__(self):
        self.docs: list[dict] = []

    @staticmethod
    def _match(doc, query):
        def ok(value, want):
            if isinstance(want, dict) and "$in" in want:
                return value in want["$in"]
            return value == want
        return all(ok(doc.get(k), v) for k, v in query.items())

    def find(self, query=None, *_a, **_k):
        docs = [dict(d) for d in self.docs if self._match(d, query or {})]

        async def to_list(_n=None):
            return docs
        return SimpleNamespace(to_list=to_list)

    async def delete_many(self, query):
        before = len(self.docs)
        self.docs[:] = [d for d in self.docs if not self._match(d, query)]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    async def delete_one(self, query):
        for i, d in enumerate(self.docs):
            if self._match(d, query):
                del self.docs[i]
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def find_one(self, query=None, *_a, **_k):
        return next((dict(d) for d in self.docs if self._match(d, query or {})), None)

    async def insert_one(self, doc):
        doc.setdefault("_id", ObjectId())
        self.docs.append(dict(doc))
        return SimpleNamespace(inserted_id=doc["_id"])

    async def update_one(self, query, update, upsert=False):
        for d in self.docs:
            if self._match(d, query):
                break
        else:
            if not upsert:
                return SimpleNamespace(matched_count=0, modified_count=0)
            d = {**query, **update.get("$setOnInsert", {})}
            d.setdefault("_id", ObjectId())
            self.docs.append(d)
        d.update(update.get("$set", {}))
        for k, v in update.get("$inc", {}).items():
            d[k] = d.get(k, 0) + v
        return SimpleNamespace(matched_count=1, modified_count=1)

    async def find_one_and_update(self, query, update, upsert=False, **_k):
        await self.update_one(query, update, upsert)
        return await self.find_one(query)


class FakeDB:
    def __init__(self):
        self._cols: dict[str, FakeCollection] = {}

    def __getitem__(self, name):
        return self._cols.setdefault(name, FakeCollection())

    __getattr__ = __getitem__


def api_routes() -> list[tuple[str, object]]:
    """(path, route) for every endpoint, including those inside included routers."""
    from fastapi.routing import APIRoute, iter_route_contexts
    import main
    found = [(c.path, c.original_route) for c in iter_route_contexts(main.app.routes)
             if isinstance(c.original_route, APIRoute)]
    # Guard the guards: if this ever lists nothing, "all routes are protected" is vacuous.
    assert len(found) > 100
    return found


@pytest.fixture
def db(monkeypatch):
    import database
    fake = FakeDB()
    monkeypatch.setattr(database, "db", fake)
    return fake


@pytest.fixture
def client(db):
    from fastapi.testclient import TestClient
    import main
    # Not used as a context manager: startup would connect to Mongo.
    return TestClient(main.app)


@pytest.fixture
def make_user(db):
    """Insert a user; returns (user_doc, auth_headers)."""
    from services.auth_service import create_access_token

    def _make(**fields):
        user = {"_id": ObjectId(), "email": f"{ObjectId()}@example.com", "name": "Test",
                "tier": "free", "is_active": True, **fields}
        db.users.docs.append(user)
        token = create_access_token(str(user["_id"]), user["email"], user["tier"])
        return user, {"Authorization": f"Bearer {token}"}

    return _make
