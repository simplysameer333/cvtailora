from __future__ import annotations
from services.llm.gateway import gateway
from services.tracing import traced
from .base import BaseAgent
from ..prompts.anthropic import section_messages
from ..utils import parse_json_response
from ..telemetry import record as record_usage
from config import settings


class GeneratorAgent(BaseAgent):
    """Rewrites one section of a resume, outside the graph engine.

    profession_config tailors the prompt to the candidate's target profession, and
    key_skills carries the job analyzer's priorities.
    """

    name = "generator"

    @traced("Write one section")
    async def run_section(
        self,
        resume_text: str,
        user_profile: dict,
        job_description: str,
        tone: str,
        section: str,
        existing_resume: dict,
        profession_config: dict,
        locked_facts: list | None = None,
        key_skills: list | None = None,
        sample_cv_text: str | None = None,
    ) -> dict:
        prompt = await section_messages(
            resume_text, user_profile, job_description, tone, section,
            existing_resume, profession_config, locked_facts or [], key_skills or [],
            sample_cv_text,
        )
        response = await gateway.complete(**prompt, model=settings.writing_model, max_tokens=3000)
        record_usage(self.name, response)
        return parse_json_response(response.text)
