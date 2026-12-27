import hashlib
import html as html_lib
import logging
import time
from datetime import datetime, timezone

import httpx

logger = logging.getLogger("cvtailora")

# ── Error alert cooldown ──────────────────────────────────────────────────────
# Prevents inbox flooding when the same error repeats rapidly.
# Key: (error_type, path) hash — Value: last-sent epoch seconds.
_alert_cooldown: dict[str, float] = {}
_ALERT_COOLDOWN_S = 300  # 5 minutes between identical alerts
# Whatever goes wrong, never spend the email quota that job alerts depend on.
_MAX_ALERTS_PER_HOUR = 10


def _e(value) -> str:
    """Escape text for HTML. Names, job data and AI output are all outsiders' text."""
    return html_lib.escape(str(value or ""))


def _safe_url(url, fallback: str = "") -> str:
    """Only web links reach a reader's inbox; javascript:, data: and the like do not."""
    url = str(url or "")
    return html_lib.escape(url) if url.startswith(("https://", "http://")) else fallback


def _time_ago(dt_str: str | None) -> str:
    if not dt_str:
        return ""
    try:
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        diff = int((datetime.now(timezone.utc) - dt).total_seconds())
        if diff < 3600:
            return f"{diff // 60}m ago"
        if diff < 86400:
            return f"{diff // 3600}h ago"
        return f"{diff // 86400}d ago"
    except Exception:
        return ""


def _fmt_salary(job: dict) -> str:
    lo = job.get("job_min_salary")
    hi = job.get("job_max_salary")
    if not lo and not hi:
        return ""
    cur = job.get("job_salary_currency") or "$"
    period_raw = job.get("job_salary_period") or ""
    period = "/yr" if period_raw == "YEAR" else "/hr" if period_raw == "HOUR" else ""
    def fmt(n: float) -> str:
        return f"{round(n / 1000)}K" if n >= 1000 else str(int(n))
    if lo and hi:
        return f"{cur}{fmt(lo)}–{fmt(hi)}{period}"
    return f"{cur}{fmt(lo or hi)}{period}"


async def send_quality_alert(session_id: str, aggregated: dict, resume_json: dict) -> None:
    """Log a quality alert warning. Email delivery is log-only."""
    scores = [
        f"{r['model'].upper()}={r['score']}/100"
        for r in aggregated.get("evaluator_results", [])
    ]
    logger.warning(
        "[quality-alert] session=%s min_score=%s all_passed=%s evaluators=[%s]",
        session_id,
        aggregated.get("min_score"),
        aggregated.get("all_passed"),
        ", ".join(scores),
    )


async def send_no_results_email(
    user_email: str,
    user_name: str,
    alert_name: str,
) -> bool:
    """Notify the user that today's search returned no matching jobs."""
    from config import settings

    if not settings.brevo_api_key:
        raise RuntimeError("BREVO_API_KEY is not set — add it to .env and Railway")

    frontend_url = settings.frontend_url
    html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,sans-serif;background:#f8fafc;margin:0;padding:0;">
  <div style="max-width:600px;margin:32px auto;padding:0 16px;">
    <div style="background:#2B579A;border-radius:16px 16px 0 0;padding:28px 32px;">
      <div style="font-size:22px;font-weight:700;color:#fff;letter-spacing:-0.3px;">CVTailora</div>
      <div style="font-size:13px;color:#bfdbfe;margin-top:4px;">Your daily job alert</div>
    </div>
    <div style="background:#f8fafc;padding:28px 32px 24px;">
      <p style="font-size:16px;color:#1e293b;margin:0 0 8px;">Hi {_e(user_name)},</p>
      <p style="font-size:14px;color:#475569;margin:0 0 20px;">
        We searched for jobs matching your alert <strong>&ldquo;{_e(alert_name)}&rdquo;</strong>
        but didn&rsquo;t find any results today.
        We&rsquo;ll keep checking and email you as soon as matching jobs appear.
      </p>
      <p style="font-size:13px;color:#64748b;margin:0 0 24px;">
        You can also search manually or update your alert tags to broaden the results.
      </p>
      <div style="text-align:center;">
        <a href="{frontend_url}/jobs"
           style="display:inline-block;background:#2B579A;color:#fff;font-size:14px;
                  font-weight:600;padding:12px 28px;border-radius:10px;text-decoration:none;">
          Search Jobs &rarr;
        </a>
      </div>
    </div>
    <div style="background:#f1f5f9;border-radius:0 0 16px 16px;padding:16px 32px;text-align:center;">
      <p style="font-size:11px;color:#94a3b8;margin:0;">
        You&rsquo;re receiving this because you set up a job alert on CVTailora.<br>
        <a href="{frontend_url}/jobs" style="color:#64748b;">Manage your alerts</a>
      </p>
    </div>
  </div>
