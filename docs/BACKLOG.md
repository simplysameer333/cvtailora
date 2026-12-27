# Backlog — pending and future work

The single list of what is **not done yet**. Last updated: 2026-12-27.

- Loaded into every AI session through `CLAUDE.md` / `AGENTS.md`, so keep entries short.
- When an item ships, delete it here (git keeps the history). When work is deferred, add it here.
- Items marked **Owner** need the owner's accounts or a decision: remind them, don't guess.
- Never put secrets or attack steps in this file.

## 1. Before the next deploy (Owner)

The security-hardening commits (`399743b` to `47af803`) are local only until pushed.

- [ ] Revoke the Railway API token. It is in git history, so removing it from the file is not enough.
- [ ] Rotate the other keys: MongoDB, Anthropic, OpenRouter, Brevo, Google, AWS, RapidAPI, JWT, NextAuth.
- [ ] Make the GitHub repo private, ideally before pushing this file.
- [ ] Railway backend: set `GOOGLE_CLIENT_ID` to the frontend's value, or Google login returns 503.
- [ ] Railway backend: `JWT_SECRET` random, 32+ characters (changing it signs everyone out), and
      `DEV_BYPASS_AUTH=false`. The server refuses to start if either is unsafe.
- [ ] Review admins, Pro accounts, profession prompts and the audit log for past abuse.

## 2. Check right after deploying

Not tested in the hardening work:

- [ ] Real Google login, including linking Google to a password account (this removes the password).
- [ ] Signed-in pages after the Next.js 16 upgrade.
- [ ] A shared CV PDF shown inside its page.
- [ ] A real AI run: CV build, CV Score and cover letter keep the candidate's real contact details,
      and a job advert containing hidden instructions is ignored.
- [ ] A scanned CV on Railway: its CPU may be slower than the 90 s parsing limit assumes.

## 3. Security and privacy

- [ ] **Email verification at sign-up and password reset.** Biggest remaining gap.
- [ ] **CV Score retention (Owner decides how long).** Records, including CV text in existing ones, never expire.
- [ ] **Paid tips are hidden only in the page.** Remove them from the API response for Free users.
- [ ] Run the backend and frontend containers as a non-root user.
- [ ] Remove `'unsafe-inline'` scripts from the site's Content-Security-Policy (needs nonces).
- [ ] Traffic-flood protection at the edge (e.g. Cloudflare); the app only has per-visitor and site-wide limits.
- [ ] Pillow `CVE-2026-137940`: upgrade when a fix is released. Only affects `ImageMath`, which we don't use.
- [ ] Admin screen for `system_config.rate_limits`; today it is editable through the admin API only.

## 4. Guardrail integration — on hold

- [ ] Integrate the owner's Java `guradrail-framework` once it has a stable version. Don't start before the owner says so.

## 5. Product and infrastructure ideas

Older items, listed in `docs/SESSION_HANDOFF.md` and not re-checked on 2026-12-27. Confirm
an item is still open before starting it.

- [ ] Payments / billing. Blocks one-time credit packs and student / enterprise pricing.
- [ ] Auto-apply AI agent (J5 + J6).
- [ ] WYSIWYG live editor; action-verb suggestions in the preview editor.
- [ ] Country-specific CV formats; multi-language output (FR / ES / DE / AR).
- [ ] Test environment separate from production, or Railway per-PR previews.
- [ ] Audit log: retention, search and filter.
- [ ] AI quality and cost: per-criterion evaluator scores, telemetry for one-off AI tools.
