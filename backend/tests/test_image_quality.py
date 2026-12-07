# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""image_quality.py and eval_quality.py: light, the quality classes and the agreement count (#164)."""

from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image, ImageFilter

from app.domain import image_quality as iq
from scripts import eval_quality as eq
from scripts.eval_presence import LabelledFrame
from tests.test_eval_presence import DARK_NOTE, DAY_NOTE, _ww500_jpeg


def _jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _texture(size=(320, 240), seed=1) -> Image.Image:
    """A colour frame full of edges: sharp, mid-grey on average, nothing clipped."""
    rng = np.random.default_rng(seed)
    grey = rng.integers(40, 216, size=(size[1] // 8, size[0] // 8), dtype=np.uint8)
    grey = np.kron(grey, np.ones((8, 8), dtype=np.uint8))
    return Image.fromarray(np.stack([grey, grey // 2 + 40, 255 - grey], axis=-1))


def test_light_flash_fired_is_night_ir_whatever_the_exposure():
    assert iq.light_of(_ww500_jpeg(DAY_NOTE, flash=1)) == ("night_ir", "flash")
    assert iq.light_of(_ww500_jpeg(DAY_NOTE, flash=1, endian=">")) == ("night_ir", "flash")  # other cameras, #318
    assert iq.light_of(_ww500_jpeg(DAY_NOTE + ", 0, 0, 2")) == ("night_ir", "flash")  # the MakerNote copy (IR = 2)
    # A flash that did not fire decides nothing: the flash can be switched off.
    assert iq.light_of(_ww500_jpeg(DARK_NOTE, flash=0)) == ("night_ir", "exposure")
    assert iq.light_of(_ww500_jpeg(DAY_NOTE, flash=0)) == ("day", "exposure")


def test_light_from_ww500_exposure_beats_the_greyscale_ratio():
    # Both frames are greyscale, as every HM0360 frame is; the exposure decides.
    assert iq.light_of(_ww500_jpeg(DAY_NOTE)) == ("day", "exposure")
    assert iq.light_of(_ww500_jpeg(DARK_NOTE)) == ("night_ir", "exposure")
    assert iq.exposure_of({"integration_lines": 376, "analog_gain": 4, "digital_gain": 65}) == pytest.approx(6110)  # brightest day
    assert iq.exposure_of({"integration_lines": 376, "analog_gain": 4, "digital_gain": 128}) == iq.LOW_LIGHT_MIN_EXPOSURE
    assert iq.exposure_of({}) is None
    assert iq.exposure_of({"integration_lines": 0, "analog_gain": 0, "digital_gain": 0}) is None  # no sensor read


def test_light_falls_back_to_the_greyscale_ratio_without_metadata():
    assert iq.light_of(_ww500_jpeg()) == ("night_ir", "greyscale")
    assert iq.light_of(_ww500_jpeg(rgb=(30, 120, 60))) == ("day", "greyscale")
    assert iq.light_of(_ww500_jpeg("Canon MakerNote blob", rgb=(30, 120, 60))) == ("day", "greyscale")


def test_a_textured_day_frame_is_good():
    report = iq.assess(_jpeg(_texture()))
    assert report.quality_class == "good"
    assert report.light == "day"
    assert report.sharpness is not None and report.sharpness > iq.BLUR_MAX_SHARPNESS
    assert not report.blurred


def test_the_same_frame_smeared_is_motion_blur():
    report = iq.assess(_jpeg(_texture().filter(ImageFilter.GaussianBlur(6))))
    assert report.quality_class == "motion_blur"
    assert report.blurred


@pytest.mark.parametrize(
    "grey, expected",
    [
        pytest.param(np.full((240, 320), 5, np.uint8), "dark", id="nearly black"),
        pytest.param(np.full((240, 320), 252, np.uint8), "overexposed", id="blown"),
        pytest.param(np.concatenate([np.full((160, 320), 2, np.uint8), np.full((80, 320), 120, np.uint8)]), "underexposed", id="two thirds crushed"),
    ],
)
def test_exposure_classes(grey, expected):
    assert iq.assess(_jpeg(Image.fromarray(grey).convert("RGB"))).quality_class == expected


def test_a_flat_night_frame_is_ir_low_contrast_before_blur():
    rng = np.random.default_rng(2)
    flat = (90 + rng.integers(-6, 7, size=(240, 320))).astype(np.uint8)
    report = iq.assess(_jpeg(Image.fromarray(flat).convert("RGB")))  # greyscale, no EXIF: night_ir
    assert (report.light, report.light_source) == ("night_ir", "greyscale")
    assert report.quality_class == "ir_low_contrast"


def test_a_frame_that_does_not_decode_is_corrupted():
    whole = _jpeg(_texture())
    assert iq.assess(b"not an image").quality_class == "corrupted"
    assert iq.assess(whole[: len(whole) // 2]).quality_class == "corrupted"  # truncated upload
    assert iq.assess(b"not an image").sharpness is None


def test_frames_are_measured_at_the_preview_size():
    big = _texture(size=(1600, 1200)).resize((3200, 2400))
    report = iq.assess(_jpeg(big))
    small = iq.assess(_jpeg(big.resize((800, 600))))
    assert report.sharpness == pytest.approx(small.sharpness, rel=0.2)


def _report(light="day", sharpness=100.0, quality="good"):
    return iq.QualityReport(quality, light=light, light_source="exposure", sharpness=sharpness)


def test_eval_counts_agreement_per_condition_and_skips_corrupted():
    frames = [
        LabelledFrame("a", "a", True, conditions=("night_ir",)),
        LabelledFrame("b", "b", True, conditions=("motion_blur",)),
        LabelledFrame("c", "c", False),
        LabelledFrame("d", "d", False, conditions=("night_ir", "motion_blur")),
        LabelledFrame("e", "e", False),
    ]
    reports = {
        "a": _report(light="night_ir"),  # night agrees
        "b": _report(sharpness=5.0),  # blur agrees
        "c": _report(light="night_ir"),  # night false alarm
        "d": _report(),  # both missed
        "e": iq.QualityReport("corrupted"),  # not counted
    }
    scores = eq.score(frames, reports, blur_cut=20.0)
    night, blur = scores["night_ir"], scores["motion_blur"]
    assert (night.tp, night.fp, night.fn, night.tn) == (1, 1, 1, 1)
    assert (blur.tp, blur.fp, blur.fn, blur.tn) == (1, 0, 1, 2)
    assert night.agreement == 0.5 and not night.meets_bar


def test_the_bar_needs_both_the_share_and_the_frames():
    a = eq.Agreement(tp=20, tn=160, fp=10, fn=9)  # 199 frames at 90.5%
    assert not a.meets_bar
    a.add(True, True)  # the 200th
    assert a.meets_bar
    assert not eq.Agreement(tp=10, tn=170, fp=20, fn=10).meets_bar  # 210 frames at 85.7%
    assert not eq.Agreement(tn=195, fp=5).meets_bar  # 97.5%, but nobody marked the condition


def test_eval_main_writes_the_table(tmp_path):
    (tmp_path / "sharp.jpg").write_bytes(_jpeg(_texture()))
    (tmp_path / "soft.jpg").write_bytes(_jpeg(_texture().filter(ImageFilter.GaussianBlur(6))))
    csv_path = tmp_path / "labels.csv"
    csv_path.write_text(
        "path,burst_id,has_animal,label,labelled_by,labelled_at,notes,animal_size,visibility,conditions,distance\n"
        "sharp.jpg,s,0,empty,v,t,,,,,\n"
        "soft.jpg,b,0,empty,v,t,,,,motion_blur,\n"
        "gone.jpg,g,0,empty,v,t,,,,,\n",
        encoding="utf-8",
    )
    out = tmp_path / "q.md"
    assert eq.main([str(csv_path), "--root", str(tmp_path), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "| motion_blur | 2 | 1 | 100.0% | 1 | 0 | 0 | 1 | not met |" in text
    assert "Unreadable files (missing or not opened): 1" in text
    assert "called blurred by the person (1)" in text


def test_quality_signals_carry_the_class_and_the_sharpness():
    assert iq.quality_signals(iq.QualityReport("good", sharpness=42.0)) == {"quality_class": "good", "quality_sharpness": 42.0}
    # A frame that does not decode has no sharpness, so it gets no sharpness row.
    assert iq.quality_signals(iq.QualityReport("corrupted")) == {"quality_class": "corrupted", "quality_sharpness": None}
