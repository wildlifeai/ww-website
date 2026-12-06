# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""GPU time on ``annotation_runs``, the measure the GPU line of the hosting bill is split by (#585).

The cluster job (``jobs/batch_infer.py``) times each results part's model calls, model loading
left out, and sends the seconds in the part's header as ``gpu_seconds``. Ingest (``jobs/ingest.py``)
writes them to ``annotation_runs.gpu_seconds`` (ww-backend#417): an annotate part on the row
``run_pipeline`` records for each of its deployments, an embed job on one row per deployment when
it is finalised. A deployment's share is its photos' share of the part. ww-backend's
``project_usage`` and ``admin_user_usage`` sum the column by the run's creator and project.

A part from a GPU image that did not time its calls leaves the column NULL, as does every run
not done on the cluster. A database without the column (production until ww-backend's next
promotion) gets the pipeline's row without it, and no embed row. Each row's id is derived from the lease, job, part and
deployment, so a part ingested again (a stopped try and its retry) records its GPU time once.
"""

from __future__ import annotations

import uuid
from typing import Any, Mapping, Optional

# The namespace of the run ids ingest derives (``run_id``). Fixed: changing it would let a
# part ingested again after a deploy record its GPU time twice.
RUN_ID_NAMESPACE = uuid.UUID("6f1c2b0e-5a3d-4e8f-9b7a-2d4c6e8f0a1b")

# ``ai_models`` row of DINOv3 (ww-backend's ensure_cloud_models), cited by an embed job's rows:
# annotation_runs.chk_annotation_run_provenance requires a model on every ai_inference run.
DINOV3_MODEL_ID = "a0000000-0000-4000-8000-000000000003"

GPU_COLUMN = "gpu_seconds"


def gpu_seconds_of(header: Mapping[str, Any]) -> Optional[float]:
    """The part's measured GPU seconds, or None when its image did not measure them."""
    value = header.get(GPU_COLUMN)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value)


def split_by_photos(total: Optional[float], photos: Mapping[str, int]) -> dict[str, Optional[float]]:
    """``total`` shared out by each key's photos; every share None when nothing was measured."""
    count = sum(n for n in photos.values() if n > 0)
    if total is None or count == 0:
        return {key: None for key in photos}
    return {key: total * max(n, 0) / count for key, n in photos.items()}


def run_id(*parts: str) -> str:
    """The ``annotation_runs`` id of one deployment of one part (or embed job)."""
    return str(uuid.uuid5(RUN_ID_NAMESPACE, ":".join(parts)))


def _code(exc: BaseException) -> Optional[str]:
    return getattr(exc, "code", None)


def _says(exc: BaseException, text: str) -> bool:
    return text in f"{getattr(exc, 'message', '')} {exc}"


def insert_run(svc: Any, row: dict, without_gpu: bool = True) -> str:
    """Insert one ``annotation_runs`` row. Blocking.

    Returns ``inserted``, or ``exists`` when a row with its id is already there (the part was
    ingested before). Without the ``gpu_seconds`` column on this database (PostgREST's PGRST204,
    or Postgres's 42703) the row goes in without it, or, for a row that is only there for its
    GPU time (``without_gpu=False``), not at all: ``no_column``. Any other error is raised.
    """
    try:
        svc.table("annotation_runs").insert(row).execute()
    except Exception as exc:
        if _code(exc) == "23505":
            return "exists"
        if GPU_COLUMN in row and _code(exc) in ("PGRST204", "42703") and _says(exc, GPU_COLUMN):
            if not without_gpu:
                return "no_column"
            return insert_run(svc, {k: v for k, v in row.items() if k != GPU_COLUMN})
        raise
    return "inserted"