</body>
</html>"""

    payload = {
        "sender": {"name": "CVTailora Alerts", "email": settings.brevo_sender_email},
        "to": [{"email": user_email, "name": user_name}],
        "subject": f"Your job alert: {alert_name} — No matching jobs today",
        "htmlContent": html,
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                headers={"api-key": settings.brevo_api_key, "Content-Type": "application/json"},
            )
            resp.raise_for_status()
        logger.info("[job-alert] Sent no-results notification to %s", user_email)
        return True
    except httpx.HTTPStatusError as exc:
        logger.error("[job-alert] Brevo error (no-results) %s: %s", exc.response.status_code, exc.response.text)
        raise RuntimeError(f"Brevo {exc.response.status_code}: {exc.response.text}") from exc
    except Exception as exc:
        logger.error("[job-alert] Brevo error (no-results) to %s: %s", user_email, exc)
        raise RuntimeError(str(exc)) from exc


async def send_job_alert_email(
    user_email: str,
    user_name: str,
    alert_name: str,
    jobs: list[dict],
    resent: bool = False,
) -> bool:
    """Send a daily job alert digest via Brevo HTTP API. Returns True on success.

    resent=True means there were no NEW postings since last time, so we're
    resending the current top matches (never send an empty day) — the subject
    and intro copy make clear these aren't brand-new results.
    """
    from config import settings

    if not settings.brevo_api_key:
        raise RuntimeError("BREVO_API_KEY is not set — add it to .env and Railway")

    html = _render_alert_email(user_name, alert_name, jobs, settings.frontend_url, resent=resent)
    n = len(jobs)
    subject = (
        f"Your job alert: {alert_name} — {n} current match{'es' if n != 1 else ''}"
        if resent else
        f"Your job alert: {alert_name} — Top {n} job{'s' if n != 1 else ''}"
    )

    payload = {
        "sender": {"name": "CVTailora Alerts", "email": settings.brevo_sender_email},
        "to": [{"email": user_email, "name": user_name}],
        "subject": subject,
        "htmlContent": html,
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                headers={"api-key": settings.brevo_api_key, "Content-Type": "application/json"},
            )
            resp.raise_for_status()
        logger.info("[job-alert] Sent alert email to %s via Brevo", user_email)
        return True
    except httpx.HTTPStatusError as exc:
        body = exc.response.text
        logger.error("[job-alert] Brevo HTTP %s for %s: %s", exc.response.status_code, user_email, body)
        raise RuntimeError(f"Brevo {exc.response.status_code}: {body}") from exc
    except Exception as exc:
        logger.error("[job-alert] Brevo error sending to %s: %s", user_email, exc)
        raise RuntimeError(str(exc)) from exc


def _render_alert_email(
    user_name: str,
    alert_name: str,
    jobs: list[dict],
    frontend_url: str,
    resent: bool = False,
) -> str:
    emp_type_map = {
        "FULLTIME": "Full-time",
        "PARTTIME": "Part-time",
        "CONTRACTOR": "Contract",
        "INTERN": "Internship",
    }

    job_cards_html = ""
    for job in jobs:
        initials = _e((job.get("employer_name") or "?")[:2].upper())
        job = {k: _e(v) if isinstance(v, str) and not k.endswith(("_link", "_logo", "_utc")) else v
               for k, v in job.items()}
        title = job.get("job_title", "Untitled Role")
        employer = job.get("employer_name", "")
        publisher = job.get("job_publisher", "")

        location = ", ".join(filter(None, [
            job.get("job_city"), job.get("job_state"), job.get("job_country"),
        ]))
        emp_type = emp_type_map.get(job.get("job_employment_type", ""), "")
        is_remote = job.get("job_is_remote", False)

        apply_link = _safe_url(job.get("job_apply_link"), f"{frontend_url}/jobs")

        salary = _fmt_salary(job)
        posted = _time_ago(job.get("job_posted_at_datetime_utc"))
        skills = [_e(s) for s in (job.get("job_required_skills") or [])[:4]]

        # Logo: use employer_logo from JSearch when available, else coloured initials
        logo_url = _safe_url(job.get("employer_logo"))
        if logo_url:
            logo_cell = (
                f'<img src="{logo_url}" width="48" height="48" alt="{initials}" '
                f'style="border-radius:10px;border:1px solid #f1f5f9;display:block;background:#fff;" />'
            )
        else:
            _colours = ["#2B579A","#0f766e","#6d28d9","#b45309","#be185d","#065f46","#1d4ed8"]
            bg = _colours[sum(ord(c) for c in employer) % len(_colours)]
            logo_cell = (
                f'<div style="width:48px;height:48px;border-radius:10px;'
                f'background:{bg};text-align:center;line-height:48px;'
                f'font-size:15px;font-weight:700;color:#fff;">{initials}</div>'
            )

        via_html = (
            f' <span style="color:#94a3b8;font-size:11px;">via {publisher}</span>'
            if publisher else ""
        )

        # Salary · posted
        sal_parts = []
        if salary:
            sal_parts.append(f'<span style="font-weight:600;color:#0f172a;">{salary}</span>')
        if posted:
            sal_parts.append(f'<span style="color:#94a3b8;">{posted}</span>')
        sal_html = (
            f'<div style="font-size:12px;margin:6px 0 4px;">'
            f'{"&nbsp;&middot;&nbsp;".join(sal_parts)}</div>'
            if sal_parts else ""
        )

        # Location · type · remote
        meta_parts = list(filter(None, [location, emp_type, "Remote" if is_remote else ""]))
        meta_html = (
            f'<div style="font-size:12px;color:#94a3b8;margin-bottom:8px;">'
            f'{"&nbsp;&middot;&nbsp;".join(meta_parts)}</div>'
            if meta_parts else ""
        )

        # Skill chips
        skills_html = ""
        if skills:
            chips = "".join(
                f'<span style="display:inline-block;background:#f1f5f9;color:#475569;'
                f'font-size:11px;padding:3px 8px;border-radius:6px;'
                f'margin:0 4px 4px 0;">{s}</span>'
                for s in skills
            )
            skills_html = f'<div style="margin-bottom:6px;">{chips}</div>'

        btn = (
            f'<a href="{apply_link}" '
            f'style="display:inline-block;background:#2B579A;color:#fff;font-size:12px;'
            f'font-weight:600;padding:6px 14px;border-radius:8px;text-decoration:none;'
            f'white-space:nowrap;">Apply &rarr;</a>'
        )

        job_cards_html += f"""
        <div style="border:1px solid #e2e8f0;border-radius:12px;padding:14px 18px;
                    margin-bottom:10px;background:#fff;">
          <table width="100%" cellpadding="0" cellspacing="0">
            <tr>
              <td width="60" valign="top" style="padding-right:12px;">
                {logo_cell}
              </td>
              <td valign="top">
                <table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:4px;">
                  <tr>
                    <td valign="top">
                      <div style="font-size:15px;font-weight:600;color:#0f172a;margin-bottom:2px;">{title}</div>
                      <div style="font-size:13px;color:#475569;">{employer}{via_html}</div>
                    </td>
                    <td valign="top" align="right" style="padding-left:8px;">{btn}</td>
                  </tr>
                </table>
                {sal_html}
                {meta_html}
                {skills_html}
              </td>
            </tr>
          </table>
        </div>"""

    count = len(jobs)
    count_label = (
        f"{count} current match{'es' if count != 1 else ''}"
        if resent else
        f"Top {count} job{'s' if count != 1 else ''}"
    )
    # Intro line: a resend (no new postings since last time) is framed honestly
    # so the user isn't misled into thinking these are brand-new results.
    intro_html = (
        (f"No new postings since your last alert, so here are your "
         f"<strong>{count_label}</strong> for <strong>&ldquo;{_e(alert_name)}&rdquo;</strong>.")
        if resent else
        (f"Here are your <strong>{count_label}</strong> matching your alert "
         f"<strong>&ldquo;{_e(alert_name)}&rdquo;</strong>.")
    )

    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
</head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,sans-serif;
             background:#f8fafc;margin:0;padding:0;">
  <div style="max-width:600px;margin:32px auto;padding:0 16px;">

    <div style="background:#2B579A;border-radius:16px 16px 0 0;padding:28px 32px;">
      <div style="font-size:22px;font-weight:700;color:#fff;letter-spacing:-0.3px;">CVTailora</div>
      <div style="font-size:13px;color:#bfdbfe;margin-top:4px;">Your daily job alert</div>
    </div>

    <div style="background:#f8fafc;padding:28px 32px 16px;">
      <p style="font-size:16px;color:#1e293b;margin:0 0 6px;">Hi {_e(user_name)},</p>
      <p style="font-size:14px;color:#475569;margin:0 0 24px;">
        {intro_html}
      </p>

      {job_cards_html}

      <div style="text-align:center;margin:28px 0 8px;">
        <a href="{frontend_url}/jobs"
           style="display:inline-block;background:#f1f5f9;color:#2B579A;font-size:14px;
                  font-weight:600;padding:12px 28px;border-radius:10px;
                  text-decoration:none;border:1px solid #e2e8f0;">
          Search more jobs on CVTailora &rarr;
        </a>
      </div>
    </div>

    <div style="background:#f1f5f9;border-radius:0 0 16px 16px;
                padding:16px 32px;text-align:center;">
      <p style="font-size:11px;color:#94a3b8;margin:0;">
        You&rsquo;re receiving this because you set up a job alert on CVTailora.<br>
        <a href="{frontend_url}/jobs" style="color:#64748b;">Manage your alerts</a>
      </p>
    </div>

  </div>
</body>
</html>"""


