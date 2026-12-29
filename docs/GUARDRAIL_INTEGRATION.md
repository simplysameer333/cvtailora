# Guardrail integration: code changes

What we changed in CVTailora (Python, FastAPI) to connect it to the guardrail, for estimating the same work in
similar projects. Watch only: the guardrail gets a copy of each AI call and blocks nothing.

**Total: 1 new file (110 lines), 16 lines in 5 existing files, 1 test file (150 lines). No change in the guardrail.**

## Changes in `backend/`

| # | File | Lines | Change | In another project |
|---|---|---|---|---|
| 1 | `services/llm/guardrail.py` | 110, new | Sends the text to the guardrail in the background | Copy, then adapt (see below) |
| 2 | `config.py` | 7 | Three settings: URL, key, project | Same |
| 3 | `services/llm/gateway.py` | 2 | Calls the helper after each AI answer | Once for each shared AI function |
| 4 | `main.py` | 3 | Watches all direct Claude calls from startup | Only if it uses the Anthropic library |
| 5 | `services/graph/cv_score_graph.py`, `cv_build_graph.py` | 2 each | Groups the checks of one run | Optional, for each multi-step AI job |
| 6 | `tests/test_guardrail_shadow.py` | 150, new | 12 tests | Copy, then adapt |

## The code added to existing files

```python
# config.py
guardrail_url: str = ""
guardrail_key: str = ""
guardrail_project: str = ""

# gateway.py, after the AI has answered
guardrail.watch([cached_context, task], text)

# main.py, at startup
if guardrail.enabled():
    guardrail.watch_anthropic()

# cv_score_graph.py and cv_build_graph.py, at the start of a run
guardrail.start_run(run.run_id)
```

The remaining lines are imports and comments.

## What to adapt in the helper

- `_JOB_SECTION`: finds the job advert in our prompts. Replace it with whatever outside text the project uses (web pages,
  uploaded documents), or remove it.
- `watch_anthropic()`: remove it if the project doesn't use the Anthropic library.
- The settings import and the logger name.

## Estimating another project

Count these; they decide the size of the work:

| Question | CVTailora | Effect |
|---|---|---|
| How many shared places do AI calls go through? | 2, for all AI calls | About 2 lines each. **No shared place: every AI call needs its own line, so this is the biggest cost** |
| Which AI libraries does it use? | OpenRouter over HTTP, Anthropic | Each further library needs its own hook |
| Does it stream answers? | No | Extra work: collect the full answer first. Not built yet |
| Is the code async Python? | Yes | If not, the helper's background sending must be rewritten |
| Does outside text go into prompts? | Job adverts | One rule for each kind of text |
| Must it block, not only watch? | No | Extra work: wait for the result and handle a refusal. Not built yet |

| Size | Project looks like |
|---|---|
| Small | Async Python, one or two shared places, watch only (CVTailora) |
| Medium | AI calls spread around the code, several AI libraries, or not async |
| Large | Streaming, blocking, or not Python (the helper must be written again) |

## Setup without code, for each project

1. Guardrail dashboard: add the organisation and project, choose the rules, make a key.
2. Hosting: set `GUARDRAIL_URL`, `GUARDRAIL_KEY` and `GUARDRAIL_PROJECT`.
3. Run one AI feature and check that it shows under **Calls**.
