"""JobAnalyzerAgent — extracts the top-N skills to emphasise in the generated resume.

Runs once before the generator-evaluator loop. Its output (a ranked list of skills)
is injected into the generator prompt so every cycle stays focused on what matters
most for this specific role.

Skill count is driven by the user's subscription tier:
    Free  →  3 skills   (SKILL_EXTRACTION_COUNT=3 in .env)
    Plus  →  5 skills   (SKILL_EXTRACTION_COUNT=5)
    Pro   → 10 skills   (SKILL_EXTRACTION_COUNT=10)
"""
from __future__ import annotations

from services.llm.gateway import gateway
from services.tracing import traced
from .base import BaseAgent
from ..prompts.anthropic import job_analyzer_messages
from ..utils import parse_json_response
from ..telemetry import record as record_usage
from config import settings


class JobAnalyzerAgent(BaseAgent):
    """Analyses the job description against the candidate profile and returns
    the top-N skills/items the generator should prioritise.

    Model comes from settings.writing_model (Sonnet — skill selection
    quality steers every generator cycle, so this call is not downgraded).
    Runs once per generate request — not inside the evaluation loop — keeping
    the added cost to a single LLM call.
    """

    name = "job_analyzer"

    @traced("Find the skills the job asks for")
    async def run(
        self,
        resume_text: str,
        user_profile: dict,
        job_description: str,
        n: int | None = None,
    ) -> list[str]:
        """Return a list of exactly n key skills ranked by relevance to the role.

        Falls back to an empty list on any error so the pipeline is never blocked
        by a failed skill extraction.
        """
        count = n if n is not None else settings.skill_extraction_count
        try:
            prompt = await job_analyzer_messages(resume_text, user_profile, job_description, count)
            response = await gateway.complete(**prompt, model=settings.writing_model, max_tokens=512)
            record_usage(self.name, response)
            skills = parse_json_response(response.text)
            if isinstance(skills, list):
                return [str(s) for s in skills[:count]]
        except Exception:
            pass
        return []