# ── Scheduler failure alert ───────────────────────────────────────────────────

async def send_scheduler_failure_alert(failed: int, total: int, sample_errors: list[str]) -> None:
    """Email tech support when JSearch fails for one or more alerts in a daily run.

    Sends a single summary email per run — never one per alert — so a full
    JSearch outage doesn't flood the inbox.  Silently swallows delivery errors.
    """
    from config import settings

    if not settings.brevo_api_key:
        logger.warning("[scheduler-alert] No Brevo key — skipping failure notification")
        return

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    errors_html = "".join(
        f'<li style="font-size:12px;color:#475569;margin-bottom:4px;">{_e(e)}</li>'
        for e in sample_errors[:5]
    )

    html = f"""<!DOCTYPE html>
<html>
<body style="font-family:system-ui,sans-serif;background:#f8fafc;margin:0;padding:20px;">
  <div style="max-width:600px;margin:0 auto;background:#fff;border-radius:12px;
              border:1px solid #e2e8f0;overflow:hidden;">
    <div style="background:#b45309;padding:20px 24px;">
      <h1 style="color:#fff;font-size:18px;margin:0;">&#9888; Job Alert Scheduler — JSearch Failures</h1>
      <p style="color:#fde68a;font-size:13px;margin:6px 0 0;">CVTailora Daily Run · {timestamp}</p>
    </div>
    <div style="padding:24px;">
      <p style="font-size:14px;color:#1e293b;margin:0 0 16px;">
        <strong>{failed} of {total}</strong> active alert(s) could not be processed today because
        JSearch returned an error or timed out after 3 retries.
        Affected users were <strong>not</strong> emailed — their alerts will retry tomorrow.
      </p>
      {"<p style='font-size:13px;font-weight:600;color:#334155;margin:0 0 8px;'>Sample errors:</p><ul style='margin:0;padding-left:20px;'>" + errors_html + "</ul>" if sample_errors else ""}
      <p style="font-size:12px;color:#64748b;margin:16px 0 0;">
        Check Railway logs for full details.  If this repeats, verify RAPIDAPI_KEY and
        JSearch quota on the RapidAPI dashboard.
      </p>
    </div>
  </div>
</body>
</html>"""

    payload = {
        "sender": {"name": "CVTailora Alerts", "email": settings.brevo_sender_email},
        "to": [{"email": settings.support_email, "name": "CVTailora Ops"}],
        "subject": f"[CVTailora] Job alert scheduler: {failed}/{total} alerts failed ({timestamp})",
        "htmlContent": html,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                headers={"api-key": settings.brevo_api_key, "Content-Type": "application/json"},
            )
            resp.raise_for_status()
        logger.info("[scheduler-alert] Sent failure summary to support (%d/%d failed)", failed, total)
    except Exception as exc:
        logger.warning("[scheduler-alert] Could not send failure summary: %s", exc)


