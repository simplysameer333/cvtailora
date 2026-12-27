"""Input size caps. Every character here is paid for in LLM tokens, several times over."""
import json
from typing import Annotated, Any

from pydantic import AfterValidator, StringConstraints

from services.llm.untrusted import strip_hidden

MAX_RESUME_CHARS = 60_000   # a dense 10-page CV is ~35k
MAX_JOB_CHARS = 30_000      # the longest real job adverts are ~15k
MAX_NOTE_CHARS = 4_000
MAX_JSON_CHARS = 200_000    # a structured CV, profile or job record is ~10-30k
MAX_HTML_CHARS = 1_000_000  # a rendered template is ~50k


def _bounded(value: Any) -> Any:
    if len(json.dumps(value, default=str)) > MAX_JSON_CHARS:
        raise ValueError("is too large")
    return value


# Free-form objects and whole request models whose fields aren't capped one by one.
JsonObject = Annotated[dict[str, Any], AfterValidator(_bounded)]
bounded_body = _bounded
ShortText = Annotated[str, StringConstraints(max_length=300)]
ResumeText = Annotated[str, StringConstraints(max_length=MAX_RESUME_CHARS), AfterValidator(strip_hidden)]
JobText = Annotated[str, StringConstraints(max_length=MAX_JOB_CHARS), AfterValidator(strip_hidden)]
NoteText = Annotated[str, StringConstraints(max_length=MAX_NOTE_CHARS), AfterValidator(strip_hidden)]
