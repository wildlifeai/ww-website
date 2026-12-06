# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""The disagreement matrix across the presence verdicts (#166, report section 14).

Per photo, one verdict from each source: SpeciesNet, the camera's own model (edge), Gemini,
motion, the fusion's consensus row and a person. 1 is animal (any non-blank type), 0 is blank,
None is no verdict. The matrix groups a deployment's photos by the machine verdicts and counts,
in each combination, how many a person reviewed and how many of those they called an animal.

It is what replaces the hand-set evidence weights (``burst_evidence.WEIGHTS_V1``):
:func:`fit_weights` fits the weights of the binary signals to the reviewed photos, and
:func:`evaluate` compares two weight sets on the same photos. Section 14 of the evidence-pipeline
architecture report says how each verdict is read; ``scripts/disagreement_matrix.py`` runs it.

The rows come from ``observations`` and ``media_evidence`` (:func:`fetch_deployment`), read with
the service role. Everything else here is pure.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from app.domain.burst_evidence import (
    MOTION_CAMERA_SHIFT_FRAC,
    MOTION_FULL_FRAC,
    NON_ANIMAL_EDGE_TYPES,
    SUSPICIOUS_V1,
    THRESHOLD_V1,
    WEIGHTS_V1,
    gemini_verdict,
    is_edge_row,
    speciesnet_type,
)
from app.domain.public_api import is_human_reviewed, is_inaturalist_row, photo_verdict
from app.services import media_evidence
from app.services.db_utils import read_all

Verdict = Optional[int]

# The machine verdicts that make a combination, in the matrix's column order.
MATRIX_COLUMNS = ("speciesnet", "edge", "gemini", "motion", "consensus")
# The sources whose recall is reported, the consensus included.
RECALL_SOURCES = MATRIX_COLUMNS

# A fitted source and the score signal its weight belongs to. near_threshold is continuous and
# not a verdict, so it keeps its v1 weight.
FITTED_SIGNALS = {
    "speciesnet": "speciesnet_presence",
    "gemini": "gemini_presence",
    "edge": "edge_presence",
    "motion": "motion",
    "neighbour": "neighbour_animal",
}
# Under this many reviewed photos where a source says animal, its weight is not fitted (section 16's guard).
MIN_POSITIVES = 30

# The media_evidence signals the verdicts read.
EVIDENCE_SIGNALS = ("edge_presence", "motion_frac", "neighbour_animal", "evidence_score")

_OBSERVATION_COLUMNS = (
    "id, media_id, source_type, ai_origin, source_model_version, observation_type, review_status, "
    "classification_method, classification_timestamp, observation_comments, confidence, scientific_name"
)


@dataclass(frozen=True)
class PhotoVerdicts:
    media_id: str
    deployment_id: str
    speciesnet: Verdict = None
    edge: Verdict = None
    gemini: Verdict = None
    motion: Verdict = None
    neighbour: Verdict = None
    consensus: Verdict = None
    human: Verdict = None
    evidence_score: Optional[float] = None

    def get(self, source: str) -> Verdict:
        return getattr(self, source)

    @property
    def pattern(self) -> tuple[Verdict, ...]:
        return tuple(self.get(c) for c in MATRIX_COLUMNS)


@dataclass(frozen=True)
class Cell:
    """One combination of machine verdicts: how often it occurs and what the people said."""

    pattern: tuple[Verdict, ...]
    frames: int
    reviewed: int
    human_animal: int
    consensus_agrees: int

    @property
    def animal_share(self) -> Optional[float]:
        """Share of the reviewed photos a person called an animal; None when none was reviewed."""
        return self.human_animal / self.reviewed if self.reviewed else None

    @property
    def agreement(self) -> Optional[float]:
        """Share of the reviewed photos where the person agreed with the consensus; None without either."""
        if not self.reviewed or self.pattern[MATRIX_COLUMNS.index("consensus")] is None:
            return None
        return self.consensus_agrees / self.reviewed


@dataclass(frozen=True)
class Recall:
    """Of the photos a person called an animal, how many a source called one too."""

    source: str
    hits: int
    n: int
    absent: int

    @property
    def share(self) -> Optional[float]:
        return self.hits / self.n if self.n else None


@dataclass(frozen=True)
class WeightFit:
    weights: dict[str, float]
    fitted: tuple[str, ...]
    kept: dict[str, str]
    positives: dict[str, int]
    reviewed: int


@dataclass(frozen=True)
class Outcome:
    """A weight set on the reviewed photos: animals reaching the threshold, and blanks reaching it."""

    animals: int
    animals_found: int
    animals_suspicious: int
    blanks: int
    blanks_flagged: int


# ── One photo's verdicts ─────────────────────────────────────────────


def _non_blank(observation_type: Any) -> int:
    return 0 if observation_type == "blank" else 1


