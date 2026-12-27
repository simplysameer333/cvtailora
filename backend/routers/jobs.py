"""Job search router — JSearch (RapidAPI) integration with caching and quota tracking.

GET    /api/jobs/search              — search jobs (all authenticated users)
GET    /api/jobs/details/{job_id}    — full job details + highlights (all authenticated users)
GET    /api/jobs/quota               — current monthly usage stats
POST   /api/jobs/save                — save a job to the user's list
GET    /api/jobs/saved               — list saved jobs
DELETE /api/jobs/saved/{job_id}      — remove a saved job
POST   /api/jobs/mark-seen           — mark a job as viewed (deduplication)
GET    /api/jobs/seen                — return list of seen job IDs for this user

Caching strategy:
  Search results are cached in MongoDB for CACHE_TTL_S seconds.
  Cache key = MD5(query|location|page).  Cache hits cost zero quota.

Quota tracking:
  Every successful JSearch API call increments a monthly counter.
  Responses include quota_pct + an optional warning string.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import httpx
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from config import settings
from database import get_db
from dependencies.auth import get_current_user, require_tier, require_feature
from dependencies.limits import job_api_guard
from models.text_limits import JsonObject, ShortText
from services.job_match_service import annotate_jobs, get_match_synonyms
from services.quota_service import get_quota, increment, quota_warning

router = APIRouter()

_JSEARCH_BASE = "https://jsearch.p.rapidapi.com"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _headers() -> dict:
    return {
        "x-rapidapi-host": "jsearch.p.rapidapi.com",
        "x-rapidapi-key": settings.rapidapi_key,
    }


def _cache_key(*parts: str) -> str:
    return hashlib.md5("|".join(parts).encode()).hexdigest()


def _search_params(q: str, page: int, page_size: int) -> dict:
    """Map our page/page_size onto JSearch's page/num_pages contract — pure, unit-tested.

    JSearch has no page-size param (the old `num_results` was a silent no-op) —
    it returns ~10 results per page, and `num_pages` batches consecutive pages
    into one response. page_size is a multiple of 10 in the UI (10/20/50), so
    one UI page spans page_size/10 JSearch pages.
    """
    pages = max(1, page_size // 10)
    start = (page - 1) * pages + 1
    return {"query": q, "page": str(start), "num_pages": str(pages)}


def _is_recent(job: dict) -> bool:
    """Return False if the job was posted more than jsearch_max_job_age_days ago."""
    posted = job.get("job_posted_at_datetime_utc")
    if not posted:
        return True
    try:
        dt = datetime.fromisoformat(posted.replace("Z", "+00:00")).replace(tzinfo=None)
        return (datetime.utcnow() - dt).days <= settings.jsearch_max_job_age_days
    except (ValueError, AttributeError):
        return True


async def _get_cache(key: str) -> dict | None:
    db = get_db()
    cutoff = datetime.utcnow() - timedelta(seconds=settings.jsearch_cache_ttl_s)
    doc = await db.search_cache.find_one({"key": key, "cached_at": {"$gte": cutoff}})
    return doc["payload"] if doc else None


async def _set_cache(key: str, payload: dict) -> None:
    db = get_db()
    await db.search_cache.replace_one(
        {"key": key},
        {"key": key, "payload": payload, "cached_at": datetime.utcnow()},
        upsert=True,
    )


# ── Search ────────────────────────────────────────────────────────────────────

async def _load_profile(user: dict) -> dict | None:
    """Fetch the user's account profile for per-card match scoring (J3)."""
    db = get_db()
    return await db.user_profiles.find_one({"user_id": user["_id"]})


@router.get("/jobs/search")
async def search_jobs(
    query: ShortText,
    location: ShortText = "",
    page: int = Query(default=1, ge=1, le=20),
    page_size: int = Query(default=10, ge=1, le=50),
    user: dict = Depends(get_current_user),
):
    if not settings.rapidapi_key:
        raise HTTPException(
            503,
            "Job search is not configured — add RAPIDAPI_KEY to .env. "
            "Get a free key at rapidapi.com/letscrape-6bRBa3QguO5/api/jsearch",
        )

    # Check quota before calling
    quota = await get_quota()
    if quota["remaining"] == 0:
        raise HTTPException(
            429,
            f"Monthly job search quota exhausted ({quota['limit']} calls). "
            "Resets on the 1st of next month.",
        )

    # Build search query (JSearch takes location inline)
    q = f"{query.strip()} {location.strip()}".strip()

    # Cache lookup — key is NORMALISED (lower-cased, whitespace collapsed) so trivial
    # variations of the same search ("Software Engineer London" vs
    # "software engineer  london") reuse one cached result instead of each paying the
    # slow external API round-trip. The live API call below still uses the raw query.
    cache_key = _cache_key(" ".join(q.lower().split()), str(page), str(page_size))
    cached = await _get_cache(cache_key)
    if cached:
        cached["jobs"] = [j for j in cached.get("jobs", []) if _is_recent(j)]
        cached["from_cache"] = True
        # Match is user-specific — always computed AFTER the shared cache read
        annotate_jobs(await _load_profile(user), cached["jobs"], await get_match_synonyms())
        return cached

    await job_api_guard(db=get_db(), user=user)
    # Call JSearch
    params = _search_params(q, page, page_size)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.get(
                f"{_JSEARCH_BASE}/search",
                params=params,
                headers=_headers(),
            )
            res.raise_for_status()
    except httpx.TimeoutException:
        raise HTTPException(504, "Job search timed out. Please try again.")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            raise HTTPException(429, "RapidAPI rate limit hit. Wait a moment and try again.")
        raise HTTPException(502, f"Job search service error ({exc.response.status_code}).")

    data = res.json()
    jobs = [j for j in data.get("data", []) if _is_recent(j)]

    # Increment quota after successful call — one count per JSearch page fetched
    quota = await increment(count=int(params["num_pages"]))
    warning = quota_warning(quota["pct"])

    payload = {
        "jobs": jobs,
        "page": page,
        "from_cache": False,
        "quota_pct": quota["pct"],
        "quota_remaining": quota["remaining"],
        "quota_warning": warning,
    }

    await _set_cache(cache_key, payload)
    # Annotate AFTER caching so the per-user match never lands in the shared cache
    annotate_jobs(await _load_profile(user), payload["jobs"], await get_match_synonyms())
    return payload


