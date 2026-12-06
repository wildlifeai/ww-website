# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The camera alert emails (#488): which rows go, how a digest groups them, and that only a send
the provider accepted marks a row emailed."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config import settings
from app.domain import camera_alert_emails as cae
from app.services import email_channel
from app.services.locks import LockBusy

NOW = datetime(2026, 12, 6, 21, 0, tzinfo=timezone.utc)  # two hours after the digest cutoff
SITE = "https://wildlifewatcher.ai"


def _row(row_id, *, user="u1", project="p1", kind="camera_silent", age=timedelta(minutes=5), now=NOW, **data):
    return {
        "id": row_id,
        "user_id": user,
        "project_id": project,
        "deployment_id": "d1",
        "type": kind,
        "title": f"Camera silent: Kaka {row_id}" if kind == "camera_silent" else f"Camera fault: Kaka {row_id}",
        "body": "Nothing received for 3 hours; it pings every 60 minutes.",
        "data": {"link": "/field", **data},
        "created_at": (now - age).isoformat(),
    }


def _rule(user="u1", project="p1", kind="camera_silent", channels=("web", "email"), digest="immediate"):
    return {
        (user, project, kind): {
            "user_id": user,
            "project_id": project,
            "event_type": kind,
            "channels": list(channels),
            "digest": digest,
            "is_active": True,
        }
    }


ADDRESSES = {"u1": "kaka@example.org", "u2": "tui@example.org"}


# ── when the digest goes ─────────────────────────────────────────────


def test_the_digest_cutoff_is_the_latest_19_utc():
    assert cae.digest_cutoff(NOW) == datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc)
    assert cae.digest_cutoff(datetime(2026, 12, 6, 18, 59, tzinfo=timezone.utc)) == datetime(2026, 12, 5, 19, 0, tzinfo=timezone.utc)
    assert cae.digest_cutoff(datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc)) == datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc)
    assert cae.oldest_wanted(NOW) == datetime(2026, 12, 5, 19, 0, tzinfo=timezone.utc)


# ── which rows go ────────────────────────────────────────────────────


def test_an_immediate_rule_gets_one_email_per_alert_with_the_link_and_last_heard():
    row = _row("n1", last_heard_at="2026-12-06T17:40:00+00:00", ping_minutes=60)
    (email,) = cae.plan_emails([row], _rule(), ADDRESSES, NOW, SITE)
    assert email.to == "kaka@example.org" and email.row_ids == ("n1",)
    assert email.subject == "Camera silent: Kaka n1"
    assert "Nothing received for 3 hours" in email.text
    assert "Last heard: 2026-12-06 17:40 UTC" in email.text
    assert "Realtime: https://wildlifewatcher.ai/field" in email.text
    assert f"{SITE}/settings" in email.text
    assert '<a href="https://wildlifewatcher.ai/field">' in email.html


def test_a_fault_has_no_last_heard_line_and_html_is_escaped():
    row = _row("n2", kind="camera_fault")
    row["body"] = "Battery <low> & SD card full"
    (email,) = cae.plan_emails([row], _rule(kind="camera_fault"), ADDRESSES, NOW, SITE)
    assert email.subject == "Camera fault: Kaka n2" and "Last heard" not in email.text
    assert "Battery &lt;low&gt; &amp; SD card full" in email.html and "<low>" not in email.html


@pytest.mark.parametrize(
    "rules, addresses",
    [
        ({}, ADDRESSES),  # the rule is gone
        (_rule(channels=("web",)), ADDRESSES),  # it no longer asks for email
        (_rule(), {}),  # the person has no address
    ],
)
def test_a_row_without_an_email_rule_or_an_address_is_skipped(rules, addresses):
    assert cae.plan_emails([_row("n1")], rules, addresses, NOW, SITE) == []


def test_an_immediate_alert_a_day_old_is_never_sent():
    old = _row("n1", age=timedelta(hours=24, minutes=1))
    fresh = _row("n2", age=timedelta(hours=23))
    assert [e.row_ids for e in cae.plan_emails([old, fresh], _rule(), ADDRESSES, NOW, SITE)] == [("n2",)]


