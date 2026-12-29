"""Interview prep router — generate and retrieve interview questions for a session."""
import logging
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from bson import ObjectId
from database import get_db
from dependencies.auth import get_current_user, get_optional_user, require_session_access
from dependencies.limits import ai_guard
from models.text_limits import JobText, NoteText, ResumeText
from services import rate_limit as rl
from services.usage_service import charge_estimate

router = APIRouter()
logger = logging.getLogger("cvtailora")


class StandaloneInterviewPrepRequest(BaseModel):
    resume_text: ResumeText
    job_description: JobText
    role_override: NoteText = ""  # user-corrected target role; re-targets the questions
    question_count: int = 15       # 5 / 10 / 15 — service falls back to 15 otherwise
    additional_context: NoteText = ""   # free-text notes (interview format, focus areas…)


class EmailPrepRequest(BaseModel):
    questions: list[dict[str, NoteText | list[NoteText] | int | None]]
    prep_tip: NoteText = ""
    detected_role: NoteText = ""


@router.post("/sessions/{session_id}/interview-prep", dependencies=[Depends(require_session_access), Depends(ai_guard)])
async def generate_interview_prep_for_session(
    session_id: str,
    user: dict | None = Depends(get_optional_user),
):
    """Generate the 15 top interview questions for this session.

    Fixed mix: 10 Technical, 2 Behavioral, 2 Situational, 1 Culture Fit.
    Requires a session with a parsed resume + job description.
    Result is cached on the session and returned on repeat calls.
    """
    db = get_db()
    session = await db.sessions.find_one({"_id": ObjectId(session_id)})
    if not session:
        raise HTTPException(404, "Session not found.")

    cached = session.get("interview_prep")
    if cached:
        return cached

    resume_text = (session.get("resume_parsed") or {}).get("raw_text", "")
    job_description = session.get("job_description") or ""

    if not resume_text:
        raise HTTPException(422, "No resume found in session.")
    if not job_description.strip():
        raise HTTPException(422, "No job description in session.")

    try:
        from services.interview_prep_service import generate_interview_prep
        from services.engagement_context import get_or_build_session_context
        context = await get_or_build_session_context(db, session_id, session)
        result = await generate_interview_prep(resume_text, job_description, context=context)
        await charge_estimate(db, user, "interview_prep")
        await db.sessions.update_one(
            {"_id": ObjectId(session_id)},
            {"$set": {"interview_prep": result}},
        )
        if user:
            from services.audit import log_audit
            log_audit(user, "interview_prep.generate", {
                "question_count": len(result.get("questions", [])),
                "role": result.get("detected_role", ""),
            })
        return result
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[interview_prep] Failed for session %s: %s", session_id, exc)
        raise HTTPException(500, "Interview prep generation failed. Please try again.")


@router.get("/sessions/{session_id}/interview-prep", dependencies=[Depends(require_session_access)])
async def get_interview_prep_for_session(session_id: str):
    """Retrieve a previously generated interview prep for this session."""
    db = get_db()
    session = await db.sessions.find_one(
        {"_id": ObjectId(session_id)},
        {"interview_prep": 1},
    )
    if not session:
        raise HTTPException(404, "Session not found.")
    prep = session.get("interview_prep")
    if not prep:
        raise HTTPException(404, "No interview prep generated yet.")
    return prep


@router.post("/interview-prep/generate", dependencies=[Depends(ai_guard)])
async def generate_interview_prep_standalone(
    body: StandaloneInterviewPrepRequest,
    user: dict | None = Depends(get_optional_user),
):
    """Standalone endpoint — generate interview questions from raw resume + JD.

    No session required. Suitable for the dedicated Interview Prep page.
    """
    if not body.resume_text.strip():
        raise HTTPException(422, "Resume text is required.")
    if not body.job_description.strip():
        raise HTTPException(422, "Job description is required.")

    try:
        from services.interview_prep_service import generate_interview_prep
        result = await generate_interview_prep(
            body.resume_text, body.job_description, role_override=body.role_override,
            question_count=body.question_count, additional_context=body.additional_context,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[interview_prep_standalone] Failed: %s", exc)
        raise HTTPException(500, "Interview prep generation failed. Please try again.")

    await charge_estimate(get_db(), user, "interview_prep")
    if user:
        from services.audit import log_audit
        log_audit(user, "interview_prep.generate", {
            "question_count": len(result.get("questions", [])),
            "role": result.get("detected_role", ""),
        })
    return result


@router.post("/interview-prep/email", status_code=204)
async def email_interview_prep(
    body: EmailPrepRequest,
    user: dict = Depends(get_current_user),
):
    """Send the user's generated interview questions to their account email."""
    if not body.questions:
        raise HTTPException(422, "No questions to send.")

    # Addresses aren't verified at sign-up, so this must not become a mail cannon.
    db = get_db()
    await rl.enforce(db, f"email:user:{user['_id']}", rl.DAY, (await rl.limits(db))["emails_per_user_daily"],
                     "You've reached today's email limit. Please try again tomorrow.")

    from services.email_service import send_interview_prep_email
    from services.audit import log_audit

    try:
        await send_interview_prep_email(
            user_email=user["email"],
            user_name=user.get("name", "there"),
            role=body.detected_role,
            questions=body.questions[:20],
            prep_tip=body.prep_tip,
        )
    except Exception as exc:
        logger.exception("[interview_prep_email] Failed for %s: %s", user.get("email"), exc)
        raise HTTPException(502, "Email delivery failed. Please try again.")

    log_audit(user, "interview_prep.email_sent", {
        "question_count": len(body.questions),
        "role": body.detected_role,
    })
