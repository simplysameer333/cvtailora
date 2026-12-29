# Guardrail integration

How CVTailora is connected to the hosted guardrail (`guradrail-framework`). Last updated: 2026-12-29.

**Status:** built, tested and committed locally (`6119127`). Not pushed, so not live. The route (helper or proxy, see
[Why a helper](#why-a-helper-and-not-settings-only)) is still to be confirmed by the owner.

## In short

CVTailora calls its AI exactly as before. After each answer, a small helper sends a copy of the text to the guardrail
in the background. The guardrail records what it *would* have done, and CVTailora ignores the result. Nothing is
blocked, changed or delayed ("Watch only").

```
CVTailora ──── prompt ────> AI provider (OpenRouter / Anthropic)
    │     <─── answer ─────
    │
    └── copy, in the background ──> guardrail /v1/check ──> dashboard: Calls
```

## What was added

| File in `backend/` | Change |
|---|---|
| `services/llm/guardrail.py` (new) | The helper: splits the text, sends it, handles failures |
| `services/llm/gateway.py` | One call to the helper; covers all CV Score and CV Build calls |
| `main.py` | At startup, watches the Anthropic library's shared "create message" function; covers every direct Claude call, LangChain's included |
| `services/graph/cv_score_graph.py`, `cv_build_graph.py` | Give all checks of one run the same trace ID |
| `config.py`, `.env.example` | Three settings |
| `tests/test_guardrail_shadow.py` (new) | 12 tests |

The guardrail project needed no changes.

## What is sent

`POST <GUARDRAIL_URL>/v1/check`, with the headers `Authorization: Bearer <key>` and `X-Guardrail-Project: <project ID>`.

| Text | Sent as |
|---|---|
| CV and the rest of the prompt | `INPUT` |
| Job advert, found by its heading in the prompt | `RETRIEVAL`, marked `third_party` |
| The AI's answer | `OUTPUT` |

- A text repeated within one CV Score or Build is sent once. One CV Score gives about 12 checks.
- System prompts are not sent. Nor is anything from an AI call that failed.
- The guardrail receives the text to check it. In our trial its stored records held no CV text.

## Settings

| Name | Value |
|---|---|
| `GUARDRAIL_URL` | `https://guardrail-service-production.up.railway.app` |
| `GUARDRAIL_KEY` | Organisation key from the dashboard. Secret: only ever in Railway or a local `.env` |
| `GUARDRAIL_PROJECT` | `cvtailora-cvtailora` |

The helper is off until the URL and key are both set. **To switch it off, remove `GUARDRAIL_KEY`.**

## If the guardrail has a problem

| Problem | What happens |
|---|---|
| Down, or refuses the key | CVTailora carries on; one warning in the log for each outage |
| Doesn't answer | Each check gives up after 20 seconds, in the background |
| Many checks waiting | At most 200 wait; further ones are dropped with a warning |

Warnings start with `[guardrail]` and never contain the text or the key.

## Setting it up

1. On the dashboard, as super admin or support: **Projects → New organisation**, then **Add a project**.
2. In the project, under **Choose the rules**, set **Known attacks** and **Keys and secrets** to **Block**. The project
   stays in "Watch only", so nothing is really blocked. Leave **Agent review** and **Your own knowledge** off: they send
   text to another AI, and all organisations share one daily spending limit.
3. In the organisation, under **Keys**, make a key. It is shown only once.
4. Add the three settings to the backend on Railway, and deploy the code.
5. Run one CV Score with a made-up CV. About 12 checks should appear together under **Calls**.

## Why a helper and not settings only

The guardrail also has a proxy: change two addresses and all AI traffic goes through it, with no code.

| | Proxy | Helper (built) |
|---|---|---|
| Code in CVTailora | None | One file and 16 lines |
| Guardrail down | CVTailora's AI stops | CVTailora keeps working |
| AI provider keys | Pass through the guardrail, not stored | Never leave CVTailora |
| Blocking | Built in | Needs more code |

With settings alone, the proxy does not recognise our organisation key. It knows an app by its AI key's fingerprint,
stored in the guardrail's own settings, or by an `X-Guardrail-Key` header that CVTailora does not send.

## Adding a new AI feature

- Use `gateway.complete(...)` or the async Anthropic client (also through LangChain) and it is covered automatically.
- **Not covered:** another AI provider's library, streamed answers, and the synchronous Anthropic client. None are used
  today. If you add one, call `guardrail.watch([prompt], answer)` after the answer arrives.
- Keep job adverts under a `## JOB DESCRIPTION` heading in the prompt, or they are checked as the user's own text.

## Test results (2026-12-29)

- All 283 backend tests passed, and all 19 integration tests on the production image with the guardrail unreachable.
- With the guardrail (`365b4fa`) running locally and a stand-in AI: CV Score, CV Build and cover letter worked, also with
  the guardrail down or not answering. An obvious attack in a job advert was flagged.
- **Not tested:** the live guardrail with a real key, and a real AI.

## Known limits

- Nearly every CV shows as "Changed", because the guardrail always masks personal data such as email addresses.
- A subtly worded attack in a job advert was not noticed.
- A security engineer's CV that mentions attack phrases would be blocked: a false alarm.

Blocking must stay off until these are dealt with. Open work is in [BACKLOG.md](BACKLOG.md), section 4.
