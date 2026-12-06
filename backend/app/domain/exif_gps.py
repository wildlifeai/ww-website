# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Write a deployment's location into a photo's EXIF GPS (#582).

A WW500 writes the position the app gave it at Start Monitoring into every photo, wrong when that
fix was. For a project with ``record_gps_in_images`` on, a photo whose GPS is missing, 0,0, or more
than :data:`TOLERANCE_M` from its deployment's point gets the deployment's latitude, longitude and,
when set, altitude: at upload, before the original is archived (``jobs/upload.py``), and again for
the originals already in S3 when the deployment's location is corrected.

Only the GPS values change. :func:`write_gps` edits the TIFF block inside the APP1 segment and
nothing else: when the photo's GPS IFD has a slot for each value, as a WW500's does, it overwrites
those slots and the file keeps its length; otherwise it appends a new GPS IFD to the block and
points IFD0 at it, moving no byte that is there already, so offsets into the block, MakerNote's
included, stay valid. A JPEG with no EXIF, such as a BMP frame converted at upload, gets an APP1
segment holding only the GPS.
"""

from __future__ import annotations

import math
import struct
from typing import Any, Mapping, Optional

from app.domain.exif import parse_exif_from_bytes

# A photo's GPS within this distance of the deployment's point is left as it is.
TOLERANCE_M = 1.0

_SOI = b"\xff\xd8"
_EXIF_HEADER = b"Exif\x00\x00"
# An APP1 segment's length field counts itself, so its payload is at most 65,533 bytes.
_MAX_APP1_PAYLOAD = 65533

_GPS_POINTER = 0x8825
_GPS_VERSION, _LAT_REF, _LAT, _LON_REF, _LON, _ALT_REF, _ALT = 0, 1, 2, 3, 4, 5, 6
_BYTE, _ASCII, _LONG, _RATIONAL = 1, 2, 4, 5
_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
# Seconds of arc are written in units of 1/10,000: about 3 mm.
_SECONDS_DENOMINATOR = 10_000
_ALTITUDE_DENOMINATOR = 100
_EARTH_RADIUS_M = 6_371_008.8


class ExifGpsError(ValueError):
    """The photo cannot take the GPS: not a JPEG, a broken EXIF block, or no room in APP1."""


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """The great-circle distance between two points, in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def gps_needs_correction(exif: Mapping[str, Any], latitude: float, longitude: float) -> bool:
    """True when the parsed EXIF has no GPS, 0,0, or a point more than :data:`TOLERANCE_M` away."""
    lat, lon = exif.get("latitude"), exif.get("longitude")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return True
    if lat == 0 and lon == 0:
        return True
    return distance_m(lat, lon, latitude, longitude) > TOLERANCE_M


def deployment_point(deployment: Optional[Mapping[str, Any]], project: Optional[Mapping[str, Any]]) -> Optional[tuple[float, float, Optional[float]]]:
    """``(latitude, longitude, altitude)`` to write for this deployment, or None when nothing is written:
    the project records no GPS in its images, or the deployment has no coordinates."""
    if not project or not project.get("record_gps_in_images") or not deployment:
        return None
    lat, lon = deployment.get("latitude"), deployment.get("longitude")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return None
    alt = deployment.get("altitude")
    return float(lat), float(lon), float(alt) if isinstance(alt, (int, float)) else None


def corrected_photo(jpeg: bytes, point: tuple[float, float, Optional[float]]) -> Optional[bytes]:
    """The photo with ``point`` in its GPS, or None when its GPS is already within the tolerance.

    Raises :class:`ExifGpsError` when it needs the point and cannot take it.
    """
    parsed = parse_exif_from_bytes(jpeg)
    if "error" in parsed:
        raise ExifGpsError(parsed["error"])
    lat, lon, alt = point
    if not gps_needs_correction(parsed, lat, lon):
        return None
    return write_gps(jpeg, lat, lon, alt)


# ── Writing ──────────────────────────────────────────────────────────


def _dms(value: float) -> list[tuple[int, int]]:
    """Degrees, minutes and seconds of ``abs(value)`` as EXIF rationals."""
    v = abs(value)
    degrees = int(v)
    minutes_f = (v - degrees) * 60
    minutes = int(minutes_f)
    seconds = round((minutes_f - minutes) * 60 * _SECONDS_DENOMINATOR)
    if seconds >= 60 * _SECONDS_DENOMINATOR:
        seconds -= 60 * _SECONDS_DENOMINATOR
        minutes += 1
    if minutes >= 60:
        minutes -= 60
        degrees += 1
    return [(degrees, 1), (minutes, 1), (seconds, _SECONDS_DENOMINATOR)]


