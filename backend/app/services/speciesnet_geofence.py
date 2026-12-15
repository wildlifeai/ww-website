# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Where a photo was taken, for SpeciesNet's geofence, and the New Zealand taxa it leaves out (#714).

SpeciesNet takes a country for each photo (ISO 3166-1 alpha-3) and rolls an answer that country
does not allow up to the first rank it does, so a New Zealand photo cannot come back as a
mongoose or an agouti. It never works the country out from coordinates: :func:`located_instances`
resolves it offline from the deployment's latitude and longitude with ``reverse_geocoder``, which
ships with SpeciesNet (requirements-ml.txt: the GPU and dev images, imported on first use), and
passes the coordinates too, from which SpeciesNet works out a US state.

The pinned release's geofence leaves out of ``NZL`` animals New Zealand has, most of them
introduced: on the rat challenge's Wellington frames it turned 551 brushtail possum answers into
their family and 689 rabbit and hare answers into their order. :func:`allow_in_country` adds
``NZL`` to the entries of :data:`NZ_PRESENT_TAXA` when the model loads
(``SpeciesNetService._get_model``).

The API sends each deployment's point only with ``FF_SPECIESNET_GEOFENCE_ENABLED`` on
(``domain/batch_lease._annotate_work``, ``domain/pipeline.SpeciesNetStep``): without a country the
geofence never applies, as before. No third-party import at module level: the lean API image
imports this module.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Optional, Sequence

import structlog

logger = structlog.get_logger()

# ISO 3166-1, alpha-2 to alpha-3: reverse_geocoder answers alpha-2, SpeciesNet reads alpha-3.
_ISO_3166 = """
AD AND AE ARE AF AFG AG ATG AI AIA AL ALB AM ARM AO AGO AQ ATA AR ARG AS ASM AT AUT AU AUS AW ABW
AX ALA AZ AZE BA BIH BB BRB BD BGD BE BEL BF BFA BG BGR BH BHR BI BDI BJ BEN BL BLM BM BMU BN BRN
BO BOL BQ BES BR BRA BS BHS BT BTN BV BVT BW BWA BY BLR BZ BLZ CA CAN CC CCK CD COD CF CAF CG COG
CH CHE CI CIV CK COK CL CHL CM CMR CN CHN CO COL CR CRI CU CUB CV CPV CW CUW CX CXR CY CYP CZ CZE
DE DEU DJ DJI DK DNK DM DMA DO DOM DZ DZA EC ECU EE EST EG EGY EH ESH ER ERI ES ESP ET ETH FI FIN
FJ FJI FK FLK FM FSM FO FRO FR FRA GA GAB GB GBR GD GRD GE GEO GF GUF GG GGY GH GHA GI GIB GL GRL
GM GMB GN GIN GP GLP GQ GNQ GR GRC GS SGS GT GTM GU GUM GW GNB GY GUY HK HKG HM HMD HN HND HR HRV
HT HTI HU HUN ID IDN IE IRL IL ISR IM IMN IN IND IO IOT IQ IRQ IR IRN IS ISL IT ITA JE JEY JM JAM
JO JOR JP JPN KE KEN KG KGZ KH KHM KI KIR KM COM KN KNA KP PRK KR KOR KW KWT KY CYM KZ KAZ LA LAO
LB LBN LC LCA LI LIE LK LKA LR LBR LS LSO LT LTU LU LUX LV LVA LY LBY MA MAR MC MCO MD MDA ME MNE
MF MAF MG MDG MH MHL MK MKD ML MLI MM MMR MN MNG MO MAC MP MNP MQ MTQ MR MRT MS MSR MT MLT MU MUS
MV MDV MW MWI MX MEX MY MYS MZ MOZ NA NAM NC NCL NE NER NF NFK NG NGA NI NIC NL NLD NO NOR NP NPL
NR NRU NU NIU NZ NZL OM OMN PA PAN PE PER PF PYF PG PNG PH PHL PK PAK PL POL PM SPM PN PCN PR PRI
PS PSE PT PRT PW PLW PY PRY QA QAT RE REU RO ROU RS SRB RU RUS RW RWA SA SAU SB SLB SC SYC SD SDN
SE SWE SG SGP SH SHN SI SVN SJ SJM SK SVK SL SLE SM SMR SN SEN SO SOM SR SUR SS SSD ST STP SV SLV
SX SXM SY SYR SZ SWZ TC TCA TD TCD TF ATF TG TGO TH THA TJ TJK TK TKL TL TLS TM TKM TN TUN TO TON
TR TUR TT TTO TV TUV TW TWN TZ TZA UA UKR UG UGA UM UMI US USA UY URY UZ UZB VA VAT VC VCT VE VEN
VG VGB VI VIR VN VNM VU VUT WF WLF WS WSM YE YEM YT MYT ZA ZAF ZM ZMB ZW ZWE
"""
_codes = _ISO_3166.split()
ALPHA3: dict[str, str] = dict(zip(_codes[0::2], _codes[1::2]))

