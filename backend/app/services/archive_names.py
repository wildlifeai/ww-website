# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Names for archived originals: the dedup hash and the archive filename.

The S3 archive (``services/object_store.py``), the CamtrapDP import and the copy of Drive
originals to S3 (``domain/drive_archive.py``) use them. ``compute_file_hash`` is
``media.file_hash``, the dedup key, and the last part of an original's S3 key.
"""

import hashlib
from typing import Optional


def compute_file_hash(file_bytes: bytes, deployment_id: str) -> str:
    """SHA-256 hash of file content + deployment ID for dedup."""
    h = hashlib.sha256()
    h.update(file_bytes)
    h.update(deployment_id.encode("utf-8"))
    return h.hexdigest()


def sanitize_filename(timestamp: Optional[str], original_name: str) -> str:
    """An archived photo's filename: ``{timestamp}_{original_name}``.

    If no timestamp is available, uses the original name only.
    Replaces colons (invalid in some FS) with hyphens.
    """
    if timestamp:
        safe_ts = timestamp.replace(":", "-").replace(" ", "T")
        return f"{safe_ts}_{original_name}"
    return original_name
