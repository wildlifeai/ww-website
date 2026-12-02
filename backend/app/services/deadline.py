# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""When the work in hand will be stopped: on Lambda, the invocation's deadline; elsewhere none.

``lambda_events`` sets it for each job event from the Lambda Web Adapter's
``x-amzn-lambda-context`` header, and a step that can end early reads it. The Gemini presence
step sends no new call within ``GEMINI_PRESENCE_RESERVE_SECONDS`` of it, so the steps after it
and the part's writes finish inside the invocation (#531). In this process on Azure, locally and
in tests there is no deadline unless a test sets one.
"""

from __future__ import annotations

import contextlib
import contextvars
import time
from typing import Iterator, Optional

_deadline: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar("ww_deadline", default=None)


def now() -> float:
    """Seconds since the epoch, the clock the deadline is read on (tests replace it)."""
    return time.time()


def at() -> Optional[float]:
    """The deadline in seconds since the epoch, or None when nothing stops this work."""
    return _deadline.get()


@contextlib.contextmanager
def use(deadline: Optional[float]) -> Iterator[None]:
    """Run the body under ``deadline`` (seconds since the epoch; None for none)."""
    token = _deadline.set(deadline)
    try:
        yield
    finally:
        _deadline.reset(token)
