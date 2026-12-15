# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""domain/exif_gps.py and the upload's GPS step (#582): the deployment's point into a photo's EXIF GPS,
on a real WW500 frame, every other byte as it was."""

from __future__ import annotations

import io
import struct
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from app.domain.exif import parse_exif_from_bytes
from app.domain.exif_gps import (
    ExifGpsError,
    corrected_photo,
    deployment_point,
    distance_m,
    gps_needs_correction,
    write_gps,
)

ROOT = Path(__file__).resolve().parents[2]
# A WW500 frame with MakerNote, UserComment, the deployment id and a GPS IFD of 0,0.
WW500 = ROOT / "test-fixtures/camera-trap/sdcard/dev-sdcard/MEDIA/32f55229/IMAGES.000/A273D740.JPG"
WELLINGTON = (-41.2865, 174.7762, 23.5)
_NOT_GPS = ("GPS", "latitude", "longitude")


def _ww500() -> bytes:
    return WW500.read_bytes()


def _app1(jpeg: bytes) -> tuple[int, int]:
    """``(start, end)`` of the first APP1 Exif segment."""
    i = 2
    while True:
        length = struct.unpack(">H", jpeg[i + 2 : i + 4])[0]
        if jpeg[i + 1] == 0xE1 and jpeg[i + 4 : i + 10] == b"Exif\x00\x00":
            return i, i + 2 + length
        i += 2 + length


def _gps_slots(jpeg: bytes) -> set[int]:
    """File positions of the GPS IFD's value fields and the values they point at (little-endian)."""
    start, _end = _app1(jpeg)
    base = start + 10
    ifd0 = struct.unpack("<I", jpeg[base + 4 : base + 8])[0]
    n = struct.unpack("<H", jpeg[base + ifd0 : base + ifd0 + 2])[0]
    gps = next(
        struct.unpack("<I", jpeg[base + ifd0 + 2 + 12 * k + 8 : base + ifd0 + 2 + 12 * k + 12])[0]
        for k in range(n)
        if struct.unpack("<H", jpeg[base + ifd0 + 2 + 12 * k : base + ifd0 + 4 + 12 * k])[0] == 0x8825
    )
    slots: set[int] = set()
    n = struct.unpack("<H", jpeg[base + gps : base + gps + 2])[0]
    for k in range(n):
        pos = base + gps + 2 + 12 * k
        _tag, type_id, count, value = struct.unpack("<HHII", jpeg[pos : pos + 12])
        size = {1: 1, 2: 1, 5: 8}[type_id] * count
        slots.update(range(pos + 8, pos + 12))
        if size > 4:
            slots.update(range(base + value, base + value + size))
    return slots


def _pixels(jpeg: bytes) -> bytes:
    with Image.open(io.BytesIO(jpeg)) as im:
        return im.convert("RGB").tobytes()


def _jpeg(exif=None) -> bytes:
    buf = io.BytesIO()
    im = Image.new("RGB", (16, 16), (40, 120, 60))
    if exif is None:
        im.save(buf, "JPEG")
    else:
        im.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


# ── On the WW500 frame ───────────────────────────────────────────────


def test_a_ww500_frame_takes_the_point_in_its_own_gps_slots():
    before = _ww500()
    after = write_gps(before, *WELLINGTON)

    assert len(after) == len(before)
    changed = {i for i, (a, b) in enumerate(zip(before, after)) if a != b}
    assert changed and changed <= _gps_slots(before)

    parsed = parse_exif_from_bytes(after)
    assert distance_m(parsed["latitude"], parsed["longitude"], WELLINGTON[0], WELLINGTON[1]) < 0.2
    assert parsed["GPS_Latitude_Reference"] == "S" and parsed["GPS_Longitude_Reference"] == "E"
    assert parsed["GPS_Altitude"] == pytest.approx(23.5)


def test_every_other_tag_of_the_ww500_frame_is_unchanged():
    before = parse_exif_from_bytes(_ww500())
    after = parse_exif_from_bytes(write_gps(_ww500(), *WELLINGTON))

    others = {k for k in before if not k.startswith(_NOT_GPS)}
    assert {"MakerNote", "UserComment", "Deployment_ID", "Custom_Data", "Model"} <= others
    assert {k: after.get(k) for k in others} == {k: before[k] for k in others}


def test_the_image_data_is_unchanged():
    before = _ww500()
    after = write_gps(before, *WELLINGTON)
    assert after[_app1(after)[1] :] == before[_app1(before)[1] :]
    assert _pixels(after) == _pixels(before)


def test_without_an_altitude_the_camera_altitude_stays():
    before = _ww500()
    after = write_gps(before, 51.5, -0.12)
    parsed = parse_exif_from_bytes(after)
    assert (parsed["latitude"], parsed["longitude"]) == (51.5, -0.12)
    assert parsed["GPS_Longitude_Reference"] == "W"
    assert parsed["GPS_Altitude"] == parse_exif_from_bytes(before)["GPS_Altitude"]