def human_verdict(observations: Sequence[dict]) -> Verdict:
    """The person's verdict as the card shows it (``photo_verdict``); None when nobody reviewed the photo."""
    rows = [o for o in observations if not is_inaturalist_row(o)]
    if not any(is_human_reviewed(o) for o in rows):
        return None
    row, empty = photo_verdict(rows)
    if row is None:
        return 0 if empty else None
    return _non_blank(row.get("observation_type"))


def motion_verdict(motion_frac: Optional[float]) -> Verdict:
    """1 from ``MOTION_FULL_FRAC`` up; a whole-frame change (camera shift, light) is 0, as the fusion reads it."""
    if motion_frac is None:
        return None
    return 1 if MOTION_FULL_FRAC <= motion_frac <= MOTION_CAMERA_SHIFT_FRAC else 0


def edge_verdict(observations: Sequence[dict], edge_presence: Optional[float]) -> Verdict:
    """The fusion's ``edge_presence`` signal; else 1 with a camera animal row; else None.

    Edge rows exist only for positives, so a camera blank is known only from the signal.
    """
    if edge_presence is not None:
        return 1 if edge_presence >= 0.5 else 0
    if any(is_edge_row(o) and o.get("observation_type") not in NON_ANIMAL_EDGE_TYPES for o in observations):
        return 1
    return None


def photo_verdicts(media_id: str, deployment_id: str, observations: Sequence[dict], evidence: dict[str, float]) -> PhotoVerdicts:
    """Every source's verdict for one photo, from its rows and its ``{signal: value}`` evidence."""
    sn = speciesnet_type(observations)
    gem = gemini_verdict(observations)
    consensus = next((o for o in observations if o.get("source_type") == "consensus"), None)
    neighbour = evidence.get("neighbour_animal")
    return PhotoVerdicts(
        media_id=media_id,
        deployment_id=deployment_id,
        speciesnet=None if sn is None else _non_blank(sn),
        edge=edge_verdict(observations, evidence.get("edge_presence")),
        gemini=None if gem is None else int(gem[0]),
        motion=motion_verdict(evidence.get("motion_frac")),
        neighbour=None if neighbour is None else int(neighbour >= 0.5),
        consensus=None if consensus is None else _non_blank(consensus.get("observation_type")),
        human=human_verdict(observations),
        evidence_score=evidence.get("evidence_score"),
    )


def build_verdicts(media: Iterable[dict], observations: Iterable[dict], evidence: Iterable[dict]) -> list[PhotoVerdicts]:
    """Every photo's verdicts. A photo with no rows has none, and still counts as a frame.

    ``evidence`` rows carry ``media_id``, ``signal``, ``value`` and ``computed_at``; where a
    signal has several source versions the latest wins, as ``media_evidence.read_signal`` reads it.
    """
    by_media: dict[str, list[dict]] = {}
    for o in observations:
        by_media.setdefault(o["media_id"], []).append(o)
    latest: dict[tuple[str, str], tuple[str, float]] = {}
    for e in evidence:
        if e.get("value") is None:
            continue
        key = (e["media_id"], e["signal"])
        stamp = str(e.get("computed_at") or "")
        if key not in latest or stamp > latest[key][0]:
            latest[key] = (stamp, float(e["value"]))
    signals: dict[str, dict[str, float]] = {}
    for (media_id, signal), (_, value) in latest.items():
        signals.setdefault(media_id, {})[signal] = value
    return [photo_verdicts(m["id"], m["deployment_id"], by_media.get(m["id"], []), signals.get(m["id"], {})) for m in media]


# ── The matrix and recall ────────────────────────────────────────────


def matrix(verdicts: Iterable[PhotoVerdicts]) -> list[Cell]:
    """Every combination of machine verdicts that occurs, most frames first."""
    counts: dict[tuple[Verdict, ...], list[int]] = {}
    for v in verdicts:
        c = counts.setdefault(v.pattern, [0, 0, 0, 0])
        c[0] += 1
        if v.human is not None:
            c[1] += 1
            c[2] += v.human
            c[3] += int(v.consensus is not None and v.consensus == v.human)
    cells = [Cell(pattern, *c) for pattern, c in counts.items()]
    return sorted(cells, key=lambda c: (-c.frames, tuple(-1 if x is None else x for x in c.pattern)))


def recall(verdicts: Iterable[PhotoVerdicts], sources: Sequence[str] = RECALL_SOURCES) -> list[Recall]:
    """Per source, of the photos a person called an animal: how many it called one, out of those it ruled on."""
    animals = [v for v in verdicts if v.human == 1]
    out = []
    for source in sources:
        ruled = [v for v in animals if v.get(source) is not None]
        out.append(Recall(source, sum(1 for v in ruled if v.get(source) == 1), len(ruled), len(animals) - len(ruled)))
    return out


def suspicious_recall(verdicts: Iterable[PhotoVerdicts], suspicious: float = SUSPICIOUS_V1, threshold: float = THRESHOLD_V1) -> Recall:
    """Of the animals the consensus called blank, how many scored in the suspicious band, the review queue's top.

    ``n`` counts the misses with a score; ``absent`` the misses without one.
    """
    misses = [v for v in verdicts if v.human == 1 and v.consensus == 0]
    scored = [v for v in misses if v.evidence_score is not None]
    hits = sum(1 for v in scored if suspicious <= (v.evidence_score or 0.0) < threshold)
    return Recall("suspicious_band", hits, len(scored), len(misses) - len(scored))


