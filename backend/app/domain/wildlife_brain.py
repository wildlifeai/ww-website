# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Wildlife Brain — DINOv3 zero-shot clustering (pure domain logic).

Pipeline: animal crops → DINOv3 1280-d embeddings → UMAP (2D persisted, 50D for
clustering) → HDBSCAN clusters → purity scoring → vector upsert (pgvector) + Supabase write
(media_embeddings, cluster_assignments, embedding_runs).

Layering: orchestration here; DINOv3 / clustering libs live in services
and are imported lazily. The summary + purity helpers are pure (numpy only) and
unit-tested without torch/hdbscan/umap.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Sequence

import numpy as np
import structlog

from app.config import settings
from app.registries.embedding_registry import (
    DEFAULT_HDBSCAN_PRESET,
    HDBSCAN_PRESETS,
    UMAP_CLUSTER_PARAMS,
    UMAP_PERSIST_PARAMS,
    get_embedding_dim,
    get_vector_space,
    purity_bucket,
    review_depth_for_purity,
)
from app.services.db_utils import read_all

logger = structlog.get_logger()


class EmbeddingUnavailableError(RuntimeError):
    """This process can't embed: no ML stack, no token for the gated weights, or no GPU."""


def ensure_embedding_available(model_name: Optional[str] = None) -> None:
    """Raise :class:`EmbeddingUnavailableError` before a run writes or supersedes anything.

    While ingest runs on the REANNZ cluster's results the vectors are already computed, so
    this process needs no ML stack.
    """
    from app.services import inference_cache
    from app.services.dinov3 import unavailable_reason

    if inference_cache.active() is not None:
        return

    reason = unavailable_reason(model_name)
    if reason:
        raise EmbeddingUnavailableError(f"Wildlife Brain can't embed in this process: {reason}.")


async def _resolve_crops_concurrent(crops: list[dict], *, concurrency: int = 10) -> list[tuple[str, str, bytes]]:
    """Resolve crop URLs to bytes with bounded concurrency, preserving input order.

    Returns ``(media_id, deployment_id, image_bytes)`` per successfully-resolved
    crop. Replaces a sequential ``await resolve_media`` loop that was very slow for
    large deployments/projects (each resolve is network I/O to Drive / a public URL).
    """
    from app.domain.media_resolver import MediaRef, resolve_media

    sem = asyncio.Semaphore(concurrency)

    async def _one(c: dict):
        async with sem:
            try:
                resolved = await resolve_media(c["crop_url"], size="full", media=MediaRef.of(c))
            except Exception as exc:  # noqa: BLE001 — one bad crop must not sink the run
                logger.warning("crop_resolve_failed", media_id=c.get("id"), error=str(exc))
                return None
        return (c["id"], c["deployment_id"], resolved[0]) if resolved else None

    results = await asyncio.gather(*[_one(c) for c in crops])
    return [r for r in results if r is not None]


OUTLIER_LABEL = -1


# ── Pure helpers (numpy only — unit-testable) ────────────────────────


@dataclass(frozen=True)
class ClusterSummary:
    cluster_id: int
    image_count: int
    mean_confidence: float
    is_outlier: bool


def summarize_clusters(
    cluster_labels: list[int],
    confidences: Optional[list[float]] = None,
) -> list[ClusterSummary]:
    """Aggregate per-cluster counts and mean confidence (label -1 = outliers)."""
    confidences = confidences or [0.0] * len(cluster_labels)
    buckets: dict[int, list[float]] = {}
    for label, conf in zip(cluster_labels, confidences):
        buckets.setdefault(int(label), []).append(float(conf))
    summaries = [
        ClusterSummary(
            cluster_id=label,
            image_count=len(confs),
            mean_confidence=round(sum(confs) / len(confs), 4) if confs else 0.0,
            is_outlier=(label == OUTLIER_LABEL),
        )
        for label, confs in buckets.items()
    ]
    # Largest non-outlier clusters first; outliers last.
    return sorted(summaries, key=lambda s: (s.is_outlier, -s.image_count))