def test_below_sea_level_sets_the_altitude_reference():
    parsed = parse_exif_from_bytes(write_gps(_ww500(), -41.0, 175.0, -3.25))
    assert parsed["GPS_Altitude"] == pytest.approx(3.25)
    assert parsed["GPS_Altitude_Reference"] in ("01", "\x01", 1)


def test_seconds_that_round_up_carry_into_minutes():
    parsed = parse_exif_from_bytes(write_gps(_ww500(), 10.99999999, 20.0))
    assert parsed["GPS_Latitude"] == [11.0, 0.0, 0.0]


# ── When a photo is rewritten ────────────────────────────────────────


def test_a_photo_at_0_0_is_corrected_and_a_second_pass_leaves_it():
    corrected = corrected_photo(_ww500(), WELLINGTON)
    assert corrected is not None
    assert corrected_photo(corrected, WELLINGTON) is None


@pytest.mark.parametrize(
    ("exif", "expected"),
    [
        ({}, True),
        ({"latitude": 0.0, "longitude": 0.0}, True),
        ({"latitude": -41.2865, "longitude": 174.7762}, False),
        ({"latitude": -41.286505, "longitude": 174.7762}, False),  # about 0.6 m
        ({"latitude": -41.28655, "longitude": 174.7762}, True),  # about 5.6 m
        ({"latitude": "x", "longitude": 174.7762}, True),
    ],
)
def test_gps_needs_correction(exif, expected):
    assert gps_needs_correction(exif, -41.2865, 174.7762) is expected


def test_deployment_point_needs_gps_on_and_coordinates():
    dep = {"latitude": -41.2, "longitude": 174.7, "altitude": None}
    assert deployment_point(dep, {"record_gps_in_images": True}) == (-41.2, 174.7, None)
    assert deployment_point({**dep, "altitude": 12}, {"record_gps_in_images": True}) == (-41.2, 174.7, 12.0)
    assert deployment_point(dep, {"record_gps_in_images": False}) is None
    assert deployment_point(dep, {}) is None
    assert deployment_point(dep, None) is None
    assert deployment_point({"latitude": None, "longitude": 174.7}, {"record_gps_in_images": True}) is None
    assert deployment_point(None, {"record_gps_in_images": True}) is None


# ── Photos without a GPS slot ────────────────────────────────────────


def test_a_jpeg_without_exif_gets_an_app1_after_its_jfif_segment():
    before = _jpeg()
    after = write_gps(before, -41.0, 175.0, 10.0)
    assert after[2:4] == b"\xff\xe0" and after[2:4] == before[2:4]
    parsed = parse_exif_from_bytes(after)
    assert (parsed["latitude"], parsed["longitude"], parsed["GPS_Altitude"]) == (-41.0, 175.0, 10.0)
    assert _pixels(after) == _pixels(before)


def test_exif_without_gps_keeps_its_bytes_and_gains_a_gps_ifd():
    im = Image.new("RGB", (1, 1))
    exif = im.getexif()
    exif[0x010F], exif[0x0110] = "Maker", "Model"
    before = _jpeg(exif)
    after = write_gps(before, 10.5, 20.25)

    b_start, b_end = _app1(before)
    a_start, _a_end = _app1(after)
    old_tiff, new_tiff = before[b_start + 10 : b_end], after[a_start + 10 :]
    # Only the header's IFD0 offset changes inside the old block; the rest is appended.
    assert new_tiff[:4] == old_tiff[:4] and new_tiff[8 : len(old_tiff)] == old_tiff[8:]
    parsed = parse_exif_from_bytes(after)
    assert (parsed["Make"], parsed["Model"], parsed["latitude"], parsed["longitude"]) == ("Maker", "Model", 10.5, 20.25)
    with Image.open(io.BytesIO(after)) as im2:
        gps = im2.getexif().get_ifd(0x8825)
    assert gps[0] == b"\x02\x03\x00\x00" and gps[1] == "N"


def test_a_gps_ifd_without_altitude_slots_is_replaced_and_its_other_tags_kept():
    im = Image.new("RGB", (1, 1))
    exif = im.getexif()
    exif[0x010F] = "Maker"
    gps = exif.get_ifd(0x8825)
    gps.update({1: "N", 2: (1.0, 2.0, 3.0), 3: "E", 4: (4.0, 5.0, 6.0), 18: "WGS-84"})
    before = _jpeg(exif)
    after = write_gps(before, -41.0, 175.0, 5.0)

    parsed = parse_exif_from_bytes(after)
    assert (parsed["latitude"], parsed["longitude"], parsed["GPS_Altitude"], parsed["Make"]) == (-41.0, 175.0, 5.0, "Maker")
    with Image.open(io.BytesIO(after)) as im2:
        assert im2.getexif().get_ifd(0x8825)[18] == "WGS-84"


