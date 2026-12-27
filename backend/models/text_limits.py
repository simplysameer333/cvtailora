"""Input size caps. Every character here is paid for in LLM tokens, several times over."""
from typing import Annotated

from pydantic import AfterValidator, StringConstraints

from services.llm.untrusted import strip_hidden

MAX_RESUME_CHARS = 60_000   # a dense 10-page CV is ~35k
MAX_JOB_CHARS = 30_000      # the longest real job adverts are ~15k
MAX_NOTE_CHARS = 4_000

ResumeText = Annotated[str, StringConstraints(max_length=MAX_RESUME_CHARS), AfterValidator(strip_hidden)]
JobText = Annotated[str, StringConstraints(max_length=MAX_JOB_CHARS), AfterValidator(strip_hidden)]
NoteText = Annotated[str, StringConstraints(max_length=MAX_NOTE_CHARS), AfterValidator(strip_hidden)]