def _l2_normalize(mat: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return mat / norms


def compute_cluster_purities(embeddings: list[list[float]], cluster_labels: list[int]) -> dict[int, float]:
    """Purity per cluster = mean cosine similarity of members to their centroid.

    Tight clusters (members visually alike) → high purity (→ 'bulk' review);
    loose/mixed clusters → low purity (→ 'full' review). Outliers (-1) excluded.
    Returns ``{cluster_id: purity in [0, 1]}``.

    (Inter-cluster proximity penalty is a documented follow-up; intra-cluster
    cohesion is the primary, well-behaved signal.)
    """
    if not embeddings:
        return {}
    mat = _l2_normalize(np.asarray(embeddings, dtype=np.float32))
    labels = np.asarray(cluster_labels)
    purities: dict[int, float] = {}
    for label in sorted(set(int(x) for x in labels)):
        if label == OUTLIER_LABEL:
            continue
        members = mat[labels == label]
        if len(members) == 0:
            continue
        centroid = members.mean(axis=0)
        norm = np.linalg.norm(centroid)
        if norm == 0:
            purities[label] = 0.0
            continue
        centroid = centroid / norm
        intra = float(np.clip(np.mean(members @ centroid), 0.0, 1.0))
        purities[label] = round(intra, 4)
    return purities


def build_media_embedding_rows(
    media_ids: list[str],
    deployment_id: str,
    embedding_run_id: str,
    cluster_labels: list[int],
    cluster_probs: list[float],
    purities: dict[int, float],
    umap_xy: Sequence[Sequence[float]],
) -> list[dict]:
    """Build media_embeddings upsert rows (pure)."""
    rows: list[dict] = []
    for i, media_id in enumerate(media_ids):
        label = int(cluster_labels[i])
        purity = purities.get(label)
        rows.append(
            {
                "media_id": media_id,
                "deployment_id": deployment_id,
                "embedding_run_id": embedding_run_id,
                "cluster_id": label,
                "cluster_confidence": round(float(cluster_probs[i]), 4),
                "cluster_purity": purity_bucket(purity) if purity is not None else None,
                "is_outlier": label == OUTLIER_LABEL,
                "umap_x": float(umap_xy[i][0]),
                "umap_y": float(umap_xy[i][1]),
            }
        )
    return rows


def build_cluster_assignment_rows(
    deployment_id: str,
    embedding_run_id: str,
    summaries: list[ClusterSummary],
    purities: dict[int, float],
) -> list[dict]:
    """Build cluster_assignments rows (pure) — one per cluster, unconfirmed."""
    rows: list[dict] = []
    for s in summaries:
        purity = purities.get(s.cluster_id)
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "deployment_id": deployment_id,
                "embedding_run_id": embedding_run_id,
                "cluster_id": s.cluster_id,
                "is_outlier_cluster": s.is_outlier,
                "image_count": s.image_count,
                "mean_confidence": s.mean_confidence,
                "purity_score": purity,
                "review_depth": review_depth_for_purity(purity) if (purity is not None and not s.is_outlier) else None,
                "review_state": "open",
            }
        )
    return rows


# ── Lazy ML wrappers ─────────────────────────────────────────────────


# Below this many crops a UMAP projection is meaningless (it returns all-zero
# coordinates), so we cluster on the raw embeddings instead — see
# ``prepare_cluster_input``. Below ``MIN_CLUSTERABLE`` we don't cluster at all.
MIN_UMAP_POINTS = 10
MIN_CLUSTERABLE = 4


