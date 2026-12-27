"""Builder sessions hold a CV and contact details — only their owner may use them."""
import inspect

import pytest
from bson import ObjectId

from database import random_id


def _session(db, owner=None):
    doc = {"_id": random_id(), "user_id": owner, "user_profile": {"full_name": "Victim"},
           "generated_resume": {"summary": "original"}}
    db.sessions.docs.append(doc)
    return str(doc["_id"])


def test_every_session_route_is_gated():
    import main
    from dependencies.auth import require_session_access
    unprotected = [
        f"{sorted(r.methods)} {r.path}" for r in main.app.routes
        if "session_id" in inspect.signature(getattr(r, "endpoint", lambda: 0)).parameters
        and require_session_access not in [d.call for d in r.dependant.dependencies]
    ]
    assert unprotected == []


def test_owner_only(client, db, make_user):
    owner, mine = make_user()
    _, other = make_user(tier="pro")
    sid = _session(db, owner["_id"])
    read = f"/api/profile/session?session_id={sid}"
    write = f"/api/sessions/{sid}/resume"
    assert client.get(read, headers=mine).status_code == 200
    assert client.get(read).status_code == 401
    assert client.get(read, headers=other).status_code == 404
    assert client.put(write, json={"summary": "x"}).status_code == 401
    assert client.put(write, json={"summary": "x"}, headers=other).status_code == 404
    assert client.post("/api/account/resumes/from-session", headers=other,
                       json={"session_id": sid, "name": "stolen"}).status_code == 404
    assert db.sessions.docs[0]["generated_resume"] == {"summary": "original"}


def test_anonymous_session_still_works_for_whoever_holds_the_id(client, db):
    sid = _session(db)
    assert client.get(f"/api/profile/session?session_id={sid}").status_code == 200


@pytest.mark.parametrize("sid", ["nope", str(ObjectId())])
def test_bad_or_unknown_id_is_404(client, sid):
    assert client.get(f"/api/profile/session?session_id={sid}").status_code == 404


def test_library_session_belongs_to_the_user(client, db, make_user):
    user, headers = make_user()
    rid = ObjectId()
    db.saved_resumes.docs.append({"_id": rid, "user_id": user["_id"], "resume_text": "cv"})
    r = client.post(f"/api/account/resumes/{rid}/create-session", json={}, headers=headers)
    assert r.status_code == 201 and db.sessions.docs[0]["user_id"] == user["_id"]


def test_random_ids_are_not_sequential():
    a, b = (int(str(random_id()), 16) for _ in range(2))
    assert abs(a - b) > 2 ** 40
