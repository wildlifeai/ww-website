"""SpeciesNet's geofence (#714): a country per photo from its deployment, New Zealand's taxa allowed."""

import sys
import types
from unittest.mock import MagicMock

import pytest

from app.services import speciesnet_geofence as geo
from app.services.speciesnet_service import SpeciesNetService

POSSUM = "mammalia;diprotodontia;phalangeridae;trichosurus;vulpecula"
RABBIT_FAMILY = "mammalia;lagomorpha;leporidae;;"
FALLOW = "mammalia;cetartiodactyla;cervidae;dama;dama"
RUSA = "mammalia;artiodactyla;cervidae;rusa;timorensis"
MONGOOSE = "mammalia;carnivora;herpestidae;bdeogale;crassicauda"
COTTONTAIL = "mammalia;lagomorpha;leporidae;sylvilagus;floridanus"
WHITE_TAILED = "mammalia;cetartiodactyla;cervidae;odocoileus;virginianus"
CAT = "mammalia;carnivora;felidae;felis;catus"


def _release() -> dict:
    """Entries shaped as v4.0.1a's geofence_release.json has them."""
    return {
        POSSUM: {"allow": {"AUS": []}},
        RABBIT_FAMILY: {"allow": {"GBR": [], "USA": []}},
        FALLOW: {"allow": {"GBR": [], "IRL": []}},
        RUSA: {"allow": {"IDN": [], "AUS": []}},
        MONGOOSE: {"allow": {"KEN": [], "TZA": []}},
        COTTONTAIL: {"allow": {"USA": [], "CAN": []}},
        WHITE_TAILED: {"allow": {"USA": [], "CAN": []}},
        CAT: {"allow": {"NZL": [], "AUS": []}},
        "mammalia;rodentia;muridae;rattus;exulans": {"allow": {"NZL": ["AUK"]}},
        "mammalia;rodentia;muridae;mus;musculus": {"block": {"NZL": []}, "allow": {}},
    }


def _fenced_in_nzl(rules: dict) -> bool:
    """SpeciesNet's own rule (``geofence_utils.should_geofence_animal_classification``) for NZL, no region."""
    allow, block = rules.get("allow"), rules.get("block")
    return bool((allow and "NZL" not in allow) or (block and "NZL" in block and not block["NZL"]))


# ── the taxa ─────────────────────────────────────────────────────────


def test_new_zealands_taxa_are_allowed_and_the_rest_stay_fenced():
    release = _release()
    changed = geo.allow_in_country(release)

    assert set(changed) == {
        POSSUM,
        RABBIT_FAMILY,
        FALLOW,
        RUSA,
        WHITE_TAILED,
        "mammalia;rodentia;muridae;rattus;exulans",
        "mammalia;rodentia;muridae;mus;musculus",
    }
    for key in (POSSUM, RABBIT_FAMILY, FALLOW, RUSA, WHITE_TAILED, CAT):
        assert not _fenced_in_nzl(release[key]), key
    for key in (MONGOOSE, COTTONTAIL):
        assert _fenced_in_nzl(release[key]), key
    assert release[POSSUM]["allow"] == {"AUS": [], "NZL": []}
    assert release["mammalia;rodentia;muridae;rattus;exulans"]["allow"]["NZL"] == []
    assert "NZL" not in release["mammalia;rodentia;muridae;mus;musculus"]["block"]
    assert geo.allow_in_country(release) == []


def test_the_taxa_are_lowercase_family_genus_species():
    assert all(len(t) == 3 and all(r == r.lower() for r in t) for t in geo.NZ_PRESENT_TAXA)
    assert ("phalangeridae", "trichosurus", "vulpecula") in geo.NZ_PRESENT_TAXA
    assert ("cervidae", "odocoileus", "virginianus") in geo.NZ_PRESENT_TAXA
    assert ("cervidae", "odocoileus", "hemionus") not in geo.NZ_PRESENT_TAXA


