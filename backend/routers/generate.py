"""Generate router — thin HTTP layer for resume generation + session tweaks.

All pipeline orchestration (evaluator-optimizer loop, checkpoint resume, retry,
cost accounting, quality gating) lives in services/generation_service.py; job
state persistence lives in services/generation_jobs.py. This module only:
  - validates the request and runs fast-fail checks (404/422/429 budget),
  - runs the short synchronous section-regeneration path,
  - spawns/attaches the async full-generation job and serves its status,
  - hosts the small session-mutation endpoints (template, locked facts, …).
"""
import asyncio
import hashlib
import json
import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from bson import ObjectId
from pydantic import BaseModel
from typing import Optional
from config import settings
from database import get_db
from dependencies.auth import get_optional_user, require_session_access
from dependencies.limits import ai_guard, ai_run_guard
from models.text_limits import MAX_NOTE_CHARS, JsonObject, NoteText
from services.contact_guard import keep_candidate_contacts
from services.audit import log_audit
from services.pipeline import generator, telemetry
from services import generation_jobs as gen_jobs
from services.usage_service import charge_estimate, increment_usage
from services.generation_service import (
    run_full_generation,
    run_job_analysis,
    resolve_profession,
    check_cost_limit,
    increment_call_count,
)

router = APIRouter()
logger = logging.getLogger("cvtailora")


class GenerateBody(BaseModel):
    section: Optional[NoteText] = None
    additional_instructions: Optional[NoteText] = None