def _gps_values(lat: float, lon: float, alt: Optional[float]) -> dict[int, tuple[int, Any]]:
    """Tag to ``(type, value)``, packed by :func:`_pack` in the file's byte order."""
    values: dict[int, tuple[int, Any]] = {
        _LAT_REF: (_ASCII, b"S\x00" if lat < 0 else b"N\x00"),
        _LAT: (_RATIONAL, _dms(lat)),
        _LON_REF: (_ASCII, b"W\x00" if lon < 0 else b"E\x00"),
        _LON: (_RATIONAL, _dms(lon)),
    }
    if alt is not None:
        values[_ALT_REF] = (_BYTE, bytes([1 if alt < 0 else 0]))
        values[_ALT] = (_RATIONAL, [(round(abs(alt) * _ALTITUDE_DENOMINATOR), _ALTITUDE_DENOMINATOR)])
    return values


def _pack(endian: str, type_id: int, value: Any) -> tuple[int, bytes]:
    """``(count, bytes)`` of one value."""
    if type_id == _RATIONAL:
        return len(value), b"".join(struct.pack(endian + "II", n, d) for n, d in value)
    return len(value), bytes(value)


def write_gps(jpeg: bytes, latitude: float, longitude: float, altitude: Optional[float] = None) -> bytes:
    """``jpeg`` with ``latitude``, ``longitude`` and, when given, ``altitude`` in its GPS IFD.

    Every other byte of the file stays as it is: the image data, the other segments, and every other
    tag's value. Raises :class:`ExifGpsError` when it cannot.
    """
    if len(jpeg) < 4 or jpeg[:2] != _SOI:
        raise ExifGpsError("Not a JPEG")
    found = _find_exif(jpeg)
    if found is None:
        tiff = _new_tiff(latitude, longitude, altitude)
        at = _insert_at(jpeg)
        return jpeg[:at] + _app1(tiff) + jpeg[at:]
    start, end = found
    tiff = _set_gps(bytearray(jpeg[start + 10 : end]), latitude, longitude, altitude)
    return jpeg[:start] + _app1(bytes(tiff)) + jpeg[end:]