# ── Error alert ────────────────────────────────────────────────────────────────

async def send_error_alert(method: str, path: str, exc: Exception, tb: str) -> None:
    """Email an unhandled-exception alert to the ops inbox via Brevo.

    Silently swallows any delivery failure — must never raise.
    Applies a per-(error_type, path) cooldown to prevent flooding.
    """
    from config import settings

    if not settings.brevo_api_key:
        return  # no email configured — dev mode

    exc_type = type(exc).__name__
    cooldown_key = hashlib.md5(f"{exc_type}:{path}".encode()).hexdigest()
    now = time.monotonic()
    if now - _alert_cooldown.get(cooldown_key, 0) < _ALERT_COOLDOWN_S:
        return  # already alerted recently for this error + path
    for key in [k for k, sent in _alert_cooldown.items() if now - sent > 3600]:
        del _alert_cooldown[key]
    if len(_alert_cooldown) >= _MAX_ALERTS_PER_HOUR:
        return
    _alert_cooldown[cooldown_key] = now

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    subject = f"[CVTailora ERROR] {method} {path} — {exc_type}"

    # Truncate traceback to keep email manageable
    tb_truncated = tb[-4000:] if len(tb) > 4000 else tb

    html = f"""<!DOCTYPE html>
<html>
<body style="font-family:system-ui,sans-serif;background:#f8fafc;margin:0;padding:20px;">
  <div style="max-width:640px;margin:0 auto;background:#fff;border-radius:12px;
              border:1px solid #e2e8f0;overflow:hidden;">

    <!-- Header -->
    <div style="background:#dc2626;padding:20px 24px;">
      <h1 style="color:#fff;font-size:18px;margin:0;">🚨 Unhandled Server Exception</h1>
      <p style="color:#fecaca;font-size:13px;margin:6px 0 0;">CVTailora Production Alert</p>
    </div>

    <div style="padding:24px;">
      <!-- Meta -->
      <table style="width:100%;border-collapse:collapse;margin-bottom:20px;">
        <tr>
          <td style="padding:6px 0;color:#64748b;font-size:13px;width:120px;">Time</td>
          <td style="padding:6px 0;font-size:13px;font-weight:600;color:#0f172a;">{timestamp}</td>
        </tr>
        <tr>
          <td style="padding:6px 0;color:#64748b;font-size:13px;">Request</td>
          <td style="padding:6px 0;font-size:13px;font-weight:600;color:#0f172a;">{_e(method)} {_e(path)}</td>
        </tr>
        <tr>
          <td style="padding:6px 0;color:#64748b;font-size:13px;">Error type</td>
          <td style="padding:6px 0;font-size:13px;font-weight:600;color:#dc2626;">{exc_type}</td>
        </tr>
        <tr>
          <td style="padding:6px 0;color:#64748b;font-size:13px;">Message</td>
          <td style="padding:6px 0;font-size:13px;color:#0f172a;">{_e(str(exc)[:500])}</td>
        </tr>
      </table>

      <!-- Traceback -->
      <p style="font-size:13px;font-weight:600;color:#334155;margin:0 0 8px;">Traceback</p>
      <pre style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;
                  padding:14px;font-size:11px;color:#334155;overflow:auto;
                  white-space:pre-wrap;word-break:break-all;margin:0;">{_e(tb_truncated)}</pre>
    </div>

    <div style="padding:16px 24px;border-top:1px solid #e2e8f0;text-align:center;">
      <p style="color:#94a3b8;font-size:11px;margin:0;">
        CVTailora error monitoring · reply to this email if urgent
      </p>
    </div>
  </div>
</body>
</html>"""

    payload = {
        "sender": {"name": "CVTailora Alerts", "email": settings.brevo_sender_email},
        "to": [{"email": settings.support_email, "name": "CVTailora Ops"}],
        "subject": subject,
        "htmlContent": html,
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                headers={"api-key": settings.brevo_api_key, "Content-Type": "application/json"},
            )
            resp.raise_for_status()
        logger.info("[error-alert] Sent alert email for %s on %s %s", exc_type, method, path)
    except Exception as email_exc:
        # Never let alert delivery failure mask the original error
        logger.warning("[error-alert] Failed to send alert email: %s", email_exc)