@router.post("/generate", dependencies=[Depends(require_session_access), Depends(ai_guard), Depends(ai_run_guard)])
async def generate(
    session_id: str,
    body: GenerateBody = GenerateBody(),
    user: dict | None = Depends(get_optional_user),
):
    db = get_db()
    session = await db.sessions.find_one({"_id": ObjectId(session_id)})
    if not session:
        raise HTTPException(404, "Session not found.")

    if user:
        log_audit(user, "resume.generate", {
            "session_id": session_id,
            "template": session.get("selected_template_id"),
            "section": body.section,
        })

    resume_text = (session.get("resume_parsed") or {}).get("raw_text", "")
    user_profile = session.get("user_profile") or {}
    job_description = session.get("job_description") or ""
    tone = user_profile.get("preferred_tone", "Professional")
    existing = session.get("generated_resume")
    target_role = user_profile.get("target_role", "")
    locked_facts = session.get("locked_facts") or []
    sample_cv_text: str | None = session.get("sample_cv_text") or None

    from services.tier_config_service import has_feature as _has_feature
    _early_tier = (user or {}).get("tier", "free")
    if not _has_feature(_early_tier, "locked_facts"):
        locked_facts = []
    if not _has_feature(_early_tier, "sample_cv"):
        sample_cv_text = None

    extra_parts = []
    upload_instructions = (session.get("upload_instructions") or "").strip()
    if upload_instructions:
        extra_parts.append(f"[User instructions]: {upload_instructions}")
    request_instructions = (body.additional_instructions or "").strip()
    if request_instructions:
        extra_parts.append(f"[User instructions]: {request_instructions}")
    if extra_parts:
        existing_notes = user_profile.get("additional_notes", "")
        merged = "\n\n".join(filter(None, [existing_notes] + extra_parts))
        user_profile = {**user_profile, "additional_notes": merged}

    if not resume_text:
        raise HTTPException(422, "No parsed resume found in session.")

    has_jd = bool(job_description.strip())
    user_tier = (user or {}).get("tier", "free")

    if body.section:
        # ── Section regeneration — one short call, stays synchronous ─────────
        from services.tier_config_service import has_feature as _hf
        if not _hf(user_tier, "section_regen"):
            raise HTTPException(
                403,
                "Section-level regeneration is not available on your plan. Visit /settings/plan to upgrade.",
            )
        await check_cost_limit(db, session_id)
        telemetry.start_capture()
        profession_config = await resolve_profession(db, target_role)
        key_skills, user_profile = await run_job_analysis(
            db, session_id, resume_text, user_profile, job_description, user_tier, has_jd,
        )
        try:
            result = await generator.run_section(
                resume_text=resume_text,
                user_profile=user_profile,
                job_description=job_description,
                tone=tone,
                section=body.section,
                existing_resume=existing,
                profession_config=profession_config,
                locked_facts=locked_facts,
                key_skills=key_skills,
                sample_cv_text=sample_cv_text,
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("[generate] Section regeneration failed: %s", exc)
            raise HTTPException(500, "Section regeneration failed. Please try again.")
        result = keep_candidate_contacts(result, f"{resume_text}\n{json.dumps(user_profile, default=str)}")
        await increment_call_count(db, session_id, 1)
        if user:
            await increment_usage(db, str(user.get("_id", "")), 1, telemetry.summary()["est_cost_usd"])
        await db.sessions.update_one(
            {"_id": ObjectId(session_id)},
            {"$set": {"generated_resume": result}},
        )
        return result

    # ── Full generation — ASYNC job with Mongo checkpoints ───────────────────
    # The pipeline takes 1–4 minutes; holding one silent HTTP connection that
    # long gets killed by real-world middleboxes (boom.tds incident 2026-07-12:
    # 4 backend successes, 4 client-side "failures", 4× cost). The endpoint now
    # returns immediately and the browser POLLS /generate/status; progress and
    # per-cycle best results checkpoint to Mongo so a crashed/retried run
    # RESUMES instead of restarting.
    template_id  = session.get("selected_template_id") or ""
    sample_fp    = hashlib.sha256((sample_cv_text or "").encode()).hexdigest()[:16]
    extra_instr  = body.additional_instructions or ""
    input_hash = hashlib.sha256(
        f"{resume_text}|{job_description}|{target_role}|{tone}|{template_id}|{sample_fp}|{extra_instr}".encode()
    ).hexdigest()

    job, started = await gen_jobs.acquire(db, session_id, input_hash, extra_instr)
    if started:
        asyncio.create_task(run_full_generation(session_id, extra_instr, user, input_hash))
    else:
        logger.info("[generate] session %s attached to in-flight job (no duplicate run)", session_id)
    return {"async": True, "job": gen_jobs.serialize(job, include_result=False)}


@router.get("/generate/status", dependencies=[Depends(require_session_access)])
async def generation_status(session_id: str, user: dict | None = Depends(get_optional_user)):
    """Progress/result polling for the async generation job. Each poll is a
    short request — immune to the idle-connection kills that broke the old
    single long-lived /generate call.

    Self-healing: if the job is still "running" but its heartbeat died (the
    background task was lost to a server restart/crash mid-run), the poll
    atomically takes it over and resumes it from the last checkpoint — so the
    page recovers on its own instead of spinning until the client's timeout.
    """
    db = get_db()
    job = await gen_jobs.get(db, session_id)
    if not job:
        raise HTTPException(404, "No generation job for this session.")

    if gen_jobs.is_stale(job, datetime.utcnow()):
        claimed = await gen_jobs.claim_stale(db, session_id)
        if claimed:
            logger.warning(
                "[generate] session %s: orphaned run detected (heartbeat dead) — "
                "resuming from checkpoint as attempt %s",
                session_id, claimed.get("attempt"),
            )
            asyncio.create_task(run_full_generation(
                session_id, claimed.get("extra_instr", ""), user, claimed.get("input_hash", ""),
            ))
            job = claimed
    return gen_jobs.serialize(job)


@router.post("/sessions/{session_id}/restore-previous-best", dependencies=[Depends(require_session_access)])
async def restore_previous_best(session_id: str, user: dict | None = Depends(get_optional_user)):
    """Undo a regenerate that scored lower than the session's prior best.

    generation_service snapshots the pre-run resume/score onto the session
    whenever a fresh full-generate scores below what was already there
    (regenerate is an explicit user action, so it isn't auto-reverted like
    auto-fix — but nothing is ever silently lost). This restores that
    snapshot. The rebuilt eval_summary is intentionally minimal (no
    per-category breakdown was preserved) — the frontend panels already
    degrade gracefully when those fields are absent.
    """
    db = get_db()
    session = await db.sessions.find_one({"_id": ObjectId(session_id)})
    if not session:
        raise HTTPException(404, "Session not found.")
    prev_resume = session.get("previous_best_resume")
    prev_score = session.get("previous_best_score")
    if not prev_resume or prev_score is None:
        raise HTTPException(422, "No previous version to restore.")

    from services.tier_config_service import get_limit as _tl
    user_tier = (user or {}).get("tier", "free")
    pass_threshold = _tl(user_tier, "pass_threshold") or settings.pass_threshold
    all_passed = prev_score >= pass_threshold

    eval_summary = {
        "cycles": 0, "min_score": prev_score, "score": prev_score,
        "all_passed": all_passed, "pass_threshold": pass_threshold, "tier": user_tier,
        "evaluator_results": [], "profession": "General",
        "restored_previous_best": True,
    }
    await db.sessions.update_one(
        {"_id": ObjectId(session_id)},
        {"$set": {
            "generated_resume": prev_resume,
            "final_min_score": prev_score,
            "final_all_passed": all_passed,
            "previous_best_resume": None,
            "previous_best_score": None,
        }},
    )
    await gen_jobs.complete(db, session_id, {
        "resume": prev_resume, "mode": "restored", "eval_summary": eval_summary,
    })
    if user:
        log_audit(user, "resume.restore_previous_best", {"session_id": session_id, "score": prev_score})
    return {"resume": prev_resume, "eval_summary": eval_summary}


@router.post("/sessions/{session_id}/autofix", dependencies=[Depends(require_session_access), Depends(ai_guard), Depends(ai_run_guard)])
async def start_autofix(session_id: str, user: dict | None = Depends(get_optional_user)):
    """Start the async auto-fix job — Pro only.

    Fills score gaps using ONLY facts from the user's own data (original CV +
    profile); every edit is verified against those sources before it is kept
    (services/autofix_service.py). 2 LLM calls (~20–45 s), so it runs as a
    background job the client polls — same model as /generate.
    """
    user_tier = (user or {}).get("tier", "free")
    from services.tier_config_service import has_feature as _hf
    if not _hf(user_tier, "auto_fix"):
        raise HTTPException(403, "AI Auto-Fix is not available on your plan. Visit /settings/plan to upgrade.")

    db = get_db()
    session = await db.sessions.find_one({"_id": ObjectId(session_id)}, {"generated_resume": 1})
    if not session:
        raise HTTPException(404, "Session not found.")
    if not session.get("generated_resume"):
        raise HTTPException(422, "Generate a resume first.")

    # Cost guard: the daily/monthly USD budgets only — NOT the per-session AI
    # call cap. That cap is sized for anonymous generation loops; a normal Pro
    # generation already uses ~9-11 of its 10 calls, so gating auto-fix on it
    # blocked the feature on real sessions (alert email 2026-07-18:
    # "at AI call limit: used=11 limit=10"). Auto-fix is Pro-only, i.e. always
    # authenticated, so the real dollar budgets always apply (ai_guard).

    from services import autofix_jobs
    from services.autofix_service import run_autofix
    job, started = await autofix_jobs.acquire(db, session_id)
    if started:
        asyncio.create_task(run_autofix(session_id, user))
    else:
        logger.info("[autofix] session %s attached to in-flight job (no duplicate run)", session_id)
    return {"async": True, "job": autofix_jobs.serialize(job, include_result=False)}


@router.get("/sessions/{session_id}/autofix/status", dependencies=[Depends(require_session_access)])
async def autofix_status(session_id: str):
    """Progress/result polling for the async auto-fix job.

    A run whose heartbeat died (server restart mid-run) has no checkpoint to
    resume from — unlike generation, it's just two cheap calls — so the poll
    marks it failed and the user simply clicks the button again.
    """
    from services import autofix_jobs
    db = get_db()
    job = await autofix_jobs.get(db, session_id)
    if not job:
        raise HTTPException(404, "No auto-fix job for this session.")
    if autofix_jobs.is_stale(job, datetime.utcnow()):
        await autofix_jobs.fail(db, session_id, "Auto-fix was interrupted — please try again.")
        job = await autofix_jobs.get(db, session_id) or job
    return autofix_jobs.serialize(job)


@router.put("/sessions/{session_id}/resume", dependencies=[Depends(require_session_access)])
async def save_resume(session_id: str, body: JsonObject):
    """Sync a client-side resume back into the session (used when preview loads from localStorage)."""
    db = get_db()
    result = await db.sessions.update_one(
        {"_id": ObjectId(session_id)},
        {"$set": {"generated_resume": body}},
    )
    if result.matched_count == 0:
        raise HTTPException(404, "Session not found.")
    return {"ok": True}


@router.patch("/sessions/{session_id}/template", dependencies=[Depends(require_session_access)])
async def set_session_template(session_id: str, body: JsonObject):
    """Attach a template (and optional accent-colour variant) to the session.

    Body: {"template_id": "<template key>", "accent": "#1d4ed8" (optional)}
    An empty/absent accent clears any previous variant (back to the template's
    own accent). Preview and DOCX export both honour the stored accent.
    """
    import re as _re
    template_id = body.get("template_id", "")
    accent = (body.get("accent") or "").strip()
    if accent and not _re.fullmatch(r"#?[0-9a-fA-F]{6}", accent):
        raise HTTPException(400, "accent must be a 6-digit hex colour.")
    accent = f"#{accent.lstrip('#').lower()}" if accent else None

    db = get_db()
    result = await db.sessions.update_one(
        {"_id": ObjectId(session_id)},
        {"$set": {"selected_template_id": template_id, "selected_accent": accent}},
    )
    if result.matched_count == 0:
        raise HTTPException(404, "Session not found.")
    return {"selected_template_id": template_id, "selected_accent": accent}


@router.put("/sessions/{session_id}/locked-facts", dependencies=[Depends(require_session_access)])
async def set_locked_facts(
    session_id: str,
    body: dict,
    user: dict | None = Depends(get_optional_user),
):
    """Replace the session's locked_facts list. Pro only.

    Body: {"locked_facts": ["Company: Google", "Degree: BSc Computer Science"]}
    Locked facts are injected into the generator system prompt on the next
    generate call. The generator is instructed never to modify or remove them.
    """
    user_tier = (user or {}).get("tier", "free")
    from services.tier_config_service import has_feature as _hf
    if not _hf(user_tier, "locked_facts"):
        raise HTTPException(403, "Locked Facts is not available on your plan. Visit /settings/plan to upgrade.")

    locked = body.get("locked_facts", [])
    if not isinstance(locked, list) or len(str(locked)) > MAX_NOTE_CHARS:
        raise HTTPException(422, "locked_facts must be a short list of strings.")
    db = get_db()
    result = await db.sessions.update_one(
        {"_id": ObjectId(session_id)},
        {"$set": {"locked_facts": locked}},
    )
    if result.matched_count == 0:
        raise HTTPException(404, "Session not found.")
    return {"locked_facts": locked}


@router.get("/sessions/{session_id}/skill-gaps", dependencies=[Depends(require_session_access), Depends(ai_guard)])
async def skill_gaps(session_id: str, user: dict | None = Depends(get_optional_user)):
    """Skill gap analysis — matched vs missing JD skills for this session.

    Requires a session with a parsed resume + job description.
    Single Haiku call (~$0.001). Result cached on session.
    """
    db = get_db()
    session = await db.sessions.find_one({"_id": ObjectId(session_id)})
    if not session:
        raise HTTPException(404, "Session not found.")

    # Return cached result if present
    cached = session.get("skill_gaps")
    if cached:
        return cached

    resume_text = (session.get("resume_parsed") or {}).get("raw_text", "")
    job_description = session.get("job_description") or ""

    if not resume_text:
        raise HTTPException(422, "No resume found in session.")
    if not job_description.strip():
        raise HTTPException(422, "No job description in session.")

    try:
        from services.skill_gap_service import analyze_skill_gaps
        result = await analyze_skill_gaps(resume_text, job_description)
        await charge_estimate(db, user, "skill_gaps")
        await db.sessions.update_one(
            {"_id": ObjectId(session_id)},
            {"$set": {"skill_gaps": result}},
        )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("[skill_gaps] Failed for session %s: %s", session_id, exc)
        raise HTTPException(500, "Skill gap analysis failed. Please try again.")


@router.post("/sessions/{session_id}/fit-score", dependencies=[Depends(require_session_access), Depends(ai_guard)])
async def fit_score(session_id: str, user: dict | None = Depends(get_optional_user)):
    """Pre-generation fit assessment — scores candidate-job match before running the pipeline.

    Requires a session with both a parsed resume and a job description.
    Returns fit scores across 3 dimensions + skill gap analysis.
    Runs a single Haiku call (~3–5 s, ~$0.001).
    """
    db = get_db()
    session = await db.sessions.find_one({"_id": ObjectId(session_id)})
    if not session:
        raise HTTPException(404, "Session not found.")

    resume_text = (session.get("resume_parsed") or {}).get("raw_text", "")
    job_description = session.get("job_description") or ""
    user_profile = session.get("user_profile") or {}

    if not resume_text:
        raise HTTPException(422, "No resume found in session. Please upload a CV first.")
    if not job_description.strip():
        raise HTTPException(422, "No job description in session. Please paste a job description first.")

    try:
        from services.fit_scoring_service import score_fit
        result = await score_fit(resume_text, job_description, user_profile)
        await charge_estimate(db, user, "fit_score")
        # Cache on session so frontend can access it without re-calling
        await db.sessions.update_one(
            {"_id": ObjectId(session_id)},
            {"$set": {"fit_score": result}},
        )
        return result
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("[fit_score] Failed for session %s: %s", session_id, exc)
        raise HTTPException(500, "Fit scoring failed. Please try again.")