def test_a_daily_rule_gets_one_digest_of_the_day_before_the_cutoff():
    rows = [
        _row("n1", age=timedelta(hours=25)),  # 20:00 the day before: in the day before the cutoff
        _row("n2", kind="camera_fault", age=timedelta(hours=3)),  # 18:00 today: in it
        _row("n3", age=timedelta(minutes=30)),  # 20:30 today: after the cutoff, tomorrow's digest
        _row("n4", age=timedelta(hours=26, minutes=1)),  # before the day: never sent
    ]
    rules = {**_rule(digest="daily"), **_rule(kind="camera_fault", digest="daily")}
    (digest,) = cae.plan_emails(rows, rules, ADDRESSES, NOW, SITE)
    assert digest.row_ids == ("n1", "n2")
    assert digest.subject == "Wildlife Watcher: 2 camera alerts in the last day"
    assert "Camera silent: Kaka n1" in digest.text and "Camera fault: Kaka n2" in digest.text
    assert digest.text.count(f"{SITE}/settings") == 1


def test_immediate_emails_come_before_one_digest_per_person():
    rows = [_row("n1", user="u2"), _row("n2", age=timedelta(hours=3)), _row("n3", age=timedelta(hours=4))]
    rules = {**_rule(user="u2"), **_rule(digest="daily")}
    emails = cae.plan_emails(rows, rules, ADDRESSES, NOW, SITE)
    assert [(e.to, e.row_ids) for e in emails] == [("tui@example.org", ("n1",)), ("kaka@example.org", ("n2", "n3"))]
    assert emails[1].subject == "Wildlife Watcher: 2 camera alerts in the last day"


def test_the_links_take_the_first_allowed_origin(monkeypatch):
    monkeypatch.setattr(settings, "ALLOWED_ORIGINS", "https://dev.ww-website.pages.dev/, http://localhost:5173")
    assert cae.site_url() == "https://dev.ww-website.pages.dev"


# ── the read ─────────────────────────────────────────────────────────


def test_the_read_asks_for_email_rows_not_yet_emailed_since_the_digest_day(monkeypatch):
    calls: dict[str, MagicMock] = {}

    def table(name):
        t = MagicMock()
        for m in ("select", "contains", "is_", "in_", "eq", "gte", "order", "limit"):
            getattr(t, m).return_value = t
        data = {
            "notifications": [_row("n1")],
            "notification_rules": [_rule()[("u1", "p1", "camera_silent")]],
            "users": [{"id": "u1", "email": "kaka@example.org"}],
        }[name]
        t.execute.return_value = MagicMock(data=data)
        calls[name] = t
        return t

    svc = MagicMock()
    svc.table.side_effect = table
    monkeypatch.setattr("app.services.supabase_client.create_service_client", lambda: svc)
    rows, rules, addresses = cae._read(NOW)
    n = calls["notifications"]
    n.contains.assert_called_once_with("channels", ["email"])
    n.is_.assert_called_once_with("emailed_at", "null")
    n.in_.assert_called_once_with("type", ["camera_silent", "camera_fault"])
    n.gte.assert_called_once_with("created_at", "2026-12-05T19:00:00+00:00")
    calls["notification_rules"].eq.assert_called_once_with("is_active", True)
    assert [r["id"] for r in rows] == ["n1"] and ("u1", "p1", "camera_silent") in rules
    assert addresses == {"u1": "kaka@example.org"}


# ── the run ──────────────────────────────────────────────────────────


@asynccontextmanager
async def _free(*_a, **_k):
    yield


def _configure(monkeypatch, provider="resend", sender="Wildlife Watcher <alerts@example.org>", key="re_test"):
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", provider)
    monkeypatch.setattr(settings, "EMAIL_FROM", sender)
    monkeypatch.setattr(settings, "RESEND_API_KEY", key)
    monkeypatch.setattr(settings, "ALLOWED_ORIGINS", SITE)


async def test_a_failed_send_leaves_its_rows_for_the_next_tick(monkeypatch):
    _configure(monkeypatch)
    rows = [_row("n1"), _row("n2", user="u2")]
    rules = {**_rule(), **_rule(user="u2")}
    monkeypatch.setattr(cae, "_read", lambda now: (rows, rules, ADDRESSES))
    monkeypatch.setattr("app.services.locks.exclusive", _free)
    send = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(email_channel, "send_email", send)
    marked: list = []
    monkeypatch.setattr(cae, "_mark_emailed", lambda ids, at: marked.append(ids))
    result = await cae.send_due(NOW)
    assert result == {"rows": 2, "emails": 2, "sent": 1, "failed": 1, "left": 0}
    assert marked == [("n2",)]
    assert send.await_args_list[0].args[0] == "kaka@example.org"
    assert send.await_args_list[0].kwargs["html"].startswith("<p><strong>Camera silent")