# (family, genus, species) as SpeciesNet's labels spell them, "" for a rank a label leaves empty.
# The class and order are not compared: releases spell some orders differently (cetartiodactyla,
# artiodactyla). Taxa with a wild population in New Zealand that v4.0.1a's geofence leaves out of
# NZL, with the genus and family entries their answers roll up through. Checked against the
# release's geofence_release.json on 6 Dec 2026; a model bump needs the list checked again.
# The white-tailed deer is wild only on Stewart Island and at Lake Wakatipu, but SpeciesNet has no
# regions for New Zealand, so it is allowed for the whole country (decided 6 Dec 2026): on the rat
# challenge's Wellington frames that lets back 30 answers the geofence had turned away.
NZ_PRESENT_TAXA: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("phalangeridae", "trichosurus", "vulpecula"),  # common brushtail possum
        ("phalangeridae", "trichosurus", ""),
        ("macropodidae", "wallabia", "bicolor"),  # swamp wallaby, Kawau Island
        ("macropodidae", "wallabia", ""),
        ("macropodidae", "macropus", "rufogriseus"),  # red-necked (Bennett's) wallaby, South Canterbury
        ("macropodidae", "macropus", "eugenii"),  # tammar (dama) wallaby, Rotorua and Kawau Island
        ("macropodidae", "macropus", "parma"),  # parma wallaby, Kawau Island
        ("macropodidae", "petrogale", "penicillata"),  # brush-tailed rock wallaby, Kawau Island
        ("macropodidae", "petrogale", ""),
        ("leporidae", "", ""),  # rabbit and hare family
        ("leporidae", "oryctolagus", "cuniculus"),  # European rabbit
        ("leporidae", "oryctolagus", ""),
        ("leporidae", "lepus", "europaeus"),  # European hare
        ("leporidae", "lepus", ""),
        ("cervidae", "", ""),  # deer family
        ("cervidae", "cervus", "elaphus"),  # red deer
        ("cervidae", "cervus", "canadensis"),  # wapiti, Fiordland
        ("cervidae", "cervus", "nippon"),  # sika deer
        ("cervidae", "cervus", ""),
        ("cervidae", "dama", "dama"),  # fallow deer
        ("cervidae", "dama", ""),
        ("cervidae", "rusa", "unicolor"),  # sambar
        ("cervidae", "rusa", "timorensis"),  # rusa deer
        ("cervidae", "rusa", ""),
        ("cervidae", "odocoileus", "virginianus"),  # white-tailed deer, Stewart Island and Lake Wakatipu
        ("cervidae", "odocoileus", ""),
        ("bovidae", "rupicapra", "rupicapra"),  # chamois
        ("bovidae", "rupicapra", ""),
        ("muridae", "mus", "musculus"),  # house mouse
        ("muridae", "mus", ""),
        ("muridae", "rattus", "exulans"),  # Pacific rat, kiore
        ("mustelidae", "mustela", "erminea"),  # stoat
        ("mustelidae", "mustela", "nivalis"),  # weasel
        ("mustelidae", "mustela", "putorius"),  # western polecat, the release's nearest label to the ferret
        ("anatidae", "branta", "canadensis"),  # Canada goose
        ("anatidae", "branta", ""),
    }
)


