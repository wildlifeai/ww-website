#!/usr/bin/env python3
# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""
disagreement_matrix.py
======================
The disagreement matrix of one or more deployments (#166): every combination of the presence
verdicts (SpeciesNet, the camera's model, Gemini, motion, the consensus), how many photos have
it, how many a person reviewed and called an animal, and each source's recall. With
``--weights`` it fits the evidence score's weights to the reviewed photos and compares them with
v1 on the same photos. What each column means is section 14 of the evidence-pipeline architecture
report; the logic is ``app/domain/disagreement.py``.

Usage (from ``backend/``, with ``SUPABASE_URL`` and ``SUPABASE_SERVICE_ROLE_KEY`` of the
environment to read in the root ``.env``; ``scripts/fetch-env.sh`` writes dev's)::

    python scripts/disagreement_matrix.py <deployment_id> [<deployment_id> ...] --out matrix.md
    python scripts/disagreement_matrix.py <deployment_id> --csv matrix.csv --weights

It only reads. Each deployment gets its own matrix and recall; the weights are fitted over all
the deployments given together.
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path
from typing import Optional, Sequence

# Allow running as ``python scripts/disagreement_matrix.py`` from backend/ (app.* imports).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain import disagreement as dm  # noqa: E402
from app.domain.burst_evidence import THRESHOLD_V1, WEIGHTS_V1  # noqa: E402

HEADERS = ("SpeciesNet", "Camera", "Gemini", "Motion", "Consensus")
CSV_COLUMNS = ("deployment_id",) + dm.MATRIX_COLUMNS + ("frames", "reviewed", "human_animal", "animal_share", "agreement")


def _mark(v: dm.Verdict) -> str:
    return "-" if v is None else str(v)


def _share(x: Optional[float]) -> str:
    return "" if x is None else f"{x:.0%}"


def matrix_table(cells: Sequence[dm.Cell]) -> list[str]:
    lines = [
        "| " + " | ".join(HEADERS) + " | Frames | Reviewed | Person: animal | Animal share | Agrees with consensus |",
        "|" + "---|" * (len(HEADERS) + 5),
    ]
    for c in cells:
        marks = " | ".join(_mark(v) for v in c.pattern)
        lines.append(f"| {marks} | {c.frames} | {c.reviewed} | {c.human_animal} | {_share(c.animal_share)} | {_share(c.agreement)} |")
    return lines


def recall_table(recalls: Sequence[dm.Recall]) -> list[str]:
    lines = ["| Source | Called animal | Of | Recall | No verdict |", "|---|---:|---:|---:|---:|"]
    for r in recalls:
        lines.append(f"| {r.source} | {r.hits} | {r.n} | {_share(r.share)} | {r.absent} |")
    return lines


def outcome_line(name: str, o: dm.Outcome) -> str:
    return (
        f"- {name}: {o.animals_found} of {o.animals} animals at or above {THRESHOLD_V1}, "
        f"{o.animals_suspicious} more in the suspicious band; {o.blanks_flagged} of {o.blanks} blanks at or above it"
    )


def weights_section(fit: dm.WeightFit, verdicts: Sequence[dm.PhotoVerdicts]) -> list[str]:
    lines = [
        "## Weights",
        "",
        f"Fitted on {fit.reviewed} reviewed photos.",
        "",
        "| Signal | v1 | v2 | Reviewed positives | |",
        "|---|---:|---:|---:|---|",
    ]
    for signal, v1 in WEIGHTS_V1.items():
        note = "fitted" if signal in fit.fitted else f"kept: {fit.kept.get(signal, '')}"
        lines.append(f"| `{signal}` | {v1:.2f} | {fit.weights[signal]:.2f} | {fit.positives.get(signal, '')} | {note} |")
    lines += [
        "",
        "On the same photos, from their verdicts only (`near_threshold` left out of both):",
        "",
        outcome_line("v1", dm.evaluate(verdicts, WEIGHTS_V1)),
        outcome_line("v2", dm.evaluate(verdicts, fit.weights)),
    ]
    return lines


def report(by_deployment: dict[str, list[dm.PhotoVerdicts]], fit: Optional[dm.WeightFit] = None) -> str:
    lines = [
        "# Disagreement matrix",
        "",
        "1 is animal (any non-blank type), 0 is blank, - is no verdict. Camera is the camera's own model.",
    ]
    for deployment_id, verdicts in by_deployment.items():
        reviewed = [v for v in verdicts if v.human is not None]
        animals = sum(v.human or 0 for v in reviewed)
        lines += [
            "",
            f"## Deployment `{deployment_id}`",
            "",
            f"{len(verdicts)} photos, {len(reviewed)} reviewed: {animals} animal, {len(reviewed) - animals} blank.",
            "",
            *matrix_table(dm.matrix(verdicts)),
            "",
            "Recall, of the photos a person called an animal:",
            "",
            *recall_table(dm.recall(verdicts) + [dm.suspicious_recall(verdicts)]),
            "",
            "`suspicious_band` is of the animals the consensus called blank: how many scored in the suspicious band.",
        ]
    if fit is not None:
        everything = [v for vs in by_deployment.values() for v in vs]
        lines += ["", *weights_section(fit, everything)]
    return "\n".join(lines) + "\n"


def write_csv(path: Path, by_deployment: dict[str, list[dm.PhotoVerdicts]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(CSV_COLUMNS)
        for deployment_id, verdicts in by_deployment.items():
            for c in dm.matrix(verdicts):
                share = "" if c.animal_share is None else f"{c.animal_share:.4f}"
                agreement = "" if c.agreement is None else f"{c.agreement:.4f}"
                writer.writerow([deployment_id, *("" if v is None else v for v in c.pattern), c.frames, c.reviewed, c.human_animal, share, agreement])


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("deployments", nargs="+", help="deployment ids")
    parser.add_argument("--out", type=Path, help="write the markdown here instead of printing it")
    parser.add_argument("--csv", type=Path, help="also write the matrix as CSV, one row per combination")
    parser.add_argument("--weights", action="store_true", help="fit v2 weights to the reviewed photos and compare them with v1")
    args = parser.parse_args(argv)

    from app.services.supabase_client import create_service_client

    svc = create_service_client()
    by_deployment = {d: dm.fetch_deployment(svc, d) for d in args.deployments}
    fit = dm.fit_weights([v for vs in by_deployment.values() for v in vs]) if args.weights else None
    text = report(by_deployment, fit)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    if args.csv:
        write_csv(args.csv, by_deployment)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
