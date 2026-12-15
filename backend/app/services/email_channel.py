# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Email notification channel — provider-agnostic sender.

One interface, swappable provider behind ``EMAIL_PROVIDER``:
  - ``none``      → no-op stub that logs ``email_stub`` (default; web channel still works)
  - ``resend``    → Resend HTTP API (RESEND_API_KEY), the provider chosen on 6 Dec 2026 (#488)
  - ``sendgrid``  → Twilio SendGrid HTTP API (SENDGRID_API_KEY)

All sends are best-effort: failures are logged, never raised, so they can't break the
pipeline. ``delivery_configured`` says whether a send can really go out: the camera alert
emails (``domain/camera_alert_emails.py``) mark a row emailed only then, never for the stub.
"""

import httpx
import structlog

from app.config import settings

logger = structlog.get_logger()


_PROVIDER_KEYS = {"resend": "RESEND_API_KEY", "sendgrid": "SENDGRID_API_KEY"}


def delivery_configured() -> bool:
    """A real provider is named and has its sender and key: a send can reach an inbox."""
    key_name = _PROVIDER_KEYS.get((settings.EMAIL_PROVIDER or "none").lower())
    return bool(key_name and settings.EMAIL_FROM and getattr(settings, key_name))


async def send_email(to: str, subject: str, body: str, html: str | None = None) -> bool:
    """Send one notification email, plain text plus ``html`` when given. Returns True if
    dispatched (or stubbed), False on error."""
    if not to:
        return False
    provider = (settings.EMAIL_PROVIDER or "none").lower()

    if provider == "none":
        logger.info("email_stub", to=to, subject=subject)
        return True

    sender = settings.EMAIL_FROM
    if not sender:
        logger.warning("email_not_sent_missing_from", provider=provider)
        return False

    try:
        if provider == "resend":
            return await _send_resend(sender, to, subject, body, html)
        if provider == "sendgrid":
            return await _send_sendgrid(sender, to, subject, body, html)
        logger.warning("email_unknown_provider", provider=provider)
        return False
    except Exception as exc:  # noqa: BLE001 — email is non-critical
        logger.warning("email_send_failed", provider=provider, to=to, error=str(exc))
        return False


async def _send_resend(sender: str, to: str, subject: str, body: str, html: str | None = None) -> bool:
    payload = {"from": sender, "to": [to], "subject": subject, "text": body}
    if html:
        payload["html"] = html
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"},
            json=payload,
        )
    ok = r.status_code in (200, 201)
    if not ok:
        logger.warning("email_resend_error", status=r.status_code, body=r.text[:300])
    return ok


async def _send_sendgrid(sender: str, to: str, subject: str, body: str, html: str | None = None) -> bool:
    content = [{"type": "text/plain", "value": body}]
    if html:
        content.append({"type": "text/html", "value": html})
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            "https://api.sendgrid.com/v3/mail/send",
            headers={"Authorization": f"Bearer {settings.SENDGRID_API_KEY}"},
            json={
                "personalizations": [{"to": [{"email": to}]}],
                "from": {"email": sender},
                "subject": subject,
                "content": content,
            },
        )
    ok = r.status_code in (200, 202)
    if not ok:
        logger.warning("email_sendgrid_error", status=r.status_code, body=r.text[:300])
    return ok
