# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Image quality of one frame: night IR or day, sharpness, exposure, and whether it decodes (#164).

``assess`` gives a frame one ``quality_class`` from pixels and EXIF alone, at most the
preview's size, so a check on the labelled set and a run in the pipeline see the same
image. Poor quality lowers trust in a blank; it never makes a frame an animal.

Rain, fog and lens obstruction are not here: pixel rules for them are weak, and they come
from Gemini's answers instead (#164's scope note, 6 Dec 2026).

The cuts below are provisional until ``scripts/eval_quality.py`` has scored them against 200
frames a person labelled for ``night_ir`` and ``motion_blur`` (the 90% bar in #164). Media
preparation writes ``quality_signals`` only with ``FF_IMAGE_QUALITY_ENABLED``, off until then.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
from PIL import Image

from app.domain.exif import parse_exif_from_bytes

# The preview's longest edge (``media_registry.PREVIEW_MAX``): sharpness depends on scale, so
# every frame is measured at no more than this.
WORKING_MAX = 800

# A frame whose colour channels differ by less than this (mean absolute
# difference on 0-255, after downscaling) is treated as greyscale, i.e. night IR.
# Only for frames without flash or exposure metadata: the WW500's HM0360 is
# monochrome, so every frame it takes is greyscale (#302).
GREYSCALE_MAX_CHANNEL_DIFF = 3.0

# Exposure (``exposure_of``: integration lines x analog gain x digital gain) at or
# above which a WW500 frame without a fired flash counts as night_ir: full
# integration (376 lines), analog code 4 (16x) and digital gain 2x, so the AE has
# run past the analog gain and is spending digital gain. Chosen from the labelled
# set (2026-09-26, Tommy_WW_Tests left out): integration is 376 lines on all 658
# frames with a MakerNote, and on the Colorado deployment the analog code climbs
# from 1 at 17:30 to 4 at 20:15 local time, daylight to dusk. The highest
# ambient-lit exposure is 6,110 (376, code 4, digital 65); the one frame above the
# cut (376, code 4, digital 192, ae_mean 5, not converged) is black. The firmware's
# flash rule (lightSensor.c, analog code above 2) would put 94 of these ambient-lit
# frames in night_ir.
LOW_LIGHT_MIN_EXPOSURE = 376 * 16 * 2

# Provisional cuts, on 0-255 luminance at WORKING_MAX (see the module docstring).
DARK_MAX_MEAN = 16.0  # nearly black: nothing in the frame can be judged
CLIPPED_LOW = 8  # a pixel at or below this is crushed to black
CLIPPED_HIGH = 247  # a pixel at or above this is blown to white
UNDEREXPOSED_MIN_SHARE = 0.5  # half the frame crushed
OVEREXPOSED_MIN_SHARE = 0.25  # a quarter of the frame blown
IR_LOW_CONTRAST_MAX_STD = 20.0  # a night IR frame this flat hides an animal against the ground
# Laplacian variance below this reads as motion blur. It measures texture and noise as well
# as focus, and JPEG compression lowers it: on the labelled set the same WW500 scene reads
# about 25 as a JPEG and 68 as its BMP twin (MEDIA_VICTOR_090626), and the Colorado frames
# 50 to 350. So the cut sits under the sharp JPEGs seen so far until labels set it.
BLUR_MAX_SHARPNESS = 20.0

QUALITY_CLASSES = ("good", "corrupted", "dark", "overexposed", "underexposed", "ir_low_contrast", "motion_blur")

# The rows' media_evidence source_version. A new cut or class is a new version, so the rows it
# writes sit beside the old ones instead of rewriting them.
QUALITY_VERSION = "quality_v1"


@dataclass(frozen=True)
class QualityReport:
    """One frame's measures and the class they give. ``light`` is ``night_ir`` or ``day``."""

    quality_class: str
    light: str = ""
    light_source: str = ""
    sharpness: Optional[float] = None
    mean_luma: Optional[float] = None
    luma_std: Optional[float] = None
    dark_share: Optional[float] = None
    bright_share: Optional[float] = None

    @property
    def blurred(self) -> bool:
        """Sharpness under the cut, whatever class won: a flat IR frame can be blurred too."""
        return self.sharpness is not None and self.sharpness < BLUR_MAX_SHARPNESS


def quality_signals(report: QualityReport) -> dict[str, Any]:
    """The frame's ``media_evidence`` signals, source ``quality``: its class, and its sharpness unless it did not decode."""
    return {"quality_class": report.quality_class, "quality_sharpness": report.sharpness}


def is_greyscale(data: bytes, max_channel_diff: float = GREYSCALE_MAX_CHANNEL_DIFF) -> bool:
    """True when the frame's colour channels agree within ``max_channel_diff``: a night IR capture."""
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail((64, 64))
    px = np.asarray(img, dtype=np.int16).reshape(-1, 3)
    if not len(px):
        return True
    diff = float((px.max(axis=1) - px.min(axis=1)).mean())
    return diff <= max_channel_diff


def exposure_of(exif: dict) -> Optional[float]:
    """Integration lines x analog x digital gain from the WW500 MakerNote fields, or None without them.

    The analog code (ANALOG_GAIN bits 4-6, ``hm0360_md.c``) is read as a power of
    two and the digital gain as 64 = 1x. An all-zero read (no sensor) is None.
    """
    lines, analog, digital = (exif.get(k) for k in ("integration_lines", "analog_gain", "digital_gain"))
    if not lines or analog is None or not digital:
        return None
    return lines * 2**analog * digital / 64


def light_of(data: bytes, exif: Optional[dict] = None) -> tuple[str, str]:
    """``(night_ir | day, source)`` for one frame, from the first source it carries.

    ``flash``: EXIF Flash (or the MakerNote copy) says the flash fired, night_ir; a
    flash that did not fire decides nothing, since the flash can be switched off.
    ``exposure``: the WW500 MakerNote AE fields against ``LOW_LIGHT_MIN_EXPOSURE``.
    ``greyscale``: the channel ratio, for frames with neither (other cameras).
    ``exif`` is the parsed EXIF when the caller already has it.
    """
    exif = parse_exif_from_bytes(data) if exif is None else exif
    if exif.get("flash_fired"):
        return "night_ir", "flash"
    exposure = exposure_of(exif)
    if exposure is not None:
        return ("night_ir" if exposure >= LOW_LIGHT_MIN_EXPOSURE else "day"), "exposure"
    return ("night_ir" if is_greyscale(data) else "day"), "greyscale"


def laplacian_sharpness(grey: np.ndarray) -> float:
    """Variance of the 3x3 Laplacian of a greyscale frame: higher is sharper.

    The measure image clustering used before #453 (``laplacian_variance_sharpness``),
    on the valid region, without OpenCV.
    """
    g = grey.astype(np.float32)
    if g.shape[0] < 3 or g.shape[1] < 3:
        return float(np.var(g)) if g.size else 0.0
    lap = g[:-2, 1:-1] + g[1:-1, :-2] - 4 * g[1:-1, 1:-1] + g[1:-1, 2:] + g[2:, 1:-1]
    return float(np.var(lap))


def _decode(data: bytes) -> Optional[Image.Image]:
    """The frame as a luminance image at no more than WORKING_MAX, or None when it does not decode."""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()  # a truncated JPEG raises here, not at open
    except Exception:
        return None
    img = img.convert("L")
    img.thumbnail((WORKING_MAX, WORKING_MAX))
    return img


def assess(data: bytes, exif: Optional[dict] = None) -> QualityReport:
    """The frame's quality class and the measures behind it.

    The first class that applies wins, in this order: corrupted, dark, overexposed,
    underexposed, ir_low_contrast (a flat night frame, whose low sharpness the flatness
    already explains), motion_blur, good.
    """
    img = _decode(data)
    if img is None or img.width == 0 or img.height == 0:
        return QualityReport("corrupted")
    try:
        light, light_source = light_of(data, exif)
    except Exception:
        light, light_source = "", ""
    grey = np.asarray(img, dtype=np.uint8)
    mean = float(grey.mean())
    std = float(grey.std())
    dark_share = float((grey <= CLIPPED_LOW).mean())
    bright_share = float((grey >= CLIPPED_HIGH).mean())
    sharpness = laplacian_sharpness(grey)
    if mean < DARK_MAX_MEAN:
        quality = "dark"
    elif bright_share >= OVEREXPOSED_MIN_SHARE:
        quality = "overexposed"
    elif dark_share >= UNDEREXPOSED_MIN_SHARE:
        quality = "underexposed"
    elif light == "night_ir" and std < IR_LOW_CONTRAST_MAX_STD:
        quality = "ir_low_contrast"
    elif sharpness < BLUR_MAX_SHARPNESS:
        quality = "motion_blur"
    else:
        quality = "good"
    return QualityReport(
        quality,
        light=light,
        light_source=light_source,
        sharpness=sharpness,
        mean_luma=mean,
        luma_std=std,
        dark_share=dark_share,
        bright_share=bright_share,
    )
