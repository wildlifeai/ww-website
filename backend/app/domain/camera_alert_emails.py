# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Email the camera alerts (#488).

The database writes ``camera_silent`` and ``camera_fault`` rows into ``notifications`` with the
channels of each recipient's rule (ww-backend#433): a row with ``email`` among its ``channels``
waits here, ``emailed_at`` NULL, for the website to email it. The Lambda tick (every 5 minutes in
production, 15 on dev) and the local reaper loop call ``send_due``, which reads the rows waiting
from the last day and sends them by the recipient's rule for the row's project and type
(``notification_rules.digest``):

- ``immediate``: one email per row, at the first tick after the row is written;
- ``daily``: one digest per recipient of the rows written in the day before the latest cutoff,
  ``DIGEST_HOUR_UTC`` (8 am New Zealand daylight time, 7 am standard time), at the first tick
  after it.

A row gets ``emailed_at`` once the provider accepts its email. A failed send leaves it for the
next tick, until it is a day old (immediate) or its digest's day has passed (daily), so switching
email on, or a long outage, never sends a backlog. A row whose recipient's rule no longer asks for
email, or who has no address, is skipped the same way.

One sender at a time: the run holds the ``camera-alert-emails`` lock and a busy lock skips the
tick. A crash between a send and its ``emailed_at`` update sends that email again at the next
tick, so delivery is at least once.

Off until a provider is configured (``email_channel.delivery_configured``). Never raises into
the tick that calls it.
"""

from __future__ import annotations

import asyncio
import html
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import structlog

from app.config import settings
from app.services import email_channel
from app.services.db_utils import rows_of

logger = structlog.get_logger()

ALERT_TYPES = ("camera_silent", "camera_fault")
# How long a row waits for its email: an immediate row this long after it was written, a daily
# row the day before its digest's cutoff.
MAX_AGE = timedelta(hours=24)
# 8 am New Zealand daylight time (7 am standard time), as the nightly jobs keep to UTC hours.
DIGEST_HOUR_UTC = 19
# Rows read per run, oldest first; the rest wait for the next tick.
READ_LIMIT = 500
# No send starts once a run has taken this long, so the tick stays short whatever the provider does.
SEND_BUDGET_SECONDS = 60
LOCK_NAME = "camera-alert-emails"
# The run's clock, apart so a test can move it without moving the event loop's.
_clock = time.monotonic

_ROW_COLUMNS = "id, user_id, project_id, deployment_id, type, title, body, data, created_at"
_warned_unconfigured = False


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    text: str
    html: str
    row_ids: tuple[str, ...]


def digest_cutoff(now: datetime) -> datetime:
    """The latest digest cutoff at or before ``now``: today's ``DIGEST_HOUR_UTC``, or yesterday's."""
    cutoff = now.replace(hour=DIGEST_HOUR_UTC, minute=0, second=0, microsecond=0)
    return cutoff if cutoff <= now else cutoff - timedelta(days=1)


def oldest_wanted(now: datetime) -> datetime:
    """The oldest ``created_at`` any email of this run can include: the latest digest's day."""
    return digest_cutoff(now) - MAX_AGE


def site_url() -> str:
    """The site the links point to: the first of ``ALLOWED_ORIGINS``, the site's own origin in
    ``/ww/dev/`` and ``/ww/prod/``."""
    origins = settings.cors_origins
    return origins[0].rstrip("/") if origins else ""


def _created(row: dict) -> Optional[datetime]:
    try:
        created = datetime.fromisoformat(str(row["created_at"]))
    except (KeyError, ValueError):
        return None
    return created if created.tzinfo else created.replace(tzinfo=timezone.utc)


def _link(row: dict, site: str) -> str:
    path = (row.get("data") or {}).get("link")
    path = path if isinstance(path, str) and path.startswith("/") else "/field"
    return f"{site}{path}"


def _last_heard(row: dict) -> Optional[str]:
    """``camera_silent``'s ``data.last_heard_at`` as ``2026-12-06 01:40 UTC``."""
    value = (row.get("data") or {}).get("last_heard_at")
    if row.get("type") != "camera_silent" or not value:
        return None
    try:
        heard = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    heard = heard if heard.tzinfo else heard.replace(tzinfo=timezone.utc)
    return heard.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _alert_lines(row: dict, site: str) -> list[str]:
    lines = [str(row.get("title") or "Camera alert")]
    if row.get("body"):
        lines.append(str(row["body"]))
    heard = _last_heard(row)
    if heard:
        lines.append(f"Last heard: {heard}")
    lines.append(f"Realtime: {_link(row, site)}")
    return lines


def _footer(site: str) -> str:
    return f"You get this email because your notification settings for this project ask for email. Change them in Settings: {site}/settings"


def _alert_html(row: dict, site: str) -> str:
    title, *rest = _alert_lines(row, site)
    link = _link(row, site)
    parts = [f"<p><strong>{html.escape(title)}</strong></p>"]
    parts += [f"<p>{html.escape(line)}</p>" for line in rest[:-1]]
    parts.append(f'<p><a href="{html.escape(link, quote=True)}">Open Realtime</a></p>')
    return "".join(parts)


def render_immediate(row: dict, to: str, site: str) -> Email:
    text = "\n".join(_alert_lines(row, site)) + "\n\n" + _footer(site)
    body = _alert_html(row, site) + f"<p><small>{html.escape(_footer(site))}</small></p>"
    return Email(to=to, subject=str(row.get("title") or "Camera alert"), text=text, html=body, row_ids=(str(row["id"]),))