# ── v2 weights ───────────────────────────────────────────────────────


def _inputs(v: PhotoVerdicts) -> dict[str, Verdict]:
    return {signal: v.get(source) for source, signal in FITTED_SIGNALS.items()}


def fit_weights(
    verdicts: Iterable[PhotoVerdicts],
    base: Optional[dict[str, float]] = None,
    min_positives: int = MIN_POSITIVES,
    iterations: int = 500,
) -> WeightFit:
    """Fit the binary signals' weights to the reviewed photos; the others keep ``base``.

    Least squares of the score (a weighted sum over the present signals, as ``evidence_score``)
    against the person's verdict, each weight held in [0, 1], by coordinate descent. An absent
    signal adds nothing. A signal that says animal on fewer than ``min_positives`` reviewed
    photos keeps its ``base`` weight, and so does ``near_threshold``, which is not a verdict
    and is left out of the fit. The weights are rounded to two decimals.
    """
    base = dict(WEIGHTS_V1 if base is None else base)
    reviewed = [v for v in verdicts if v.human is not None]
    rows = [(_inputs(v), v.human or 0) for v in reviewed]
    positives = {signal: sum(1 for x, _ in rows if x[signal] == 1) for signal in FITTED_SIGNALS.values()}
    free = tuple(s for s in FITTED_SIGNALS.values() if positives[s] >= min_positives)
    kept = {s: f"{positives[s]} reviewed positives, under {min_positives}" for s in FITTED_SIGNALS.values() if s not in free}
    kept["near_threshold"] = "not a verdict, not fitted"
    weights = dict(base)

    def predicted(x: dict[str, Verdict]) -> float:
        return sum(weights[s] * (x[s] or 0) for s in FITTED_SIGNALS.values())

    for _ in range(iterations):
        moved = 0.0
        for s in free:
            on = [(x, y) for x, y in rows if x[s] == 1]
            if not on:
                continue
            # The best w_s with the others fixed: the mean of (y - the rest's prediction) where s is on.
            target = sum(y - (predicted(x) - weights[s]) for x, y in on) / len(on)
            new = min(1.0, max(0.0, target))
            moved = max(moved, abs(new - weights[s]))
            weights[s] = new
        if moved < 1e-9:
            break
    weights = {s: round(w, 2) for s, w in weights.items()}
    return WeightFit(weights=weights, fitted=free, kept=kept, positives=positives, reviewed=len(reviewed))


def score(v: PhotoVerdicts, weights: dict[str, float]) -> float:
    """The evidence score of the photo's binary verdicts under ``weights``, clamped to [0, 1]."""
    x = _inputs(v)
    total = sum(weights.get(s, 0.0) * (x[s] or 0) for s in FITTED_SIGNALS.values())
    return max(0.0, min(1.0, total))


def evaluate(
    verdicts: Iterable[PhotoVerdicts],
    weights: dict[str, float],
    threshold: float = THRESHOLD_V1,
    suspicious: float = SUSPICIOUS_V1,
) -> Outcome:
    """How ``weights`` sort the reviewed photos: animals at or above the threshold, or in the band below it, and blanks at or above it."""
    animals = blanks = found = band = flagged = 0
    for v in verdicts:
        if v.human is None:
            continue
        s = score(v, weights)
        if v.human == 1:
            animals += 1
            found += int(s >= threshold)
            band += int(suspicious <= s < threshold)
        else:
            blanks += 1
            flagged += int(s >= threshold)
    return Outcome(animals=animals, animals_found=found, animals_suspicious=band, blanks=blanks, blanks_flagged=flagged)


# ── Reading a deployment ─────────────────────────────────────────────


def fetch_deployment(svc, deployment_id: str) -> list[PhotoVerdicts]:
    """A deployment's photos, observations and evidence, read with the service role, as verdicts.

    Deleted photos and rows are left out. Without the ``media_evidence`` table, edge, motion,
    neighbour and the score come only from the rows that carry them, or are absent.
    """
    media = read_all(lambda: svc.table("media").select("id, deployment_id").eq("deployment_id", deployment_id).is_("deleted_at", "null").order("id"))
    observations = read_all(
        lambda: svc.table("observations").select(_OBSERVATION_COLUMNS).eq("deployment_id", deployment_id).is_("deleted_at", "null").order("id")
    )
    evidence: list[dict] = []
    if media_evidence.table_available(svc):
        evidence = read_all(
            lambda: (
                svc.table("media_evidence")
                .select("media_id, signal, value, computed_at")
                .eq("deployment_id", deployment_id)
                .in_("signal", list(EVIDENCE_SIGNALS))
                .order("id")
            )
        )
    return build_verdicts(media, observations, evidence)
