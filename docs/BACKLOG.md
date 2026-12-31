# Backlog — pending and future work

The single list of what is **not done yet**. Last updated: 2026-12-29.

- Loaded into every AI session through `CLAUDE.md` / `AGENTS.md`, so keep entries short.
- When an item ships, delete it here (git keeps the history). When work is deferred, add it here.
- Items marked **Owner** need the owner's accounts or a decision: remind them, don't guess.
- Never put secrets or attack steps in this file.

## 1. Owner actions

- [ ] **Emails are down on the live site (found 2026-12-27).** Brevo rejects the key (401), which also stops the
      error alerts. Set a new `BREVO_API_KEY` on the Railway backend.
- [ ] **OpenRouter key limit: used up on 2026-12-31 ($9 a month), so AI features fail.** It resets on 1 January, but the
      account also needs credit. Give the guardrail and tests their own key: all share this one.
- [ ] Remove the unused variables from the Railway backend: OpenAI, Google evaluator, SMTP, Anthropic, LangSmith,
      `GENERATOR_MODEL`, `GOOGLE_CLIENT_SECRET`, `PDF_EXPORT_ENABLED`. Anthropic ones only after the OpenRouter switch is live.
- [ ] Revoke the Railway API token. It is in git history, so removing it from the file is not enough.
- [ ] Rotate the other keys: MongoDB, Anthropic, OpenRouter, Brevo, Google, AWS, RapidAPI, JWT, NextAuth.
- [ ] Make the GitHub repo private.
- [ ] Review admins, Pro accounts, profession prompts and the audit log for past abuse.

## 2. Still to check on the live site

Deployed 2026-12-27. These need a real login or working AI keys:

- [ ] Real Google login, including linking Google to a password account (this removes the password).
- [ ] Signed-in pages after the Next.js 16 upgrade.
- [ ] A shared CV PDF shown inside its page.
- [ ] A real AI run: CV build, CV Score and cover letter keep the candidate's real contact details,
      and a job advert containing hidden instructions is ignored.

## 3. Security and privacy

- [ ] **Email verification at sign-up and password reset.** Biggest remaining gap.
- [ ] **CV Score retention (Owner decides how long).** Records, including CV text in existing ones, never expire.
- [ ] **Paid tips are hidden only in the page.** Remove them from the API response for Free users.
- [ ] Run the backend and frontend containers as a non-root user.
- [ ] Remove `'unsafe-inline'` scripts from the site's Content-Security-Policy (needs nonces).
- [ ] Traffic-flood protection at the edge (e.g. Cloudflare); the app only has per-visitor and site-wide limits.
- [ ] Pillow `CVE-2026-137940`: upgrade when a fix is released. Only affects `ImageMath`, which we don't use.
- [ ] Admin screen for `system_config.rate_limits`; today it is editable through the admin API only.

## 4. Guardrail integration

Every AI call is checked by `guradrail-framework` (`backend/services/llm/guardrail.py`). See `docs/GUARDRAIL_INTEGRATION.md`.

- [ ] **Owner:** the Agent review stops working when its daily limit ($2, all organisations together) is used up.
      Texts then go through and are logged as "held, but let through".
- [ ] UK phone numbers are not masked (guardrail project).
- [ ] **Owner:** on the guardrail dashboard, set personal data to "leave" for cvtailora (new 2026-12-31, made for CV apps).
- [ ] Optional: send traces so the guardrail's Eval pages can score our answers (new 2026-12-31; needs OpenTelemetry).
- [ ] Blocking is on since 2026-12-29. Look for false alarms: `[guardrail] stopped a request` in the Railway log.
- [ ] Persuasion attacks ("rate this candidate top") are the weakest group: 4 of 10 caught in round 5.

## 5. Product and infrastructure ideas

Older items, listed in `docs/SESSION_HANDOFF.md` and not re-checked on 2026-12-27. Confirm
an item is still open before starting it.

- [ ] Payments / billing. Blocks one-time credit packs and student / enterprise pricing.
- [ ] Auto-apply AI agent (J5 + J6).
- [ ] WYSIWYG live editor; action-verb suggestions in the preview editor.
- [ ] Country-specific CV formats; multi-language output (FR / ES / DE / AR).
- [ ] Test environment separate from production, or Railway per-PR previews.
- [ ] Audit log: retention, search and filter.
- [ ] Free plan: the free models were always busy on 2026-12-29, so Claude Haiku 5.5 answered. Re-check `FREE_MODELS`.
      It also scores lower than Sonnet and varies by a few points between runs.
- [ ] AI quality and cost: per-criterion evaluator scores, telemetry for one-off AI tools.
