"""D2 筛选报告 API：GET /scenarios/{id}/screening、未知/旧场景 404、场景创建写入 screening.json。"""

from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient

from api_test_support import FakeModule, make_case_bundle, seed_scenario
from lowair.storage import jsonio


def test_screening_endpoint_404_for_unknown_and_old_scenario(
    client: TestClient, repo, paths
) -> None:
    unknown = client.get("/api/v1/scenarios/scn-unknown-1/screening")
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "NOT_FOUND"

    scenario_id = seed_scenario(repo, paths, scenario_id="scn-old-1")
    old = client.get(f"/api/v1/scenarios/{scenario_id}/screening")
    assert old.status_code == 404
    body = old.json()
    assert body["code"] == "NOT_FOUND"
    assert "screening.json" in body["message"]
    assert "create a new scenario" in body["message"].lower()
    assert body["details"]["scenario_id"] == scenario_id

    # 旧场景缺 screening.json 不影响既有场景详情。
    detail = client.get(f"/api/v1/scenarios/{scenario_id}")
    assert detail.status_code == 200

    payload = {
        "funnel": {
            "semantic_roof_faces": 1,
            "geometric_passed": 1,
            "qualified": 1,
            "one_per_building": 1,
            "stratified_candidates": 1,
        },
        "rejected_buildings": [],
        "rejected_faces": [],
        "reason_counts": {},
        "soft_warning_counts": {},
    }
    jsonio.write_json_exclusive(paths.scenario_dir(scenario_id) / "screening.json", payload)
    ok = client.get(f"/api/v1/scenarios/{scenario_id}/screening")
    assert ok.status_code == 200
    assert ok.json() == payload


def _scenario_payload(case_id: str) -> dict[str, Any]:
    return {
        "client_request_id": "scn-screening-1",
        "case_id": case_id,
        "route_config": {},
        "aircraft_config": {
            "template_id": "demo",
            "cruise_speed_mps": 15.0,
            "climb_rate_mps": 3.0,
            "descent_rate_mps": 3.0,
            "takeoff_s": 30.0,
            "landing_s": 30.0,
            "turnaround_s": 120.0,
            "loading_s": 60.0,
            "handover_s": 60.0,
            "endurance_s": 1800.0,
            "reserve_ratio": 0.2,
            "max_payload_kg": 2.0,
            "max_wind_mps": 12.0,
            "fleet_per_site": 2,
        },
        "goods_config": {
            "reference_goods_id": "parcel-small",
            "mass_kg_assumed": 0.8,
            "volume_cm3_assumed": 2000.0,
        },
        "weather_snapshot": {
            "source": "open-meteo",
            "model": "era5",
            "grid_lat": 52.01,
            "grid_lon": 4.36,
            "start_utc": "2024-06-01T00:00:00Z",
            "end_utc": "2024-06-01T23:00:00Z",
            "wind_speed_mps": 5.0,
            "evidence_status": "observed",
        },
        "siting_config": {"k_max": 2},
        "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        "seed": 0,
    }


def test_scenario_creation_writes_screening_file_and_summary(
    client: TestClient, paths, patch_services
) -> None:
    bundle = make_case_bundle()
    calls: dict[str, Any] = {}

    def fake_match(cells, roof_faces, max_distance_m=100.0, *, buildings=None, route_config=None):
        calls["match"] = {
            "buildings": buildings,
            "route_config": route_config,
            "max_distance_m": max_distance_m,
        }
        return [], []

    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_buildings=lambda case_id: [],
                load_cells=lambda case_id: [],
                raw_cityjson_paths=lambda case_id: [],
            ),
            "lowair.roofs.service": FakeModule(
                extract_roof_faces=lambda paths, buildings: [],
                screen_sites=lambda roof_faces, buildings, route_config: [],
                stratify_candidates=lambda sites, cap, forced: [],
            ),
            "lowair.receivers.service": FakeModule(match_receivers=fake_match),
        }
    )
    response = client.post("/api/v1/scenarios", json=_scenario_payload("delft_urban"))
    assert response.status_code == 201, response.text
    scenario_id = response.json()["scenario_id"]
    assert calls["match"]["buildings"] == []
    assert calls["match"]["route_config"] is not None

    directory = paths.scenario_dir(scenario_id)
    screening_path = directory / "screening.json"
    assert screening_path.is_file()
    stored = json.loads(screening_path.read_text(encoding="utf-8"))
    assert stored["funnel"] == {
        "semantic_roof_faces": 0,
        "geometric_passed": 0,
        "qualified": 0,
        "one_per_building": 0,
        "stratified_candidates": 0,
    }
    for key in ("rejected_buildings", "rejected_faces", "reason_counts", "soft_warning_counts"):
        assert key in stored

    detail = client.get(f"/api/v1/scenarios/{scenario_id}").json()
    assert detail["extras"]["screening_file"] == "screening.json"
    assert detail["extras"]["screening_summary"]["funnel"] == stored["funnel"]

    fetched = client.get(f"/api/v1/scenarios/{scenario_id}/screening")
    assert fetched.status_code == 200
    assert fetched.json() == stored