# ── Job details ───────────────────────────────────────────────────────────────

@router.get("/jobs/details/{job_id}")
async def get_job_details(
    job_id: str,
    _user: dict = Depends(get_current_user),
):
    if not settings.rapidapi_key:
        raise HTTPException(503, "Job search is not configured.")

    quota = await get_quota()
    if quota["remaining"] == 0:
        raise HTTPException(429, "Monthly job search quota exhausted.")

    cache_key = _cache_key("details", job_id)
    cached = await _get_cache(cache_key)
    if cached:
        return cached

    await job_api_guard(db=get_db(), user=_user)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            res = await client.get(
                f"{_JSEARCH_BASE}/job-details",
                params={"job_id": job_id, "extended_publisher_details": "false"},
                headers=_headers(),
            )
            res.raise_for_status()
    except httpx.TimeoutException:
        raise HTTPException(504, "Timed out fetching job details.")
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"Job details service error ({exc.response.status_code}).")

    data = res.json()
    job = (data.get("data") or [None])[0]
    if not job:
        raise HTTPException(404, "Job not found.")

    quota = await increment()
    payload = {"job": job, "quota_pct": quota["pct"], "quota_warning": quota_warning(quota["pct"])}
    await _set_cache(cache_key, payload)
    return payload


# ── Quota ─────────────────────────────────────────────────────────────────────

@router.get("/jobs/quota")
async def get_quota_status(_user: dict = Depends(get_current_user)):
    quota = await get_quota()
    quota["warning"] = quota_warning(quota["pct"])
    return quota


# ── Save / unsave ─────────────────────────────────────────────────────────────

class SaveJobBody(BaseModel):
    job_id: ShortText
    job_data: JsonObject


@router.post("/jobs/save", status_code=201)
async def save_job(body: SaveJobBody, user: dict = Depends(require_feature("save_jobs"))):
    db = get_db()
    user_id = user["_id"]

    if await db.saved_jobs.find_one({"user_id": user_id, "job_id": body.job_id}):
        raise HTTPException(409, "Job already saved.")

    from services.tier_config_service import get_limit as _get_limit
    limit = _get_limit(user.get("tier", "free"), "saved_jobs")
    if limit is not None:  # None = unlimited
        count = await db.saved_jobs.count_documents({"user_id": user_id})
        if count >= limit:
            raise HTTPException(
                403,
                f"Your plan allows up to {limit} saved jobs. Upgrade for unlimited.",
            )

    await db.saved_jobs.insert_one({
        "user_id": user_id,
        "job_id": body.job_id,
        "job_data": body.job_data,
        "saved_at": datetime.utcnow(),
    })
    return {"saved": True}


@router.get("/jobs/saved")
async def get_saved_jobs(user: dict = Depends(get_current_user)):
    db = get_db()
    cursor = db.saved_jobs.find({"user_id": user["_id"]}).sort("saved_at", -1)
    docs = await cursor.to_list(length=200)
    # Merge tracker fields (status defaults to "saved" for pre-tracker rows)
    result = []
    for d in docs:
        applied_at = d.get("applied_at")
        result.append(d["job_data"] | {
            "_saved_at": d["saved_at"].isoformat(),
            "_status": d.get("status", "saved"),
            "_tailored": bool(d.get("tailored")),
            "_applied_at": applied_at.isoformat() if applied_at else None,
        })
    return result


@router.delete("/jobs/saved/{job_id}", status_code=204)
async def unsave_job(job_id: str, user: dict = Depends(get_current_user)):
    db = get_db()
    result = await db.saved_jobs.delete_one({"user_id": user["_id"], "job_id": job_id})
    if result.deleted_count == 0:
        raise HTTPException(404, "Saved job not found.")


# ── Seen jobs (deduplication) ──────────────────────────────────────────────────

class MarkSeenBody(BaseModel):
    job_id: ShortText


@router.post("/jobs/mark-seen", status_code=204)
async def mark_job_seen(body: MarkSeenBody, user: dict = Depends(get_current_user)):
    """Record that the user has viewed this job. Idempotent upsert."""
    db = get_db()
    await db.seen_jobs.update_one(
        {"user_id": user["_id"], "job_id": body.job_id},
        {"$setOnInsert": {"user_id": user["_id"], "job_id": body.job_id, "seen_at": datetime.utcnow()}},
        upsert=True,
    )


@router.get("/jobs/seen")
async def get_seen_job_ids(user: dict = Depends(get_current_user)):
    """Return the list of job IDs this user has already viewed."""
    db = get_db()
    cursor = db.seen_jobs.find({"user_id": user["_id"]}, {"job_id": 1, "_id": 0})
    docs = await cursor.to_list(length=2000)
    return [d["job_id"] for d in docs]