def render_digest(rows: list[dict], to: str, site: str) -> Email:
    count = len(rows)
    subject = f"Wildlife Watcher: {count} camera alert{'s' if count != 1 else ''} in the last day"
    text = "\n\n".join("\n".join(_alert_lines(r, site)) for r in rows) + "\n\n" + _footer(site)
    body = "<hr>".join(_alert_html(r, site) for r in rows) + f"<p><small>{html.escape(_footer(site))}</small></p>"
    return Email(to=to, subject=subject, text=text, html=body, row_ids=tuple(str(r["id"]) for r in rows))


def plan_emails(rows: list[dict], rules: dict[tuple[str, str, str], dict], emails: dict[str, str], now: datetime, site: str) -> list[Email]:
    """The emails due now for ``rows`` (oldest first), by each recipient's rule.

    ``rules`` maps (user, project, event type) to the active rule; ``emails`` maps a user to their
    address. Immediate emails come first, then one digest per recipient.
    """
    cutoff = digest_cutoff(now)
    immediate: list[Email] = []
    daily: dict[str, list[dict]] = {}
    for row in rows:
        rule = rules.get((str(row.get("user_id")), str(row.get("project_id")), str(row.get("type"))))
        to = emails.get(str(row.get("user_id")))
        created = _created(row)
        if not rule or not rule.get("is_active", True) or "email" not in (rule.get("channels") or []) or not to or created is None:
            continue
        if rule.get("digest") == "daily":
            if cutoff - MAX_AGE <= created < cutoff:
                daily.setdefault(to, []).append(row)
        elif created >= now - MAX_AGE:
            immediate.append(render_immediate(row, to, site))
    return immediate + [render_digest(group, to, site) for to, group in daily.items()]


def _read(now: datetime) -> tuple[list[dict], dict[tuple[str, str, str], dict], dict[str, str]]:
    """The rows waiting for email since ``oldest_wanted``, their recipients' rules and addresses."""
    from app.services.supabase_client import create_service_client

    svc = create_service_client()
    rows = rows_of(
        svc.table("notifications")
        .select(_ROW_COLUMNS)
        .contains("channels", ["email"])
        .is_("emailed_at", "null")
        .in_("type", list(ALERT_TYPES))
        .gte("created_at", oldest_wanted(now).isoformat())
        .order("created_at")
        .limit(READ_LIMIT)
        .execute()
    )
    users = sorted({str(r["user_id"]) for r in rows if r.get("user_id")})
    if not users:
        return [], {}, {}
    rule_rows = rows_of(
        svc.table("notification_rules")
        .select("user_id, project_id, event_type, channels, digest, is_active")
        .in_("user_id", users)
        .in_("event_type", list(ALERT_TYPES))
        .eq("is_active", True)
        .execute()
    )
    rules = {(str(r["user_id"]), str(r["project_id"]), str(r["event_type"])): r for r in rule_rows}
    addresses = rows_of(svc.table("users").select("id, email").in_("id", users).execute())
    return rows, rules, {str(u["id"]): u["email"] for u in addresses if u.get("email")}


def _mark_emailed(row_ids: tuple[str, ...], at: datetime) -> None:
    from app.services.supabase_client import create_service_client

    create_service_client().table("notifications").update({"emailed_at": at.isoformat()}).in_("id", list(row_ids)).execute()


async def _send(now: datetime) -> dict:
    rows, rules, emails = await asyncio.to_thread(_read, now)
    plan = plan_emails(rows, rules, emails, now, site_url())
    started = _clock()
    sent = failed = 0
    for email in plan:
        if _clock() - started > SEND_BUDGET_SECONDS:
            break
        if not await email_channel.send_email(email.to, email.subject, email.text, html=email.html):
            failed += 1
            continue
        sent += 1
        try:
            await asyncio.to_thread(_mark_emailed, email.row_ids, datetime.now(timezone.utc))
        except Exception as exc:
            # The email went: the row is sent again at the next tick (at least once).
            logger.warning("camera_alert_email_unmarked", rows=len(email.row_ids), error=str(exc))
    result = {"rows": len(rows), "emails": len(plan), "sent": sent, "failed": failed, "left": len(plan) - sent - failed}
    if plan:
        logger.info("camera_alert_emails", **result)
    return result


async def send_due(now: Optional[datetime] = None) -> Optional[dict]:
    """Send the camera alert emails due now; None when email is off or another run holds the lock."""
    global _warned_unconfigured
    if not email_channel.delivery_configured():
        if not _warned_unconfigured:
            _warned_unconfigured = True
            # EMAIL_PROVIDER none is email switched off on purpose; a named provider without its
            # sender or key is a setting missing.
            if (settings.EMAIL_PROVIDER or "none").lower() != "none":
                logger.warning("camera_alert_emails_unconfigured", provider=settings.EMAIL_PROVIDER)
            else:
                logger.debug("camera_alert_emails_off")
        return None
    try:
        from app.services.locks import LockBusy, exclusive

        try:
            async with exclusive(LOCK_NAME, wait=False, ttl_seconds=SEND_BUDGET_SECONDS * 5):
                return await _send(now or datetime.now(timezone.utc))
        except LockBusy:
            return None
    except Exception as exc:
        logger.warning("camera_alert_emails_failed", error=str(exc))
        return None