def test_speciesnets_own_rule_agrees_where_the_package_is_installed():
    """Runs in the dev and GPU images (requirements-ml.txt); CI has no speciesnet and skips it."""
    geofence_utils = pytest.importorskip("speciesnet.geofence_utils")
    release = _release()
    geo.allow_in_country(release)

    def fenced(key: str) -> bool:
        label = f"00000000-0000-0000-0000-000000000000;{key};common name"
        return geofence_utils.should_geofence_animal_classification(label, "NZL", None, release, True)

    assert not fenced(POSSUM) and not fenced(FALLOW) and not fenced(RABBIT_FAMILY) and not fenced(WHITE_TAILED)
    assert fenced(MONGOOSE) and fenced(COTTONTAIL)


# ── the country ──────────────────────────────────────────────────────


def test_alpha3_covers_iso_3166():
    assert len(geo.ALPHA3) == 249 and len(set(geo.ALPHA3.values())) == 249
    assert (geo.alpha3("NZ"), geo.alpha3("au"), geo.alpha3("US"), geo.alpha3("XK"), geo.alpha3(None)) == ("NZL", "AUS", "USA", None, None)


@pytest.mark.parametrize(
    ("lat", "lon", "point"),
    [
        (-41.29, 174.78, (-41.29, 174.78)),
        ("-41.29", "174.78", (-41.29, 174.78)),
        (None, 174.78, None),
        (0, 0, None),
        (-95, 10, None),
        (10, 190, None),
        (float("nan"), 10, None),
    ],
)
def test_a_point_is_kept_only_when_valid(lat, lon, point):
    assert geo.valid_point(lat, lon) == point


def test_located_instances_give_each_photo_its_country(monkeypatch):
    asked = []

    def search(points):
        asked.append(points)
        return [{"cc": {(-41.29, 174.78): "NZ", (51.5, -0.12): "GB"}.get(p, "XK")} for p in points]

    monkeypatch.setattr(geo, "_reverse_geocode", search)
    instances = geo.located_instances(
        ["a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg"],
        [[-41.29, 174.78], [-41.29, 174.78], None, [51.5, -0.12], [42.6, 20.9]],
    )

    assert asked == [[(-41.29, 174.78), (51.5, -0.12), (42.6, 20.9)]]
    assert instances == [
        {"filepath": "a.jpg", "latitude": -41.29, "longitude": 174.78, "country": "NZL"},
        {"filepath": "b.jpg", "latitude": -41.29, "longitude": 174.78, "country": "NZL"},
        {"filepath": "c.jpg"},
        {"filepath": "d.jpg", "latitude": 51.5, "longitude": -0.12, "country": "GBR"},
        {"filepath": "e.jpg", "latitude": 42.6, "longitude": 20.9},
    ]


def test_deployment_locations_keep_the_valid_points():
    svc = MagicMock()
    query = svc.table.return_value.select.return_value.in_.return_value
    query.execute.return_value.data = [
        {"id": "d1", "latitude": -41.29, "longitude": 174.78},
        {"id": "d2", "latitude": None, "longitude": None},
        {"id": "d3", "latitude": 0, "longitude": 0},
    ]

    assert geo.deployment_locations(svc, ["d2", "d1", None, "d3", "d1"]) == {"d1": [-41.29, 174.78]}
    svc.table.assert_called_once_with("deployments")
    svc.table.return_value.select.return_value.in_.assert_called_once_with("id", ["d1", "d2", "d3"])
    assert geo.deployment_locations(svc, []) == {}


# ── the service ──────────────────────────────────────────────────────


class FakeModel:
    def __init__(self):
        self.calls: list[dict] = []
        self.ensemble = types.SimpleNamespace(geofence_map=_release())

    def predict(self, **kwargs):
        self.calls.append(kwargs)
        paths = [i["filepath"] for i in kwargs["instances_dict"]["instances"]] if "instances_dict" in kwargs else kwargs["filepaths"]
        return {"predictions": [{"filepath": p, "detections": []} for p in paths]}


async def test_predict_passes_each_photos_country(monkeypatch):
    monkeypatch.setattr(geo, "_reverse_geocode", lambda points: [{"cc": "NZ"} for _ in points])
    service, model = SpeciesNetService(), FakeModel()
    service._model = model

    out = await service.predict(["/t/m1.jpg", "/t/m2.jpg"], locations=[[-41.29, 174.78], None])

    assert [p.filepath for p in out] == ["/t/m1.jpg", "/t/m2.jpg"]
    (call,) = model.calls
    assert call["instances_dict"]["instances"] == [
        {"filepath": "/t/m1.jpg", "latitude": -41.29, "longitude": 174.78, "country": "NZL"},
        {"filepath": "/t/m2.jpg"},
    ]
    assert call["progress_bars"] is False and "filepaths" not in call


