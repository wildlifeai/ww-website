# Copyright (c) 2026
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reading the community taxon from the public iNaturalist API (#123).

``GET /v1/observations`` has no ``community_taxon`` object: it gives ``community_taxon_id`` beside
the observation's own ``taxon`` and its ``identifications``. The answers below keep the shape of a
real v1 result (fields trimmed); no test calls iNaturalist.
"""

from __future__ import annotations

import httpx
import pytest

from app.domain.inaturalist import INatDomainError, batch_poll_observations, community_taxon_of

_RealClient = httpx.AsyncClient


def _taxon(taxon_id: int, name: str, rank: str = "species") -> dict:
    return {"id": taxon_id, "name": name, "rank": rank, "preferred_common_name": None}


def _ident(taxon_id: int, name: str, *, current: bool = True, rank: str = "species") -> dict:
    return {"taxon": _taxon(taxon_id, name, rank), "current": current, "category": "supporting"}


def _obs(obs_id: int, quality: str, community_id: int | None, taxon: dict, idents: list[dict]) -> dict:
    return {
        "id": obs_id,
        "quality_grade": quality,
        "community_taxon_id": community_id,
        "taxon": taxon,
        "identifications": idents,
        "identifications_count": len(idents),
        "species_guess": taxon["name"],
        "uri": f"https://www.inaturalist.org/observations/{obs_id}",
    }


RATTUS_RATTUS = _taxon(42, "Rattus rattus")
RATTUS_NORVEGICUS = _taxon(43, "Rattus norvegicus")


class TestCommunityTaxonOf:
    def test_research_grade_names_the_community_taxon_from_the_observation_taxon(self):
        obs = _obs(1, "research", 42, RATTUS_RATTUS, [_ident(42, "Rattus rattus"), _ident(42, "Rattus rattus")])
        assert community_taxon_of(obs) == (42, "Rattus rattus")

    def test_no_community_taxon_yet(self):
        obs = _obs(1, "needs_id", None, RATTUS_RATTUS, [_ident(42, "Rattus rattus")])
        assert community_taxon_of(obs) == (None, None)

    def test_casual_with_no_identification(self):
        obs = _obs(1, "casual", None, RATTUS_RATTUS, [])
        assert community_taxon_of(obs) == (None, None)

    def test_a_current_identification_names_it_when_the_observation_taxon_is_another(self):
        """The observer can opt out of the community taxon, so ``taxon`` stays theirs."""
        obs = _obs(1, "research", 43, RATTUS_RATTUS, [_ident(42, "Rattus rattus"), _ident(43, "Rattus norvegicus")])
        assert community_taxon_of(obs) == (43, "Rattus norvegicus")

    def test_a_withdrawn_identification_does_not_name_it(self):
        obs = _obs(1, "research", 43, RATTUS_RATTUS, [_ident(43, "Rattus norvegicus", current=False)])
        assert community_taxon_of(obs) == (43, None)

    def test_a_community_taxon_no_one_proposed_is_left_unnamed(self):
        """Two species IDs that disagree settle on their genus, which no identification names."""
        obs = _obs(1, "needs_id", 44, RATTUS_RATTUS, [_ident(42, "Rattus rattus"), _ident(43, "Rattus norvegicus")])
        assert community_taxon_of(obs) == (44, None)


def _serve(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _RealClient(transport=httpx.MockTransport(record), **kw))
    return seen


def _observations(results: list[dict]) -> httpx.Response:
    return httpx.Response(200, json={"total_results": len(results), "page": 1, "per_page": 200, "results": results})


async def test_poll_reads_the_documented_fields_with_one_request_and_no_token(monkeypatch):
    research = _obs(101, "research", 42, RATTUS_RATTUS, [_ident(42, "Rattus rattus"), _ident(42, "Rattus rattus")])
    needs_id = _obs(102, "needs_id", None, RATTUS_NORVEGICUS, [_ident(43, "Rattus norvegicus")])
    seen = _serve(monkeypatch, lambda _request: _observations([research, needs_id]))

    polled = await batch_poll_observations([101, 102])

    assert [r.url.path for r in seen] == ["/v1/observations"]
    assert seen[0].url.params["id"] == "101,102" and seen[0].url.params["per_page"] == "200"
    assert "authorization" not in seen[0].headers
    assert polled == [
        {
            "id": 101,
            "quality_grade": "research",
            "community_taxon_id": 42,
            "community_taxon": "Rattus rattus",
            "species_guess": "Rattus rattus",
            "identifications_count": 2,
            "uri": "https://www.inaturalist.org/observations/101",
        },
        {
            "id": 102,
            "quality_grade": "needs_id",
            "community_taxon_id": None,
            "community_taxon": None,
            "species_guess": "Rattus norvegicus",
            "identifications_count": 1,
            "uri": "https://www.inaturalist.org/observations/102",
        },
    ]


async def test_poll_asks_v1_taxa_for_a_community_taxon_the_observation_does_not_name(monkeypatch):
    genus = _obs(103, "needs_id", 44, RATTUS_RATTUS, [_ident(42, "Rattus rattus"), _ident(43, "Rattus norvegicus")])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/taxa/44":
            return httpx.Response(200, json={"results": [_taxon(44, "Rattus", "genus")]})
        return _observations([genus])

    seen = _serve(monkeypatch, handler)

    [polled] = await batch_poll_observations([103])

    assert [r.url.path for r in seen] == ["/v1/observations", "/v1/taxa/44"]
    assert (polled["community_taxon_id"], polled["community_taxon"]) == (44, "Rattus")


@pytest.mark.parametrize("failure", ["status", "network"])
async def test_a_failed_taxa_lookup_keeps_the_quality_grade_and_leaves_the_name_out(monkeypatch, failure):
    genus = _obs(103, "needs_id", 44, RATTUS_RATTUS, [_ident(42, "Rattus rattus"), _ident(43, "Rattus norvegicus")])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/taxa/"):
            if failure == "network":
                raise httpx.ConnectError("unreachable", request=request)
            return httpx.Response(503)
        return _observations([genus])

    _serve(monkeypatch, handler)

    [polled] = await batch_poll_observations([103])

    assert (polled["quality_grade"], polled["community_taxon_id"], polled["community_taxon"]) == ("needs_id", 44, None)


async def test_unnamed_taxa_are_asked_for_thirty_at_a_time(monkeypatch):
    unnamed = [_obs(1000 + t, "needs_id", t, RATTUS_RATTUS, []) for t in range(1, 32)]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/taxa/"):
            ids = [int(i) for i in request.url.path.rsplit("/", 1)[1].split(",")]
            return httpx.Response(200, json={"results": [_taxon(i, f"Taxon {i}") for i in ids]})
        return _observations(unnamed)

    seen = _serve(monkeypatch, handler)

    polled = await batch_poll_observations([o["id"] for o in unnamed])

    taxa_paths = [r.url.path for r in seen if r.url.path.startswith("/v1/taxa/")]
    assert [len(p.rsplit("/", 1)[1].split(",")) for p in taxa_paths] == [30, 1]
    assert all(p["community_taxon"] == f"Taxon {p['community_taxon_id']}" for p in polled)


async def test_a_failed_observations_request_fails_the_poll(monkeypatch):
    _serve(monkeypatch, lambda _request: httpx.Response(500))
    with pytest.raises(INatDomainError):
        await batch_poll_observations([101])


async def test_no_ids_no_request(monkeypatch):
    seen = _serve(monkeypatch, lambda _request: _observations([]))
    assert await batch_poll_observations([]) == []
    assert seen == []