async def send_interview_prep_email(
    user_email: str,
    user_name: str,
    role: str,
    questions: list[dict],
    prep_tip: str,
) -> bool:
    """Email the user their generated interview questions + answers guidance."""
    from config import settings

    if not settings.brevo_api_key:
        raise RuntimeError("BREVO_API_KEY is not set — add it to .env and Railway")

    frontend_url = settings.frontend_url

    def _q_html(i: int, q: dict) -> str:
        points = "".join(
            f'<li style="font-size:13px;color:#475569;margin:2px 0;">{_e(p)}</li>'
            for p in (q.get("key_points") or [])
        )
        return f"""
      <div style="background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:16px 20px;margin:0 0 12px;">
        <div style="font-size:11px;font-weight:700;color:#059669;text-transform:uppercase;letter-spacing:0.5px;">{_e(q.get("category"))}</div>
        <div style="font-size:15px;font-weight:600;color:#0f172a;margin:4px 0 6px;">{i}. {_e(q.get("question"))}</div>
        <div style="font-size:12px;color:#64748b;margin:0 0 8px;"><em>Why they ask: {_e(q.get("why_asked"))}</em></div>
        <div style="font-size:12px;font-weight:600;color:#334155;">Cover these points:</div>
        <ul style="margin:4px 0 0;padding-left:18px;">{points}</ul>
      </div>"""

    questions_html = "".join(_q_html(i + 1, q) for i, q in enumerate(questions))
    tip_html = (
        f'<div style="background:#ecfdf5;border:1px solid #a7f3d0;border-radius:12px;'
        f'padding:14px 20px;margin:16px 0 0;font-size:13px;color:#065f46;">'
        f'<strong>Prep tip:</strong> {_e(prep_tip)}</div>'
        if prep_tip else ""
    )

    html = f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,sans-serif;background:#f8fafc;margin:0;padding:0;">
  <div style="max-width:640px;margin:32px auto;padding:0 16px;">
    <div style="background:#0f3d3e;border-radius:16px 16px 0 0;padding:28px 32px;">
      <div style="font-size:22px;font-weight:700;color:#fff;letter-spacing:-0.3px;">CVTailora</div>
      <div style="font-size:13px;color:#6ee7b7;margin-top:4px;">Your interview prep pack</div>
    </div>
    <div style="background:#f8fafc;padding:28px 32px 24px;">
      <p style="font-size:16px;color:#1e293b;margin:0 0 8px;">Hi {_e(user_name)},</p>
      <p style="font-size:14px;color:#475569;margin:0 0 20px;">
        Here are your <strong>{len(questions)} most likely interview questions</strong>
        for the <strong>{_e(role) or "target"}</strong> role — with why each gets asked
        and the points to hit in your answer.
      </p>
      {questions_html}
      {tip_html}
      <div style="text-align:center;margin-top:24px;">
        <a href="{frontend_url}/interview-prep"
           style="display:inline-block;background:#059669;color:#fff;font-size:14px;
                  font-weight:600;padding:12px 28px;border-radius:10px;text-decoration:none;">
          Generate more questions &rarr;
        </a>
      </div>
    </div>
    <div style="background:#f1f5f9;border-radius:0 0 16px 16px;padding:16px 32px;text-align:center;">
      <p style="font-size:11px;color:#94a3b8;margin:0;">
        You requested this interview prep pack on CVTailora.
      </p>
    </div>
  </div>
</body>
</html>"""

    payload = {
        "sender": {"name": "CVTailora", "email": settings.brevo_sender_email},
        "to": [{"email": user_email, "name": user_name}],
        "subject": f"Your {len(questions)} interview questions — {role or 'your target role'}",
        "htmlContent": html,
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                json=payload,
                headers={"api-key": settings.brevo_api_key, "Content-Type": "application/json"},
            )
            resp.raise_for_status()
        logger.info("[interview-prep] Emailed %d questions to %s", len(questions), user_email)
        return True
    except httpx.HTTPStatusError as exc:
        logger.error("[interview-prep] Brevo error %s: %s", exc.response.status_code, exc.response.text)
        raise RuntimeError(f"Brevo {exc.response.status_code}: {exc.response.text}") from exc
    except Exception as exc:
        logger.error("[interview-prep] Brevo error to %s: %s", user_email, exc)
        raise RuntimeError(str(exc)) from exc