async def test_predict_without_a_point_runs_as_before():
    service, model = SpeciesNetService(), FakeModel()
    service._model = model

    await service.predict(["/t/m1.jpg"], locations=[None])
    await service.predict(["/t/m2.jpg"])

    assert [c.get("filepaths") for c in model.calls] == [["/t/m1.jpg"], ["/t/m2.jpg"]]


def test_loading_the_model_allows_new_zealands_taxa(monkeypatch):
    built: list[FakeModel] = []

    def make(name):
        built.append(FakeModel())
        return built[-1]

    monkeypatch.setitem(sys.modules, "speciesnet", types.SimpleNamespace(SpeciesNet=make))
    service = SpeciesNetService()
    service.load()

    assert not _fenced_in_nzl(built[0].ensemble.geofence_map[POSSUM])
    assert _fenced_in_nzl(built[0].ensemble.geofence_map[MONGOOSE])


def test_a_model_without_the_geofence_map_loads_and_says_so(monkeypatch):
    from structlog.testing import capture_logs

    model = types.SimpleNamespace(ensemble=types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "speciesnet", types.SimpleNamespace(SpeciesNet=lambda name: model))
    service = SpeciesNetService()
    with capture_logs() as logs:
        service.load()

    assert service._model is model
    assert [e["event"] for e in logs if e["log_level"] == "warning"] == ["speciesnet_geofence_not_amended"]


# ── where the points come from ───────────────────────────────────────


@pytest.fixture
def step_env(monkeypatch):
    from app.domain import media_resolver, pipeline
    from app.services import media_evidence, speciesnet_service
    from app.services.speciesnet_service import ImagePrediction

    monkeypatch.setattr(pipeline, "create_service_client", lambda: MagicMock())
    monkeypatch.setattr(pipeline, "delete_superseded_ai_observations", lambda *a: None)
    monkeypatch.setattr(media_evidence, "write_signals", lambda _svc, rows, _dep: len(rows))

    async def resolve(url, size="full", media=None):
        return b"jpeg", "image/jpeg"

    monkeypatch.setattr(media_resolver, "resolve_media", resolve)
    asked: list[list[str]] = []
    monkeypatch.setattr(geo, "deployment_locations", lambda svc, ids: asked.append(list(ids)) or {"dep": [-41.29, 174.78]})
    seen: list = []

    class Service:
        async def predict(self, paths, locations=None):
            seen.append(locations)
            return [ImagePrediction(p, [], None, None, None) for p in paths]

    monkeypatch.setattr(speciesnet_service, "get_speciesnet_service", lambda: Service())
    media = [{"id": i, "deployment_id": "dep", "file_path": f"p/{i}.jpg"} for i in ("m1", "m2")]
    return types.SimpleNamespace(run=lambda: pipeline.SpeciesNetStep().run(media, "dep", {"confidence_threshold": 0.2}), seen=seen, asked=asked)


async def test_the_step_gives_speciesnet_the_deployments_point_with_the_flag_on(step_env, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "FF_SPECIESNET_GEOFENCE_ENABLED", True)
    await step_env.run()
    assert step_env.seen == [[[-41.29, 174.78], [-41.29, 174.78]]] and step_env.asked == [["dep"]]


async def test_the_step_sends_no_point_with_the_flag_off_or_at_ingest(step_env, monkeypatch):
    from app.config import settings
    from app.services import inference_cache

    monkeypatch.setattr(settings, "FF_SPECIESNET_GEOFENCE_ENABLED", False)
    await step_env.run()
    monkeypatch.setattr(settings, "FF_SPECIESNET_GEOFENCE_ENABLED", True)
    monkeypatch.setattr(inference_cache, "active", lambda: object())
    await step_env.run()
    assert step_env.seen == [None, None] and step_env.asked == []
