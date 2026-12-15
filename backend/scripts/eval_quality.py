#!/usr/bin/env python3
# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""
eval_quality.py
===============
Score ``app.domain.image_quality`` against a person's ``night_ir`` and ``motion_blur``
labels: the check #164 asks for before any quality signal is written (at least 90%
agreement on each, over at least 200 frames).

Label first with ``label_presence.py``, toggling ``8`` (night_ir) and ``0`` (motion_blur)
on every frame where they apply. Every row of the CSV counts as checked: a blank
``conditions`` cell means neither. Include real night frames, as the labelled set of
2026-09-26 has none (#302).

Usage (from ``backend/``, any Python with Pillow and NumPy; no key, no network)::

    python scripts/eval_quality.py quality-labels.csv --root <export folder> --out quality.md

    # try another blur cut without editing the module
    python scripts/eval_quality.py quality-labels.csv --root <export folder> --blur-cut 35

Prints, per condition, the agreement and its confusion counts, whether the bar is met,
the quality classes the frames got, and the sharpness quartiles of the frames the person
called blurred and of the rest, to choose a cut from.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain import image_quality as iq  # noqa: E402
from scripts.eval_presence import LabelledFrame, read_labels  # noqa: E402

MIN_AGREEMENT = 0.90
MIN_FRAMES = 200
CONDITIONS = ("night_ir", "motion_blur")


@dataclass
class Agreement:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    def add(self, human: bool, machine: bool) -> None:
        if human and machine:
            self.tp += 1
        elif machine:
            self.fp += 1
        elif human:
            self.fn += 1
        else:
            self.tn += 1

    @property
    def frames(self) -> int:
        return self.tp + self.fp + self.fn + self.tn

    @property
    def agreement(self) -> Optional[float]:
        return (self.tp + self.tn) / self.frames if self.frames else None

    @property
    def meets_bar(self) -> bool:
        """Enough frames, enough agreement, and at least one frame the person marked: a CSV
        without the condition (the labelled set of 2026-09-26) would otherwise pass on its blanks."""
        return self.frames >= MIN_FRAMES and self.tp + self.fn > 0 and (self.agreement or 0.0) >= MIN_AGREEMENT


def machine_says(condition: str, report: iq.QualityReport, blur_cut: float) -> bool:
    if condition == "night_ir":
        return report.light == "night_ir"
    return report.sharpness is not None and report.sharpness < blur_cut


def score(frames: list[LabelledFrame], reports: dict[str, iq.QualityReport], blur_cut: float) -> dict[str, Agreement]:
    """Agreement per condition over the frames that decoded (a corrupted frame has no light or sharpness)."""
    out = {c: Agreement() for c in CONDITIONS}
    for f in frames:
        report = reports.get(f.path)
        if report is None or report.quality_class == "corrupted":
            continue
        for c in CONDITIONS:
            out[c].add(c in f.conditions, machine_says(c, report, blur_cut))
    return out


def _quartiles(values: list[float]) -> str:
    if not values:
        return "none"
    if len(values) < 4:
        return ", ".join(f"{v:.0f}" for v in sorted(values))
    q1, q2, q3 = statistics.quantiles(values, n=4)
    return f"min {min(values):.0f}, quartiles {q1:.0f} / {q2:.0f} / {q3:.0f}, max {max(values):.0f}"


def render(frames: list[LabelledFrame], reports: dict[str, iq.QualityReport], blur_cut: float, unreadable: int) -> str:
    scores = score(frames, reports, blur_cut)
    lines = [
        f"# Image quality against human labels ({len(frames)} frames, blur cut {blur_cut:g})",
        "",
        f"Bar: at least {MIN_AGREEMENT:.0%} agreement over at least {MIN_FRAMES} frames, for each condition.",
        "",
        "| Condition | Frames | Human yes | Agreement | TP | FP | FN | TN | Bar |",
        "|---|---:|---:|---:|---:|---:|---:|---:|:---:|",
    ]
    for c, a in scores.items():
        agree = f"{a.agreement:.1%}" if a.agreement is not None else "n/a"
        lines.append(f"| {c} | {a.frames} | {a.tp + a.fn} | {agree} | {a.tp} | {a.fp} | {a.fn} | {a.tn} | {'met' if a.meets_bar else 'not met'} |")
    classes = Counter(r.quality_class for r in reports.values())
    lines += ["", "Quality classes: " + ", ".join(f"{k} {v}" for k, v in classes.most_common())]
    if unreadable:
        lines.append(f"Unreadable files (missing or not opened): {unreadable}")
    sources = Counter(r.light_source for r in reports.values() if r.light_source)
    lines.append("Light decided by: " + (", ".join(f"{k} {v}" for k, v in sources.most_common()) or "nothing"))
    blurred = [r.sharpness for f in frames if (r := reports.get(f.path)) and r.sharpness is not None and "motion_blur" in f.conditions]
    rest = [r.sharpness for f in frames if (r := reports.get(f.path)) and r.sharpness is not None and "motion_blur" not in f.conditions]
    lines += [
        "",
        "Sharpness (Laplacian variance), to choose a cut from:",
        "",
        f"- called blurred by the person ({len(blurred)}): {_quartiles(blurred)}",
        f"- the rest ({len(rest)}): {_quartiles(rest)}",
    ]
    return "\n".join(lines) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("labels", help="CSV from label_presence.py with the conditions column")
    ap.add_argument("--root", default=None, help="folder that relative paths in the CSV are resolved against")
    ap.add_argument("--blur-cut", type=float, default=iq.BLUR_MAX_SHARPNESS, help="sharpness below which a frame counts as blurred")
    ap.add_argument("--limit", type=int, default=None, help="use only the first N frames")
    ap.add_argument("--out", default=None, help="write the markdown here (default: stdout)")
    args = ap.parse_args(argv)

    frames = read_labels(args.labels, args.root)[: args.limit]
    reports: dict[str, iq.QualityReport] = {}
    unreadable = 0
    for f in frames:
        try:
            reports[f.path] = iq.assess(Path(f.path).read_bytes())
        except OSError:
            unreadable += 1
    text = render(frames, reports, args.blur_cut, unreadable)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
