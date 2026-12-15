# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The false-negative dataset (#167): every photo a presence stage called blank and a person
called an animal, as the rows of ``index.csv`` (architecture report, section 15).

A miss is worked out from what the database already holds, not recorded when the label
changes: a person's label is written by the frontend for the viewer and the grid
(``lib/humanVerdict.ts``) and by ``human_verdicts`` for the Wildlife Brain routes, so a hook in
one path would miss the other. A photo is a miss when its human verdict (``photo_verdict``) is
an animal and at least one stage said blank:

- ``speciesnet``, ``gemini``, ``edge``: their ``*_presence`` signal in ``media_evidence`` is 0.
  A photo analysed before the table existed has no signal, and then a SpeciesNet ``blank``
  row counts for SpeciesNet.
- ``motion``: ``motion_frac`` below the motion ROI's floor (nothing moved), or above the camera
  shift cut (the whole frame changed, so the fusion reads no motion).
- ``consensus``: the evidence fusion's row is ``blank``.

``recovered_by`` is the stages that said animal (motion at full strength), or ``human`` when
none did. ``taxonomy`` and ``notes`` are a person's columns: written blank, and kept as edited,
since the index only ever gains rows (``merge``).
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from app.domain.burst_evidence import MOTION_CAMERA_SHIFT_FRAC, MOTION_FULL_FRAC
from app.domain.public_api import HUMAN_REVIEWED_STATES, is_human_reviewed, is_inaturalist_row, photo_verdict
from app.services.db_utils import read_all, rows_of

# The stages a miss can name, in the order ``missed_by`` lists them.
STAGES = ("speciesnet", "gemini", "edge", "motion", "consensus")
# A person's reasons for a miss (section 15). The export checks an edited index against them.
TAXONOMY = (
    "ir_low_contrast",
    "camouflage",
    "partial_body",
    "small_subject",
    "motion_blur",
    "rain",
    "vegetation",
    "border",
    "other",
)
COLUMNS: tuple[str, ...] = (
    "media_id",
    "deployment_id",
    "burst_id",
    "missed_by",
    "recovered_by",
    "taxonomy",
    "strata",
    "human_label",
    "labelled_by",
    "labelled_at",
    "notes",
    "file_path",
    "preview_url",
    "animal_crop_url",
)
# Below this fraction of changed pixels nothing moved: the motion ROI's own floor.
MOTION_FLOOR_FRAC = 0.001

_PRESENCE = {"speciesnet_presence": "speciesnet", "gemini_presence": "gemini", "edge_presence": "edge"}
_SIGNALS = tuple(_PRESENCE) + ("motion_frac", "burst_id", "burst_len", "gemini_size")
_OBSERVATION_COLUMNS = (
    "id, media_id, deployment_id, observation_type, scientific_name, vernacular_name, source_type, review_status, "
    "classification_method, classified_by, classification_timestamp, source_model_version, created_at"
)
CHUNK = 50


@dataclass(frozen=True)
class Signal:
    value: Optional[float]
    value_text: Optional[str]


def latest_signals(evidence: Iterable[dict]) -> dict[str, dict[str, Signal]]:
    """``{media_id: {signal: Signal}}``, the newest row of each signal (a new Gemini prompt adds rows)."""
    newest: dict[tuple[str, str], dict] = {}
    for row in evidence:
        key = (row["media_id"], row["signal"])
        if key not in newest or str(row.get("computed_at") or "") >= str(newest[key].get("computed_at") or ""):
            newest[key] = row
    out: dict[str, dict[str, Signal]] = {}
    for (media_id, signal), row in newest.items():
        value = row.get("value")
        out.setdefault(media_id, {})[signal] = Signal(None if value is None else float(value), row.get("value_text"))
    return out


def stage_verdicts(rows: list[dict], signals: dict[str, Signal]) -> dict[str, bool]:
    """``{stage: said animal}`` for the stages that gave a verdict on the photo."""
    out: dict[str, bool] = {}
    for name, stage in _PRESENCE.items():
        s = signals.get(name)
        if s is not None and s.value is not None:
            out[stage] = s.value >= 0.5
    if "speciesnet" not in out:
        speciesnet = [r for r in rows if r.get("source_type") == "ai" and str(r.get("source_model_version") or "").startswith("speciesnet")]
        if speciesnet:
            out["speciesnet"] = any(r.get("observation_type") != "blank" for r in speciesnet)
    motion = signals.get("motion_frac")
    if motion is not None and motion.value is not None:
        if motion.value < MOTION_FLOOR_FRAC or motion.value > MOTION_CAMERA_SHIFT_FRAC:
            out["motion"] = False
        elif motion.value >= MOTION_FULL_FRAC:
            out["motion"] = True
    consensus = next((r for r in rows if r.get("source_type") == "consensus"), None)
    if consensus is not None:
        out["consensus"] = consensus.get("observation_type") != "blank"
    return out


def burst_len_bucket(n: Optional[float]) -> Optional[str]:
    if n is None:
        return None
    return "1" if n <= 1 else ("2" if n <= 2 else "3+")


def strata_of(signals: dict[str, Signal]) -> str:
    """The section 10 strata the database gives without the image: burst length and Gemini's size."""
    parts = []
    burst_len = burst_len_bucket((signals.get("burst_len") or Signal(None, None)).value)
    if burst_len:
        parts.append(f"burst_len={burst_len}")
    size = (signals.get("gemini_size") or Signal(None, None)).value_text
    if size and size != "none":
        parts.append(f"size={size}")
    return ";".join(parts)


