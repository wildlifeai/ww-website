# Copyright (c) 2024
# SPDX-License-Identifier: GPL-3.0-or-later
"""Photo preprocessing: name uploaded photos by when they were taken.

Transforms raw SD card images into human-readable names before the upload job
archives them, for example ``20260113103000_01.jpg`` and ``20260113103000_02.jpg``
(a second capture in the same second). The name becomes ``media.file_name``;
the archive's S3 key is the photo's hash (``services/object_store.py``).

Filenames use **local time** derived from GPS coordinates via
``timezonefinder``.  Falls back to UTC when GPS is unavailable.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import structlog

logger = structlog.get_logger()

# Lazy-loaded singletons
_tf = None


def _get_timezone_finder():
    """Lazy-load TimezoneFinder (expensive first import ~50MB dataset)."""
    global _tf
    if _tf is None:
        from timezonefinder import TimezoneFinder

        _tf = TimezoneFinder()
    return _tf


# ── UTC → Local Time ────────────────────────────────────────────────


def resolve_timezone(lat: Optional[float], lon: Optional[float]) -> Optional[str]:
    """Resolve GPS coordinates to an IANA timezone name (e.g. ``Pacific/Auckland``).

    Used to populate ``deployments.timezone`` so the website can render each
    deployment's capture times in its local zone (DST handled by the IANA name).
    Returns ``None`` when coordinates are missing or the zone can't be determined,
    in which case callers fall back to UTC.
    """
    if lat is None or lon is None:
        return None
    try:
        tf = _get_timezone_finder()
        return tf.timezone_at(lat=lat, lng=lon)
    except Exception as exc:
        logger.warning("timezone_resolution_failed", lat=lat, lon=lon, error=str(exc))
        return None


def utc_to_local(utc_dt: datetime, lat: float, lon: float) -> datetime:
    """Convert a UTC datetime to local time using GPS coordinates.

    Uses ``timezonefinder`` to resolve lat/lon → IANA timezone, then
    applies the offset.  Returns the original datetime unchanged if
    the timezone cannot be determined.
    """
    try:
        from zoneinfo import ZoneInfo

        tz_name = resolve_timezone(lat, lon)
        if not tz_name:
            logger.debug("timezone_not_found", lat=lat, lon=lon)
            return utc_dt
        local_tz = ZoneInfo(tz_name)
        return utc_dt.astimezone(local_tz)
    except Exception as exc:
        logger.warning("timezone_conversion_failed", error=str(exc))
        return utc_dt


def parse_exif_timestamp(ts: str) -> Optional[datetime]:
    """Parse an EXIF-style timestamp into a UTC datetime.

    Handles formats:
    - ``YYYY:MM:DD HH:MM:SS`` (standard EXIF)
    - ``YYYY-MM-DD HH:MM:SS``
    - ``YYYY-MM-DDTHH:MM:SS``
    """
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(ts.strip()[:19], fmt)
            return dt.replace(tzinfo=timezone.utc)
        except (ValueError, AttributeError):
            continue
    return None


# ── Photo Filename ──────────────────────────────────────────────────


def build_photo_filename(
    utc_timestamp: str,
    lat: Optional[float],
    lon: Optional[float],
    sequence: int = 1,
) -> str:
    """Build a photo filename from a UTC timestamp and GPS coordinates.

    Format: ``YYYYMMDDHHMMSS_XX.jpg``

    The timestamp is converted to local time using GPS coordinates.
    Falls back to UTC when coordinates are unavailable.

    Parameters
    ----------
    utc_timestamp : str
        EXIF-style timestamp (e.g. ``2026:01:13 10:30:00``).
    lat, lon : float or None
        GPS coordinates for timezone resolution.
    sequence : int
        1-indexed sequence number for photos in the same second.

    Returns
    -------
    str
        Filename like ``20260113103000_01.jpg``.
    """
    utc_dt = parse_exif_timestamp(utc_timestamp)
    if not utc_dt:
        # Can't parse — return a safe fallback
        return f"unknown_{sequence:02d}.jpg"

    if lat is not None and lon is not None:
        local_dt = utc_to_local(utc_dt, lat, lon)
    else:
        local_dt = utc_dt

    return f"{local_dt.strftime('%Y%m%d%H%M%S')}_{sequence:02d}.jpg"


# ── Batch Preprocessing ────────────────────────────────────────────


def preprocess_file_batch(
    files: List[Dict[str, Any]],
    deployment: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Preprocess a batch of files for one deployment.

    1. Sorts files by timestamp for deterministic sequence numbering.
    2. Assigns sequence numbers for same-second captures.
    3. Builds a ``archive_filename`` for each file.

    Parameters
    ----------
    files : list of dicts
        Each dict must have ``filename``, ``timestamp``, and optionally
        ``latitude``/``longitude`` from EXIF.
    deployment : dict
        Optionally ``latitude`` and ``longitude``, for a photo without its own GPS.

    Returns
    -------
    files
        Modified in-place with ``archive_filename`` added.
    """
    dep_lat = deployment.get("latitude")
    dep_lon = deployment.get("longitude")

    # Sort by timestamp for predictable sequence assignment
    files.sort(key=lambda f: f.get("timestamp") or "")

    # Pass 1: count how many photos share each second
    second_cursors: Dict[str, int] = {}

    for f in files:
        ts = f.get("timestamp")
        if not ts:
            # No timestamp — keep original filename
            f["archive_filename"] = f.get("filename", "unknown.jpg")
            continue

        second_key = ts.strip()[:19]  # "YYYY:MM:DD HH:MM:SS"
        seq = second_cursors.get(second_key, 0) + 1
        second_cursors[second_key] = seq

        # Use per-image GPS if available, otherwise deployment GPS
        img_lat = f.get("latitude") or dep_lat
        img_lon = f.get("longitude") or dep_lon

        f["archive_filename"] = build_photo_filename(ts, img_lat, img_lon, seq)

    logger.info("photo_batch_preprocessed", file_count=len(files), deployment_id=deployment.get("id"))

    return files