def prepare_cluster_input(embeddings: list[list[float]]) -> list[tuple[float, ...]]:
    """Build the feature matrix HDBSCAN clusters on.

    For enough points, reduce to 50-D with UMAP (denoises + speeds up HDBSCAN).
    For small sets UMAP can't project (it would emit all-zero coords and destroy
    the signal), so fall back to the L2-normalized raw embeddings — euclidean
    distance on those is equivalent to cosine, which is what we want.
    """
    n = len(embeddings)
    if n == 0:
        # _l2_normalize would index axis=1 of a 1-D empty array and raise.
        return []
    # Reduce to 50-D only with comfortably more points than target dims. UMAP's
    # spectral init computes ~n_components eigenvectors and raises "k >= N" once
    # n_components (50) + 1 >= n — so a small/medium set (e.g. a 10-crop CamtrapDP
    # import) must cluster on the raw (L2-normalized) embeddings instead.
    if n > 60:
        return reduce_umap(embeddings, 50, UMAP_CLUSTER_PARAMS)
    normalized = _l2_normalize(np.asarray(embeddings, dtype=np.float32))
    return [tuple(float(v) for v in row) for row in normalized]


def cluster_hdbscan(embeddings: Sequence[Sequence[float]], preset: str = DEFAULT_HDBSCAN_PRESET) -> tuple[list[int], list[float]]:
    """Cluster embeddings with HDBSCAN. Returns (labels, probabilities).

    The preset's ``min_cluster_size`` (15 for 'small') is tuned for full
    deployments. For smaller sets it is scaled down to ``n // 2`` so they still
    form real clusters instead of collapsing into a single fallback group —
    which is what made "Group by Cluster" look broken on small/test deployments.
    Below ``MIN_CLUSTERABLE`` points there is nothing meaningful to cluster, so
    everything lands in one group.
    """
    cfg = HDBSCAN_PRESETS.get(preset, HDBSCAN_PRESETS[DEFAULT_HDBSCAN_PRESET])
    n = len(embeddings)
    if n < MIN_CLUSTERABLE:
        return [0] * n, [1.0] * n

    # Scale the preset to the dataset so small sets still cluster.
    min_cluster_size = max(2, min(cfg.min_cluster_size, n // 2))
    min_samples = max(1, min(cfg.min_samples, min_cluster_size))

    import hdbscan  # lazy

    clusterer = hdbscan.HDBSCAN(min_cluster_size=min_cluster_size, min_samples=min_samples, metric="euclidean")
    labels = clusterer.fit_predict(np.asarray(embeddings, dtype=np.float32))
    probs = getattr(clusterer, "probabilities_", np.ones(n))
    return [int(x) for x in labels], [float(x) for x in probs]


def reduce_umap(embeddings: list[list[float]], n_components: int, params: dict) -> list[tuple[float, ...]]:
    """UMAP-reduce embeddings to ``n_components``. No-op-ish for tiny inputs."""
    n = len(embeddings)
    # UMAP's spectral init raises "k >= N" (scipy eigh) unless n comfortably exceeds both
    # n_components and n_neighbors. Floor accordingly (n_components + 2 guards the target
    # dim; MIN_UMAP_POINTS keeps tiny projections meaningless-but-safe).
    if n < max(MIN_UMAP_POINTS, n_components + 2, params.get("n_neighbors", 15) // 3):
        # Too few points for a meaningful projection.
        return [tuple([0.0] * n_components) for _ in range(n)]

    import umap  # lazy (umap-learn)

    reducer = umap.UMAP(
        n_components=n_components,
        n_neighbors=min(params.get("n_neighbors", 15), n - 1),
        min_dist=params.get("min_dist", 0.1),
        metric=params.get("metric", "cosine"),
        random_state=params.get("random_state", 42),
    )
    coords = reducer.fit_transform(np.asarray(embeddings, dtype=np.float32))
    return [tuple(float(v) for v in row) for row in coords]


# ── Orchestration ────────────────────────────────────────────────────


async def _create_embedding_run(deployment_id: str, model_name: str, model_version: str, created_by: Optional[str]) -> str:
    from app.services.supabase_client import create_service_client

    svc = create_service_client()
    run_id = str(uuid.uuid4())

    def _insert():
        svc.table("embedding_runs").insert(
            {
                "id": run_id,
                "scope": "deployment",
                "scope_id": deployment_id,
                "deployment_id": deployment_id,
                "model_name": model_name,
                "model_version": model_version,
                "embedding_dim": get_embedding_dim(model_name),
                "execution_provider": "server_gpu",
                "reduction_method": "umap",
                "reduction_params": UMAP_PERSIST_PARAMS,
                "clustering_method": "hdbscan",
                "clustering_params": {"preset": DEFAULT_HDBSCAN_PRESET},
                "vector_space": get_vector_space(model_name),
                "status": "running",
                "created_by": created_by,
            }
        ).execute()

    await asyncio.to_thread(_insert)
    return run_id


async def _finish_embedding_run(run_id: str, status: str, image_count: int) -> None:
    from app.services.supabase_client import create_service_client

    svc = create_service_client()

    def _update():
        svc.table("embedding_runs").update({"status": status, "image_count": image_count, "completed_at": datetime.now(timezone.utc).isoformat()}).eq(
            "id", run_id
        ).execute()

    await asyncio.to_thread(_update)


async def _after_run(deployment_ids: list[str]) -> None:
    """A run with fingerprints is done: their projects' label checks follow (#448; off by flag)."""
    from app.jobs.label_checks import queue_after_brain_run

    await queue_after_brain_run(deployment_ids)


def _person_box_crops(svc, deployment_ids: list[str]) -> dict[str, tuple[str, str]]:
    """Each live photo's latest crop of a box a person drew (#449): media id to (deployment id, crop URL)."""
    out: dict[str, tuple[str, str]] = {}
    for i in range(0, len(deployment_ids), 50):
        part = deployment_ids[i : i + 50]
        for r in read_all(
            lambda part=part: (
                svc.table("observations")
                .select("id, media_id, deployment_id, crop_url, created_at, media!inner(id)")
                .in_("deployment_id", part)
                .eq("source_type", "human")
                .not_.is_("crop_url", "null")
                .not_.is_("bbox_x", "null")
                .is_("deleted_at", "null")
                .is_("media.deleted_at", "null")
                .order("created_at")
                .order("id")
            )
        ):
            out[r["media_id"]] = (r["deployment_id"], r["crop_url"])
    return out


def with_person_boxes(rows: list[dict], boxes: dict[str, tuple[str, str]]) -> list[dict]:
    """``rows`` of {id, deployment_id, crop_url} with a person's box crop in place of the AI's hero
    crop, and the photos only a person boxed added: the label a person drew is the one to fingerprint."""
    out = [{**r, "crop_url": boxes[r["id"]][1]} if r["id"] in boxes else r for r in rows]
    seen = {r["id"] for r in rows}
    return out + [{"id": m, "deployment_id": d, "crop_url": url} for m, (d, url) in boxes.items() if m not in seen]


async def _fetch_crops(deployment_id: str) -> list[dict]:
    """Return media rows for the deployment that have an animal_crop_url, or, with label checks on,
    a crop of a box a person drew (#449), which wins."""
    from app.services.supabase_client import create_service_client

    svc = create_service_client()

    def _fetch():
        found = read_all(
            lambda: (
                svc.table("media")
                .select("id, deployment_id, media_assets!inner(animal_crop_url)")
                .eq("deployment_id", deployment_id)
                .is_("deleted_at", "null")
                .order("id")
            )
        )
        rows = []
        for r in found:
            assets = r.get("media_assets")
            if isinstance(assets, list):
                assets = assets[0] if assets else None
            crop = (assets or {}).get("animal_crop_url")
            if crop:
                rows.append({"id": r["id"], "deployment_id": r["deployment_id"], "crop_url": crop})
        return with_person_boxes(rows, _person_box_crops(svc, [deployment_id])) if settings.FF_LABEL_CHECKS_ENABLED else rows

    return await asyncio.to_thread(_fetch)


async def embed_and_cluster_deployment(
    deployment_id: str,
    model_name: Optional[str] = None,
    created_by: Optional[str] = None,
    progress=None,
) -> dict:
    """Embed a deployment's animal crops, cluster them, and persist everything.

    Returns a summary dict. ``progress`` is an optional async callable(float, str).
    """
    from app.services.dinov3 import get_dinov3_service
    from app.services.supabase_client import create_service_client
    from app.services.vector_store import build_payload, get_vector_service

    async def _tick(pct: float, msg: str):
        if progress:
            await progress(pct, msg)

    ensure_embedding_available(model_name)
    if model_name:
        dino, resolved_model, model_version = None, model_name, model_name
    else:  # None or a blank name from the request: the configured default
        dino = get_dinov3_service()
        resolved_model, model_version = dino.model_name, dino.version

    run_id = await _create_embedding_run(deployment_id, resolved_model, model_version, created_by)
    logger.info("wildlife_brain_run_start", deployment_id=deployment_id, run_id=run_id, model=resolved_model)
    await _tick(0.05, "Fetching animal crops…")

    try:
        crops = await _fetch_crops(deployment_id)
        if not crops:
            await _finish_embedding_run(run_id, "complete", 0)
            return {"embedding_run_id": run_id, "image_count": 0, "clusters": 0, "message": "no animal crops"}

        media_ids = [c["id"] for c in crops]

        from app.services import inference_cache

        part = inference_cache.active()
        if part is not None:
            # The cluster embedded these crops already: keep the ones it has a vector for.
            resolved_crops = [(c["id"], c["deployment_id"], b"") for c in crops if part.has_vector(c["id"])]
        else:
            await _tick(0.15, f"Downloading {len(crops)} crops…")
            resolved_crops = await _resolve_crops_concurrent(crops)
        images: list[bytes] = [img for (_mid, _dep, img) in resolved_crops]
        kept_ids: list[str] = [mid for (mid, _dep, _img) in resolved_crops]
        media_ids = kept_ids
        if not images:
            await _finish_embedding_run(run_id, "complete", 0)
            return {"embedding_run_id": run_id, "image_count": 0, "clusters": 0, "message": "crops unresolvable"}

        await _tick(0.35, f"Embedding {len(images)} crops with DINOv3…")
        dino = dino or get_dinov3_service()
        embeddings = await (dino.embed(images, keys=kept_ids) if part is not None else dino.embed(images))

        await _tick(0.65, "Reducing + clustering…")
        umap_2d = await asyncio.to_thread(reduce_umap, embeddings, 2, UMAP_PERSIST_PARAMS)
        cluster_input = await asyncio.to_thread(prepare_cluster_input, embeddings)
        labels, probs = await asyncio.to_thread(cluster_hdbscan, cluster_input)
        purities = compute_cluster_purities(embeddings, labels)
        summaries = summarize_clusters(labels, probs)

        await _tick(0.8, "Storing vectors…")
        store = get_vector_service(resolved_model)
        payloads = [build_payload(deployment_id=deployment_id, embedding_run_id=run_id, cluster_id=int(labels[i])) for i in range(len(media_ids))]
        await store.upsert(media_ids, embeddings, payloads)

        await _tick(0.9, "Writing results…")
        me_rows = build_media_embedding_rows(media_ids, deployment_id, run_id, labels, probs, purities, umap_2d)
        ca_rows = build_cluster_assignment_rows(deployment_id, run_id, summaries, purities)

        svc = create_service_client()

        def _persist():
            for i in range(0, len(me_rows), 100):
                svc.table("media_embeddings").upsert(me_rows[i : i + 100], on_conflict="media_id").execute()
            if ca_rows:
                svc.table("cluster_assignments").upsert(ca_rows, on_conflict="deployment_id,embedding_run_id,cluster_id").execute()

        await asyncio.to_thread(_persist)

        await _finish_embedding_run(run_id, "complete", len(media_ids))
        await _after_run([deployment_id])
        n_clusters = len([s for s in summaries if not s.is_outlier])
        await _tick(1.0, "Done")
        logger.info("wildlife_brain_run_complete", run_id=run_id, images=len(media_ids), clusters=n_clusters)
        return {"embedding_run_id": run_id, "image_count": len(media_ids), "clusters": n_clusters}
    except Exception as exc:
        logger.error("wildlife_brain_run_failed", run_id=run_id, error=str(exc))
        await _finish_embedding_run(run_id, "failed", 0)
        raise