def _segments(jpeg: bytes):
    """``(marker, start, end)`` of each segment before the image data."""
    i = 2
    while i + 4 <= len(jpeg):
        if jpeg[i] != 0xFF:
            raise ExifGpsError("Broken JPEG segment")
        marker = jpeg[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker == 0xDA:  # start of scan: the image data follows
            return
        length = struct.unpack(">H", jpeg[i + 2 : i + 4])[0]
        end = i + 2 + length
        if length < 2 or end > len(jpeg):
            raise ExifGpsError("Broken JPEG segment")
        yield marker, i, end
        i = end


def _find_exif(jpeg: bytes) -> Optional[tuple[int, int]]:
    """``(start, end)`` of the first APP1 Exif segment, the one :func:`parse_exif_from_bytes` reads."""
    for marker, start, end in _segments(jpeg):
        if marker == 0xE1 and jpeg[start + 4 : start + 10] == _EXIF_HEADER:
            return start, end
    return None


def _insert_at(jpeg: bytes) -> int:
    """Where a new APP1 goes: after a leading JFIF APP0, else right after SOI."""
    for marker, _start, end in _segments(jpeg):
        return end if marker == 0xE0 else 2
    return 2


def _app1(tiff: bytes) -> bytes:
    payload = _EXIF_HEADER + tiff
    if len(payload) > _MAX_APP1_PAYLOAD:
        raise ExifGpsError("No room for the GPS in the EXIF segment")
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def _endian(tiff: bytes | bytearray) -> str:
    if len(tiff) < 8:
        raise ExifGpsError("Broken TIFF header")
    order = bytes(tiff[:2])
    if order == b"II":
        endian = "<"
    elif order == b"MM":
        endian = ">"
    else:
        raise ExifGpsError("Broken TIFF header")
    if struct.unpack(endian + "H", tiff[2:4])[0] != 42:
        raise ExifGpsError("Broken TIFF header")
    return endian


def _read_ifd(tiff: bytes | bytearray, endian: str, offset: int) -> tuple[list[tuple[int, int, int, int, bytes]], int]:
    """``([(entry position, tag, type, count, raw value field)], next IFD offset)``."""
    if offset < 8 or offset + 2 > len(tiff):
        raise ExifGpsError("IFD outside the EXIF block")
    n = struct.unpack(endian + "H", tiff[offset : offset + 2])[0]
    end = offset + 2 + 12 * n
    if end + 4 > len(tiff):
        raise ExifGpsError("IFD outside the EXIF block")
    entries = []
    for k in range(n):
        pos = offset + 2 + 12 * k
        tag, type_id, count = struct.unpack(endian + "HHI", tiff[pos : pos + 8])
        entries.append((pos, tag, type_id, count, bytes(tiff[pos + 8 : pos + 12])))
    return entries, struct.unpack(endian + "I", tiff[end : end + 4])[0]


def _set_gps(tiff: bytearray, lat: float, lon: float, alt: Optional[float]) -> bytearray:
    endian = _endian(tiff)
    ifd0_offset = struct.unpack(endian + "I", tiff[4:8])[0]
    ifd0, ifd0_next = _read_ifd(tiff, endian, ifd0_offset)
    pointer = next((e for e in ifd0 if e[1] == _GPS_POINTER), None)
    gps: list[tuple[int, int, int, int, bytes]] = []
    if pointer is not None:
        gps, _ = _read_ifd(tiff, endian, struct.unpack(endian + "I", pointer[4])[0])
    values = _gps_values(lat, lon, alt)
    if _write_in_place(tiff, endian, gps, values):
        return tiff

    # Append a GPS IFD: the old one's other tags as they are (their values stay where they are),
    # the new values, and the version when there was no GPS IFD before.
    keep = [e for e in gps if e[1] not in values]
    new_entries: list[tuple[int, int, int, bytes]] = [(tag, type_id, count, raw) for _pos, tag, type_id, count, raw in keep]
    if not gps:
        new_entries.append((_GPS_VERSION, _BYTE, 4, bytes([2, 3, 0, 0])))
    gps_offset = _align(len(tiff))
    data_offset = gps_offset + 2 + 12 * (len(new_entries) + len(values)) + 4
    data = bytearray()
    for tag, (type_id, value) in values.items():
        count, raw = _pack(endian, type_id, value)
        if len(raw) <= 4:
            new_entries.append((tag, type_id, count, raw.ljust(4, b"\x00")))
        else:
            new_entries.append((tag, type_id, count, struct.pack(endian + "I", data_offset + len(data))))
            data += raw
            if len(data) % 2:
                data += b"\x00"
    tiff.extend(b"\x00" * (gps_offset - len(tiff)))
    tiff += _ifd_bytes(endian, new_entries, 0) + data

    if pointer is not None:
        pos = pointer[0]
        tiff[pos + 2 : pos + 8] = struct.pack(endian + "HI", _LONG, 1)
        tiff[pos + 8 : pos + 12] = struct.pack(endian + "I", gps_offset)
        return tiff
    # No pointer in IFD0: write IFD0 again at the end with one, and point the header at it.
    ifd0_entries = [(tag, type_id, count, raw) for _pos, tag, type_id, count, raw in ifd0]
    ifd0_entries.append((_GPS_POINTER, _LONG, 1, struct.pack(endian + "I", gps_offset)))
    new_ifd0 = _align(len(tiff))
    tiff.extend(b"\x00" * (new_ifd0 - len(tiff)))
    tiff += _ifd_bytes(endian, ifd0_entries, ifd0_next)
    tiff[4:8] = struct.pack(endian + "I", new_ifd0)
    return tiff


def _write_in_place(tiff: bytearray, endian: str, gps: list[tuple[int, int, int, int, bytes]], values: dict[int, Any]) -> bool:
    """Overwrite the GPS IFD's own slots when it has one of the right size for every value."""
    by_tag = {e[1]: e for e in gps}
    writes: list[tuple[int, bytes]] = []
    for tag, (type_id, value) in values.items():
        entry = by_tag.get(tag)
        count, raw = _pack(endian, type_id, value)
        if entry is None or entry[2] != type_id or entry[3] != count:
            return False
        pos = entry[0]
        if len(raw) <= 4:
            writes.append((pos + 8, raw.ljust(4, b"\x00")))
        else:
            at = struct.unpack(endian + "I", entry[4])[0]
            if at < 8 or at + len(raw) > len(tiff):
                return False
            writes.append((at, raw))
    for at, raw in writes:
        tiff[at : at + len(raw)] = raw
    return True


def _ifd_bytes(endian: str, entries: list[tuple[int, int, int, bytes]], next_offset: int) -> bytes:
    out = struct.pack(endian + "H", len(entries))
    for tag, type_id, count, raw in sorted(entries, key=lambda e: e[0]):
        out += struct.pack(endian + "HHI", tag, type_id, count) + raw
    return out + struct.pack(endian + "I", next_offset)


def _align(n: int) -> int:
    return n + (n % 2)


def _new_tiff(lat: float, lon: float, alt: Optional[float]) -> bytes:
    """A little-endian TIFF block with an IFD0 that holds only the pointer to a GPS IFD."""
    tiff = bytearray(b"II" + struct.pack("<HI", 42, 8))
    tiff += _ifd_bytes("<", [], 0)
    return bytes(_set_gps(tiff, lat, lon, alt))
