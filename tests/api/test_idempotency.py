"""幂等：client_request_id + 输入摘要；同 id 不同参数 409；双击不产生重复作业。"""

from __future__ import annotations

import threading
from typing import Any

from fastapi.testclient import TestClient

from api_test_support import FakeModule, make_case_bundle, wait_for_job
from lowair.jobs import registry
from lowair.schemas import RunKind


def _handler(ctx: Any) -> dict[str, Any]:
    ctx.progress(1.0, "done", "ok")
    ctx.write_json("fake.json", {"ok": True})
    return {"ok": True}


def test_same_id_same_params_creates_one_job(client: TestClient, repo) -> None:
    registry.register(RunKind.PREPARE, _handler)
    payload = {"client_request_id": "idem-1", "case_id": "delft_urban"}

    first = client.post("/api/v1/prepare-runs", json=payload)
    second = client.post("/api/v1/prepare-runs", json=payload)

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["job_id"] == second.json()["job_id"]
    assert first.json()["run_id"] == second.json()["run_id"]
    assert len(repo.list_jobs(limit=50)) == 1
    assert repo.count_runs() == 1


def test_same_id_different_params_is_409(client: TestClient, repo) -> None:
    registry.register(RunKind.PREPARE, _handler)
    first = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "idem-2", "case_id": "delft_urban"},
    )
    assert first.status_code == 202

    second = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "idem-2", "case_id": "other_case"},
    )
    assert second.status_code == 409, second.text
    body = second.json()
    assert body["code"] == "CONFLICT"
    assert body["retryable"] is False
    assert len(repo.list_jobs(limit=50)) == 1


def test_double_click_concurrent_submit_creates_one_job(client: TestClient, repo) -> None:
    registry.register(RunKind.PREPARE, _handler)
    payload = {"client_request_id": "idem-3", "case_id": "delft_urban"}
    results: list[Any] = []
    lock = threading.Lock()

    def submit() -> None:
        response = client.post("/api/v1/prepare-runs", json=payload)
        with lock:
            results.append(response)

    threads = [threading.Thread(target=submit) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(results) == 5
    job_ids = {response.json()["job_id"] for response in results}
    assert len(job_ids) == 1, [r.status_code for r in results]
    assert len(repo.list_jobs(limit=50)) == 1


def test_replay_returns_current_job_state(client: TestClient) -> None:
    registry.register(RunKind.PREPARE, _handler)
    payload = {"client_request_id": "idem-4", "case_id": "delft_urban"}
    first = client.post("/api/v1/prepare-runs", json=payload)
    job_id = first.json()["job_id"]
    wait_for_job(client, job_id, ("succeeded",))

    replay = client.post("/api/v1/prepare-runs", json=payload)
    assert replay.status_code == 202
    assert replay.json()["job_id"] == job_id
    assert replay.json()["status"] == "succeeded"


def test_scenario_idempotency_and_conflict(client: TestClient, repo, patch_services) -> None:
    bundle = make_case_bundle()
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
            "lowair.receivers.service": FakeModule(
                match_receivers=lambda cells, roof_faces, max_distance_m=100.0, **kwargs: ([], [])
            ),
        }
    )

    payload = {
        "client_request_id": "scn-idem",
        "case_id": "delft_urban",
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
        "siting_config": {"k_max": 3},
        "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        "seed": 0,
    }

    first = client.post("/api/v1/scenarios", json=payload)
    assert first.status_code == 201, first.text
    second = client.post("/api/v1/scenarios", json=payload)
    assert second.status_code == 201
    assert second.json()["scenario_id"] == first.json()["scenario_id"]
    assert repo.count_scenarios() == 1

    conflicting = dict(payload)
    conflicting["seed"] = 7
    response = client.post("/api/v1/scenarios", json=conflicting)
    assert response.status_code == 409
    assert response.json()["code"] == "CONFLICT"
    assert repo.count_scenarios() == 1


def _scenario_payload_dict(client_request_id: str) -> dict[str, Any]:
    return {
        "client_request_id": client_request_id,
        "case_id": "delft_urban",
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
        "siting_config": {"k_max": 3},
        "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        "seed": 0,
    }


def _patch_scenario_services(patch_services: Any) -> None:
    bundle = make_case_bundle()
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
            "lowair.receivers.service": FakeModule(
                match_receivers=lambda cells, roof_faces, max_distance_m=100.0, **kwargs: ([], [])
            ),
        }
    )


def test_stale_in_progress_placeholder_is_recovered(client: TestClient, repo, patch_services) -> None:
    """异常退出残留的 status_code=0 占位（死进程/无所有者）必须可恢复，不永久 409。"""
    from lowair.schemas.api import ScenarioCreateRequest
    from lowair.storage.hashing_bridge import stable_hash

    _patch_scenario_services(patch_services)
    payload = _scenario_payload_dict("scn-idem-stale")
    body = ScenarioCreateRequest.model_validate(payload).model_dump(mode="json")
    request_id = body.pop("client_request_id")
    repo.idempotency_put(
        scope="scenarios",
        client_request_id=request_id,
        digest=stable_hash("scenarios", body),
        status_code=0,
        response={"status": "in_progress", "owner": "claim:99999999:deadbeef"},
    )
    recovered = client.post("/api/v1/scenarios", json=payload)
    assert recovered.status_code == 201, recovered.text
    stored = repo.idempotency_get("scenarios", request_id)
    assert stored is not None and int(stored["status_code"]) == 201
    replay = client.post("/api/v1/scenarios", json=payload)
    assert replay.status_code == 201
    assert replay.json()["scenario_id"] == recovered.json()["scenario_id"]

    # 旧版本没有 owner 的占位同样可接管
    legacy_payload = _scenario_payload_dict("scn-idem-legacy")
    legacy_body = ScenarioCreateRequest.model_validate(legacy_payload).model_dump(mode="json")
    legacy_id = legacy_body.pop("client_request_id")
    repo.idempotency_put(
        scope="scenarios",
        client_request_id=legacy_id,
        digest=stable_hash("scenarios", legacy_body),
        status_code=0,
        response={"status": "in_progress"},
    )
    legacy = client.post("/api/v1/scenarios", json=legacy_payload)
    assert legacy.status_code == 201, legacy.text


def test_active_claim_still_returns_in_progress_conflict(
    client: TestClient, patch_services, monkeypatch
) -> None:
    import threading

    from lowair.api import app as app_module

    _patch_scenario_services(patch_services)
    entered = threading.Event()
    release = threading.Event()
    original = app_module.create_scenario

    def blocking(paths: Any, repo: Any, request: Any) -> Any:
        entered.set()
        assert release.wait(20)
        return original(paths, repo, request)

    monkeypatch.setattr(app_module, "create_scenario", blocking)
    payload = _scenario_payload_dict("scn-idem-active")
    results: dict[str, Any] = {}

    def first() -> None:
        results["first"] = client.post("/api/v1/scenarios", json=payload)

    thread = threading.Thread(target=first)
    thread.start()
    assert entered.wait(20)
    second = client.post("/api/v1/scenarios", json=payload)
    assert second.status_code == 409, second.text
    assert second.json()["code"] == "CONFLICT"
    assert second.json()["details"]["reason"] == "in_progress"
    assert second.json()["retryable"] is True
    release.set()
    thread.join(timeout=30)
    assert results["first"].status_code == 201, results["first"].text