def miss_row(
    rows: list[dict],
    signals: dict[str, Signal],
    media: Optional[dict] = None,
    assets: Optional[dict] = None,
) -> Optional[dict[str, str]]:
    """The photo's ``index.csv`` row, or None when it is not a miss.

    ``rows`` are the photo's live observations in the order they were written.
    """
    label, _ = photo_verdict(rows)
    if label is None or not is_human_reviewed(label) or label.get("observation_type") != "animal":
        return None
    verdicts = stage_verdicts([r for r in rows if not is_inaturalist_row(r)], signals)
    missed = [s for s in STAGES if verdicts.get(s) is False]
    if not missed:
        return None
    recovered = [s for s in STAGES if verdicts.get(s) is True]
    media = media or {}
    assets = assets or {}
    return {
        "media_id": str(label.get("media_id") or media.get("id") or ""),
        "deployment_id": str(label.get("deployment_id") or media.get("deployment_id") or ""),
        "burst_id": (signals.get("burst_id") or Signal(None, None)).value_text or "",
        "missed_by": ";".join(missed),
        "recovered_by": ";".join(recovered) or "human",
        "taxonomy": "",
        "strata": strata_of(signals),
        "human_label": label.get("scientific_name") or label.get("vernacular_name") or "animal",
        "labelled_by": label.get("classified_by") or "",
        "labelled_at": label.get("classification_timestamp") or "",
        "notes": "",
        "file_path": media.get("file_path") or "",
        "preview_url": assets.get("preview_url") or "",
        "animal_crop_url": assets.get("animal_crop_url") or "",
    }


def merge(existing: list[dict[str, str]], found: list[dict[str, str]]) -> tuple[list[dict[str, str]], int]:
    """The index with ``found``'s new photos appended, and how many were new.

    A photo already in the index keeps its row as it is, a person's ``taxonomy`` and ``notes``
    included: the index only gains rows, so a benchmark that cites it can be repeated.
    """
    seen = {r.get("media_id") for r in existing}
    added = [r for r in found if r["media_id"] not in seen]
    return list(existing) + added, len(added)


def bad_taxonomy(rows: list[dict[str, str]]) -> list[tuple[str, str]]:
    """``(media_id, value)`` for each edited ``taxonomy`` value not in ``TAXONOMY``.

    A row may name several reasons, separated by semicolons.
    """
    out = []
    for r in rows:
        for value in filter(None, (v.strip() for v in (r.get("taxonomy") or "").split(";"))):
            if value not in TAXONOMY:
                out.append((r.get("media_id") or "", value))
    return out


def read_index(text: str) -> list[dict[str, str]]:
    """The rows of an ``index.csv``, every column as text (a missing column reads blank)."""
    return [{c: (row.get(c) or "") for c in COLUMNS} for row in csv.DictReader(io.StringIO(text))]


def write_index(rows: list[dict[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=COLUMNS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def _chunks(ids: list[str]) -> Iterable[list[str]]:
    for i in range(0, len(ids), CHUNK):
        yield ids[i : i + CHUNK]


def find_misses(svc: Any, deployment_ids: list[str]) -> list[dict[str, str]]:
    """The miss rows of the deployments' live photos, read with the service role, by photo id.

    Reads the photos a person called an animal first, then only those photos' observations,
    signals, file and renditions.
    """
    reviewed = ",".join(sorted(HUMAN_REVIEWED_STATES))
    candidates: set[str] = set()
    for part in _chunks(sorted(deployment_ids)):
        rows = read_all(
            lambda part=part: (
                svc.table("observations")
                .select("id, media_id")
                .in_("deployment_id", part)
                .eq("observation_type", "animal")
                .is_("deleted_at", "null")
                .or_(f"source_type.eq.human,classification_method.eq.human,review_status.in.({reviewed})")
                .order("id")
            )
        )
        candidates.update(r["media_id"] for r in rows if r.get("media_id"))
    found: list[dict[str, str]] = []
    for part in _chunks(sorted(candidates)):
        observations = read_all(
            lambda part=part: (
                svc.table("observations").select(_OBSERVATION_COLUMNS).in_("media_id", part).is_("deleted_at", "null").order("created_at").order("id")
            )
        )
        evidence = read_all(
            lambda part=part: (
                svc.table("media_evidence")
                .select("id, media_id, signal, value, value_text, computed_at")
                .in_("media_id", part)
                .in_("signal", list(_SIGNALS))
                .order("id")
            )
        )
        media = {
            m["id"]: m for m in rows_of(svc.table("media").select("id, deployment_id, file_path").in_("id", part).is_("deleted_at", "null").execute())
        }
        assets = {
            a["media_id"]: a
            for a in rows_of(svc.table("media_assets").select("media_id, preview_url, animal_crop_url").in_("media_id", part).execute())
        }
        signals = latest_signals(evidence)
        by_media: dict[str, list[dict]] = {}
        for o in observations:
            by_media.setdefault(o["media_id"], []).append(o)
        for media_id in part:
            if media_id not in media:
                continue
            row = miss_row(by_media.get(media_id, []), signals.get(media_id, {}), media[media_id], assets.get(media_id))
            if row is not None:
                found.append(row)
    return sorted(found, key=lambda r: (r["deployment_id"], r["media_id"]))
