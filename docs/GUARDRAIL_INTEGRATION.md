# Guardrail integration: code changes

What we changed in CVTailora (Python, FastAPI) to connect it to the guardrail, for estimating the same work in
similar projects.

**The main step: every AI call goes through one function, `gateway.complete()`.** The guardrail is connected there once,
so no feature can forget it. A test fails if anyone adds a direct call to an AI vendor.

## Changes in `backend/`

| # | File | Change | In another project |
|---|---|---|---|
| 1 | `services/llm/guardrail.py` (about 150 lines, new) | Sends the texts, waits for the decision in enforce mode | Copy, then adapt (see below) |
| 2 | `services/llm/gateway.py` (4 lines) | Checks the prompt and the answer | Once, in the shared AI function |
| 3 | `config.py` | Six settings: URL, key, project, mode, checks on or off, steps on or off | Same |
| 4 | `services/graph/` (runner, store, two flows) | One trace for each run; a stopped run ends and says why | Only for multi-step AI jobs |
| 5 | `routers/`, `cv_check_flow.py` | Shows the reason instead of a general error; no retry | Wherever errors are caught and replaced |
| 6 | `tests/test_guardrail.py` | Watching, stopping, guardrail down or slow | Copy, then adapt |
| 7 | `services/tracing.py` (about 100 lines, new), `tests/test_tracing.py` | Sends the steps of each run (see below) | Copy; change the app's name |
| 8 | 14 services with an AI call | One line each, `@traced("Write a cover letter")`, names the step | One line for each feature |

## Watch or enforce

| `GUARDRAIL_MODE` | What happens |
|---|---|
| `shadow` (default; `watch` is our older name for it) | A copy is checked in the background. Nothing changes for the user |
| `enforce` | The check runs while the AI works. A blocked text ends the request with a message that names the support address and a reference; support finds the reference in the log (`[guardrail] stopped a request`). A held text (the AI review was unsure or gave no answer) goes through and is logged |

- What is stopped is chosen on the guardrail's dashboard, under **Go live**. Both switches are needed.
- `GUARDRAIL_CHECKS_ENABLED=false` switches all checks off. The dashboard has the same switch for each project; checks run only when both are on.
- If the guardrail is down, or needs more than 10 seconds, the AI call goes on unchecked.

## Steps of each run, for Process mining and Eval

With `GUARDRAIL_EVALS_ENABLED=true` the app also sends its steps, in the OpenTelemetry standard: "Score a CV" > "Score Skills" > AI call.
The dashboard draws each request from them. **Evals** must also be on for the project on the dashboard's Projects page.

- Sent: names, times, models, token counts and the kind of an error. Never a text of a CV, job advert, prompt, answer or error message.
- Checks and steps of one request share an id, so a blocked text shows in the same flow.
- Steps go out in the background. A guardrail that is down changes nothing for the user.
- A test fails when a function calls the AI without a step name.

## What to adapt in the helper

- `_JOB_SECTION`: finds the job advert in our prompts. Replace it with whatever outside text the project uses (web pages,
  uploaded documents), or remove it.
- The message and support address in `GuardrailStopped`, the settings import and the logger name.

## Estimating another project

| Question | CVTailora | Effect |
|---|---|---|
| How many places call an AI? | 17 besides the gateway | **The biggest cost.** Each one moves to the shared function first |
| Does it stream answers? | No | Extra work: collect the full answer first. Not built yet |
| Is the code async Python? | Yes | If not, the helper must be rewritten |
| Does outside text go into prompts? | Job adverts | One rule for each kind of text |
| Must it block, not only watch? | Yes | Each place that catches errors must let the refusal through |

| Size | Project looks like |
|---|---|
| Small | Async Python, one shared AI function, watch only |
| Medium | AI calls spread around the code, or it must block (CVTailora) |
| Large | Streaming, or not Python |

## Compared with the guardrail's own guide

Checked against its version of 2026-12-31 (`docs/integrate.md` there). Two choices differ on purpose:

| Case in enforce mode | Its guide | CVTailora |
|---|---|---|
| Held text, or no answer from the guardrail | Stop | Goes on and is logged, so an outage stops no user (owner, 2026-12-29) |
| Personal data in the answer of the check | Use the masked text | Ignored: a CV needs its contact details |

Not used: its ready-made Python client (it cannot tell a job advert from the user's text) and session ids (we have no
conversations).

## Setup without code, for each project

1. Guardrail dashboard: add the organisation and project, choose the rules, make a key.
2. Hosting: set `GUARDRAIL_URL`, `GUARDRAIL_KEY` and `GUARDRAIL_PROJECT`.
3. Run one AI feature and check that it shows under **Calls**.
4. To see the steps: switch **Evals** on for the project, then set `GUARDRAIL_EVALS_ENABLED=true`.
5. To block: choose what to stop under **Go live**, then set `GUARDRAIL_MODE=enforce`.
