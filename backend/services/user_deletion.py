"""Erase everything stored about one user."""
from __future__ import annotations

import logging

from bson import ObjectId

from services.storage import get_storage

logger = logging.getLogger("cvtailora")

# Every collection holding per-user documents. Some store the id as an ObjectId
# and some as a string, so both forms are matched everywhere.
USER_COLLECTIONS = (
    "user_profiles", "job_alerts", "saved_jobs", "seen_jobs", "saved_resumes", "shared_resumes",
    "sessions", "cv_check_results", "cv_checks", "graph_runs", "ai_usage", "audit_log",
)


async def purge_user(db, user_id: ObjectId) -> None:
    owned = {"user_id": {"$in": [user_id, str(user_id)]}}

    resumes = await db.saved_resumes.find(owned).to_list(None)
    profiles = await db.user_profiles.find(owned).to_list(None)
    storage = get_storage()
    for key in {d.get("file_key") for d in resumes} | {d.get("resume_file_key") for d in profiles}:
        if key:
            try:
                await storage.delete(key)
            except Exception as exc:
                logger.error("[user-delete] stored file %s was not removed: %s", key, exc)

    session_ids = [str(s["_id"]) for s in await db.sessions.find(owned, {"_id": 1}).to_list(None)]
    for jobs in ("generation_jobs", "autofix_jobs"):
        await db[jobs].delete_many({"session_id": {"$in": session_ids}})
    for name in USER_COLLECTIONS:
        await db[name].delete_many(owned)
    # Last, so a failure above leaves an account that can be deleted again.
    await db.users.delete_one({"_id": user_id})