async def test_a_row_whose_mark_fails_is_counted_sent_and_the_run_goes_on(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(cae, "_read", lambda now: ([_row("n1"), _row("n2", user="u2")], {**_rule(), **_rule(user="u2")}, ADDRESSES))
    monkeypatch.setattr("app.services.locks.exclusive", _free)
    monkeypatch.setattr(email_channel, "send_email", AsyncMock(return_value=True))

    def mark(ids, at):
        if ids == ("n1",):
            raise RuntimeError("timeout")

    monkeypatch.setattr(cae, "_mark_emailed", mark)
    assert (await cae.send_due(NOW))["sent"] == 2


async def test_no_send_starts_once_the_budget_is_spent(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(cae, "_read", lambda now: ([_row("n1"), _row("n2", user="u2")], {**_rule(), **_rule(user="u2")}, ADDRESSES))
    monkeypatch.setattr("app.services.locks.exclusive", _free)
    clock = iter([0.0, 0.0, cae.SEND_BUDGET_SECONDS + 1])
    monkeypatch.setattr(cae, "_clock", lambda: next(clock))
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(email_channel, "send_email", send)
    monkeypatch.setattr(cae, "_mark_emailed", lambda ids, at: None)
    assert (await cae.send_due(NOW))["left"] == 1 and send.await_count == 1


@pytest.mark.parametrize(
    "provider, sender, key",
    [("none", "a@example.org", "re_test"), ("resend", "", "re_test"), ("resend", "a@example.org", "")],
)
async def test_nothing_is_read_or_sent_until_a_provider_is_configured(monkeypatch, provider, sender, key):
    _configure(monkeypatch, provider, sender, key)
    read = MagicMock()
    monkeypatch.setattr(cae, "_read", read)
    assert await cae.send_due(NOW) is None
    read.assert_not_called()


async def test_a_busy_lock_skips_the_tick(monkeypatch):
    _configure(monkeypatch)

    @asynccontextmanager
    async def busy(name, **_k):
        raise LockBusy(name)
        yield

    monkeypatch.setattr("app.services.locks.exclusive", busy)
    read = MagicMock()
    monkeypatch.setattr(cae, "_read", read)
    assert await cae.send_due(NOW) is None
    read.assert_not_called()


async def test_a_failed_read_never_raises_into_the_tick(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr("app.services.locks.exclusive", _free)

    def read(now):
        raise RuntimeError("57014")

    monkeypatch.setattr(cae, "_read", read)
    assert await cae.send_due(NOW) is None


# ── the provider ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "provider, sender, resend_key, sendgrid_key, configured",
    [
        ("none", "a@example.org", "re", "sg", False),
        ("resend", "a@example.org", "re", "", True),
        ("Resend", "a@example.org", "", "sg", False),
        ("resend", "", "re", "", False),
        ("sendgrid", "a@example.org", "", "sg", True),
        ("mailgun", "a@example.org", "re", "sg", False),
    ],
)
def test_delivery_is_configured_only_with_a_real_provider_its_sender_and_key(monkeypatch, provider, sender, resend_key, sendgrid_key, configured):
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", provider)
    monkeypatch.setattr(settings, "EMAIL_FROM", sender)
    monkeypatch.setattr(settings, "RESEND_API_KEY", resend_key)
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", sendgrid_key)
    assert email_channel.delivery_configured() is configured


def _capture(monkeypatch, status=200):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json={"id": "email-1"})

    real = httpx.AsyncClient
    monkeypatch.setattr(email_channel.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return requests


async def test_resend_gets_one_post_with_the_text_and_the_html(monkeypatch):
    _configure(monkeypatch)
    requests = _capture(monkeypatch)
    assert await email_channel.send_email("kaka@example.org", "Camera silent: Kaka", "plain", html="<p>rich</p>")
    (request,) = requests
    assert str(request.url) == "https://api.resend.com/emails"
    assert request.headers["Authorization"] == "Bearer re_test"
    assert httpx.Response(200, content=request.content).json() == {
        "from": "Wildlife Watcher <alerts@example.org>",
        "to": ["kaka@example.org"],
        "subject": "Camera silent: Kaka",
        "text": "plain",
        "html": "<p>rich</p>",
    }


async def test_resend_without_html_sends_text_only_and_a_refusal_is_false(monkeypatch):
    _configure(monkeypatch)
    requests = _capture(monkeypatch, status=429)
    assert await email_channel.send_email("kaka@example.org", "s", "plain") is False
    assert "html" not in httpx.Response(200, content=requests[0].content).json()
