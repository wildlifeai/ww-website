# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reading originals still in Google Drive, through the service account.

Since #564's C4 nothing writes to Drive: new originals go to S3 (``services/object_store.py``).
Rows whose ``media.file_path`` is ``gdrive://<file id>`` are read here, by the media resolver
(``domain/media_resolver.py``) and the copy to S3 (``domain/drive_archive.py``, #465), until #586
removes Drive. ``GOOGLE_SERVICE_ACCOUNT_JSON`` is the account.
"""

import json
from pathlib import Path
from typing import Any, Dict, Optional

from google.oauth2 import service_account
from googleapiclient.discovery import build

from app.config import settings

SCOPES = ["https://www.googleapis.com/auth/drive.file"]


class GoogleDriveService:
    """Stateless Google Drive API wrapper for reading files by ID."""

    def __init__(self):
        creds = self._load_credentials()
        self._credentials = creds
        self._service = build("drive", "v3", credentials=creds, cache_discovery=False)

    # ── Auth ─────────────────────────────────────────────────────

    @staticmethod
    def _load_credentials() -> service_account.Credentials:
        """Load service-account credentials from file path or inline JSON."""
        raw = (settings.GOOGLE_SERVICE_ACCOUNT_JSON or "").strip()
        if not raw:
            raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is not set — cannot authenticate with Google Drive")

        # Inline JSON (e.g. production secret) starts with '{'; anything else is a file path.
        # This avoids json.loads() choking on a misconfigured path and emitting a cryptic
        # "Expecting value: line 1 column 1 (char 0)" — surface an actionable message instead.
        if raw.startswith("{"):
            info = json.loads(raw)
        else:
            path = Path(raw)
            if not path.is_file():
                raise RuntimeError(
                    f"GOOGLE_SERVICE_ACCOUNT_JSON points to a file that does not exist in this "
                    f"environment: '{raw}'. In Docker, start the API with the dev compose so the "
                    "service account is mounted and the path is set to /app/service-account.json:\n"
                    "  docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d api\n"
                    "Or set GOOGLE_SERVICE_ACCOUNT_JSON to the inline service-account JSON."
                )
            info = json.loads(path.read_text(encoding="utf-8"))

        return service_account.Credentials.from_service_account_info(info, scopes=SCOPES)

    # ── Reading one file (the copy to S3, domain/drive_archive.py) ──

    def file_metadata(self, file_id: str) -> Optional[Dict[str, Any]]:
        """``size``, ``md5Checksum`` and ``mimeType`` of one file, or None when this account cannot find it (404)."""
        from googleapiclient.errors import HttpError

        try:
            return self._service.files().get(fileId=file_id, fields="id, size, md5Checksum, mimeType", supportsAllDrives=True).execute()
        except HttpError as exc:
            if exc.resp.status == 404:
                return None
            raise

    def download(self, file_id: str) -> bytes:
        """The whole file, read as the media resolver reads a full-size original."""
        import io

        from googleapiclient.http import MediaIoBaseDownload

        buffer = io.BytesIO()
        downloader = MediaIoBaseDownload(buffer, self._service.files().get_media(fileId=file_id, supportsAllDrives=True))
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buffer.getvalue()
