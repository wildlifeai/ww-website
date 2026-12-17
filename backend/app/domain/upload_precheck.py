# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Which of the photos about to be uploaded are already uploaded (#749).

The Upload data screen asks before the upload starts, so a user who picked a card that is already
in its deployment learns it in seconds instead of after the whole upload. The browser sends each
photo's dedup hash, ``media.file_hash`` (``services/archive_names.compute_file_hash``: SHA-256 of
the photo's bytes then its deployment id), grouped by deployment.

The read is the upload job's own dedup lookup (``jobs/upload.existing_media_keys``), hashes only:
``deployment_id = d AND file_hash IN (...)``, 50 at a time, on ``idx_media_file_hash``. It never
reads a whole deployment. Soft-deleted rows count, as they do for the job. A chunk whose lookup
fails is left out, so the answer can only undercount: the job's dedup still runs on upload.

No FastAPI imports.
"""

from __future__ import annotations

import re

import structlog

logger = structlog.get_logger()

# Hashes per `.in_()` lookup: the upload job's chunk (jobs/upload._DEDUP_CHUNK), so the URL stays
# near 3.5 KB.
CHUNK = 50
# The most hashes one request may ask about. The page sends a large card in several requests.
MAX_HASHES = 5000

_HASH = re.compile(r"^[0-9a-f]{64}$")


def clean_hashes(hashes: list[str]) -> list[str]:
    """The well-formed SHA-256 hex digests among ``hashes``, lowercased, once each, in order."""
    seen: set[str] = set()
    out: list[str] = []
    for h in hashes:
        h = h.strip().lower()
        if _HASH.match(h) and h not in seen:
            seen.add(h)
            out.append(h)
    return out


def already_uploaded(svc, by_deployment: dict[str, list[str]]) -> set[str]:
    """The hashes in ``by_deployment`` that already have a media row in that deployment."""
    found: set[str] = set()
    for dep in sorted(by_deployment):
        hashes = clean_hashes(by_deployment[dep])
        for i in range(0, len(hashes), CHUNK):
            chunk = hashes[i : i + CHUNK]
            try:
                rows = svc.table("media").select("file_hash").eq("deployment_id", dep).in_("file_hash", chunk).execute().data or []
            except Exception as exc:  # noqa: BLE001 - an undercount, never a failed upload page
                logger.warning("upload_precheck_lookup_failed", deployment_id=dep, error=str(exc))
                continue
            found.update(r["file_hash"] for r in rows if r.get("file_hash"))
    return found