def allow_in_country(geofence_map: dict, country: str = "NZL", taxa: frozenset[tuple[str, str, str]] = NZ_PRESENT_TAXA) -> list[str]:
    """Allow ``country`` for the geofence entries of ``taxa``, in place; returns the keys changed.

    An entry with an ``allow`` list gets ``country`` with no regions (the whole country), and a
    ``block`` on ``country`` is removed. Keys are SpeciesNet's ``class;order;family;genus;species``.
    """
    changed: list[str] = []
    for key, rules in geofence_map.items():
        ranks = key.split(";")
        if len(ranks) != 5 or (ranks[2], ranks[3], ranks[4]) not in taxa or not isinstance(rules, dict):
            continue
        allow, block = rules.get("allow"), rules.get("block")
        hit = False
        if allow and allow.get(country) != []:
            allow[country] = []
            hit = True
        if block and country in block:
            del block[country]
            hit = True
        if hit:
            changed.append(key)
    return changed


# ── a photo's country ────────────────────────────────────────────────


def alpha3(alpha2: Optional[str]) -> Optional[str]:
    """``"NZ"`` to ``"NZL"``; None for a code ISO 3166-1 does not have (GeoNames' ``XK``)."""
    return ALPHA3.get((alpha2 or "").upper())


def valid_point(latitude: Any, longitude: Any) -> Optional[tuple[float, float]]:
    """A deployment's coordinates as a point, or None when they are missing, out of range or 0, 0
    (a placeholder, not a place a camera stands)."""
    try:
        lat, lon = float(latitude), float(longitude)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)) or abs(lat) > 90 or abs(lon) > 180 or (lat == 0 and lon == 0):
        return None
    return (lat, lon)


def _reverse_geocode(points: list[tuple[float, float]]) -> list[dict]:
    """Nearest populated place of each point, offline. In one process: the API, a Lambda function
    and the GPU job must not fork for it."""
    import reverse_geocoder  # ships with speciesnet (requirements-ml.txt)

    return list(reverse_geocoder.search(points, mode=1, verbose=False))


def country_codes(points: Iterable[tuple[float, float]]) -> dict[tuple[float, float], Optional[str]]:
    """Each distinct point's country, alpha-3, or None where it has no ISO code."""
    unique = list(dict.fromkeys(points))
    if not unique:
        return {}
    return {p: alpha3(found.get("cc")) for p, found in zip(unique, _reverse_geocode(unique))}


def located_instances(image_paths: Sequence[str], locations: Sequence[Optional[Sequence[float]]]) -> list[dict]:
    """SpeciesNet's instances for ``image_paths``: each with its point's ``latitude``, ``longitude``
    and ``country`` where ``locations`` (one per path, or None) gives a valid one, else the path alone."""
    points = [valid_point(*loc) if loc is not None and len(loc) == 2 else None for loc in locations]
    codes = country_codes(p for p in points if p is not None)
    instances: list[dict] = []
    for path, point in zip(image_paths, points):
        instance: dict[str, Any] = {"filepath": path}
        if point is not None:
            instance.update(latitude=point[0], longitude=point[1])
            if codes.get(point):
                instance["country"] = codes[point]
        instances.append(instance)
    logger.info(
        "speciesnet_located",
        photos=len(instances),
        with_country=sum(1 for i in instances if "country" in i),
        countries=sorted({c for c in codes.values() if c}),
    )
    return instances


# ── the deployments' points ──────────────────────────────────────────


def deployment_locations(svc: Any, deployment_ids: Iterable[Optional[str]]) -> dict[str, list[float]]:
    """``{deployment_id: [latitude, longitude]}`` for the deployments with a valid point (blocking)."""
    ids = sorted({str(d) for d in deployment_ids if d})
    if not ids:
        return {}
    rows = svc.table("deployments").select("id,latitude,longitude").in_("id", ids).execute().data or []
    out: dict[str, list[float]] = {}
    for row in rows:
        point = valid_point(row.get("latitude"), row.get("longitude"))
        if point is not None:
            out[str(row["id"])] = [point[0], point[1]]
    return out