def test_a_big_endian_block():
    tiff = b"MM" + struct.pack(">HI", 42, 8) + struct.pack(">H", 1) + struct.pack(">HHII", 0x010F, 2, 6, 26) + struct.pack(">I", 0) + b"Maker\x00"
    payload = b"Exif\x00\x00" + tiff
    before = _jpeg()
    before = before[:2] + b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload + before[2:]
    parsed = parse_exif_from_bytes(write_gps(before, -12.5, -77.25, 100.0))
    assert (parsed["Make"], parsed["latitude"], parsed["longitude"], parsed["GPS_Altitude"]) == ("Maker", -12.5, -77.25, 100.0)


def test_refusals():
    with pytest.raises(ExifGpsError):
        write_gps(b"not a jpeg", 1.0, 2.0)
    im = Image.new("RGB", (1, 1))
    exif = im.getexif()
    exif[0x010E] = "x" * 65400  # ImageDescription: the APP1 segment is nearly full
    with pytest.raises(ExifGpsError, match="No room"):
        write_gps(_jpeg(exif), 1.0, 2.0)
    with pytest.raises(ExifGpsError):
        corrected_photo(b"not a jpeg", WELLINGTON)


# ── The upload job's step ────────────────────────────────────────────


async def test_the_upload_writes_the_point_and_keeps_the_camera_bytes(monkeypatch):
    from app.jobs import upload as upload_job

    events = AsyncMock()
    monkeypatch.setattr(upload_job, "emit_event", events)
    camera = _ww500()
    exif = parse_exif_from_bytes(camera)
    on = {"id": "p1", "name": "P", "record_gps_in_images": True}
    dep = {"id": "d1", "latitude": WELLINGTON[0], "longitude": WELLINGTON[1], "altitude": WELLINGTON[2]}
    files = [
        {"file_bytes": camera, "filename": "a.jpg", "deployment": dep, "project": on, "exif": exif},
        {"file_bytes": camera, "filename": "b.jpg", "deployment": dep, "project": {**on, "record_gps_in_images": False}, "exif": exif},
        {"file_bytes": camera, "filename": "c.jpg", "deployment": {**dep, "latitude": None}, "project": on, "exif": exif},
        {"file_bytes": b"\xff\xd8junk", "filename": "d.jpg", "deployment": dep, "project": on, "exif": None},
    ]

    await upload_job._write_gps("job-1", files)

    a, b, c, d = files
    assert a["camera_bytes"] == camera and a["file_bytes"] != camera
    assert parse_exif_from_bytes(a["file_bytes"])["latitude"] == WELLINGTON[0]
    assert a["exif"] == exif  # media.exif_metadata keeps the camera's values
    for untouched in (b, c, d):
        assert "camera_bytes" not in untouched
    assert b["file_bytes"] == camera and c["file_bytes"] == camera
    assert "1 image" in events.await_args.args[1].message and "1 could not" in events.await_args.args[1].message


async def test_the_upload_says_nothing_when_no_project_records_gps(monkeypatch):
    from app.jobs import upload as upload_job

    events = AsyncMock()
    monkeypatch.setattr(upload_job, "emit_event", events)
    files = [{"file_bytes": _ww500(), "deployment": {"id": "d1", "latitude": 1.0, "longitude": 2.0}, "project": None}]
    await upload_job._write_gps("job-1", files)
    events.assert_not_awaited()


async def test_the_archive_keys_a_corrected_photo_by_the_camera_bytes(monkeypatch):
    from app.config import settings
    from app.services import object_store
    from app.services.archive_names import compute_file_hash

    monkeypatch.setattr(settings, "S3_BUCKET", "ww-test-media")
    puts: dict[str, bytes] = {}

    class _Client:
        def head_object(self, Bucket, Key):  # noqa: N803 - boto3's keyword names
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

        def put_object(self, Bucket, Key, Body, ContentType):  # noqa: N803
            puts[Key] = Body
            return {}

    object_store.set_s3_client(_Client())
    try:
        camera = _ww500()
        corrected = write_gps(camera, *WELLINGTON)
        files = [{"file_bytes": corrected, "camera_bytes": camera, "filename": "a.jpg", "project": {"id": "p1"}, "deployment": {"id": "d1"}}]
        stats = await object_store.S3Archive().upload_analysis_images(files)
    finally:
        object_store.set_s3_client(None)

    key = f"originals/p1/d1/{compute_file_hash(camera, 'd1')}.jpg"
    assert puts == {key: corrected}
    assert stats["files"][0]["file_hash"] == compute_file_hash(camera, "d1")


def test_the_intake_context_carries_the_altitude_and_the_gps_setting():
    from app.domain.upload_intake import deployment_context

    row = {
        "id": "d1",
        "deployment_start": "2026-12-01T00:00:00+00:00",
        "latitude": -41.2,
        "longitude": 174.7,
        "altitude": 12.5,
        "projects": {"id": "p1", "name": "P", "record_gps_in_images": True},
    }
    ctx = deployment_context(row)
    assert ctx["deployment"]["altitude"] == 12.5 and ctx["deployment"]["date"] == "2026-12-01"
    assert ctx["project"] == {"id": "p1", "name": "P", "record_gps_in_images": True}
    assert deployment_context({**row, "projects": None})["project"] is None
