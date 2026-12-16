"""D9 冻结场景完整性：缺文件 / 摘要不符 / 案例版本变化必须明确 STALE_INPUT，绝不补空列表。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api_test_support import FakeModule, make_case_bundle, seed_scenario
from lowair.jobs.handlers import resolve_scenario
from lowair.schemas import (
    DemandCell,
    ErrorCode,
    EvidenceStatus,
    GeometryScreenStatus,
    LowairError,
    Receiver,
    Scenario,
    Site,
)
from lowair.storage import jsonio


def _patch_bundle(patch_services, bundle=None) -> None:
    bundle = bundle or make_case_bundle()
    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_buildings=lambda case_id: [],
                load_cells=lambda case_id: [],
            )
        }
    )


def _overwrite(path, payload) -> None:
    path.write_text(jsonio.dumps_pretty(payload) + "\n", encoding="utf-8")


def _site_row(site_id: str = "site-x") -> dict:
    return Site(
        site_id=site_id,
        roof_id="roof-x",
        building_id="b-x",
        position_rd=[0.0, 0.0],
        roof_nap_m=10.0,
        geometry_screen_status=GeometryScreenStatus.PASSED,
    ).model_dump(mode="json")


def _receiver_row(receiver_id: str = "rcv-x") -> dict:
    return Receiver(
        receiver_id=receiver_id,
        roof_id="roof-y",
        position_rd=[10.0, 0.0],
        roof_nap_m=10.0,
        matched_cells=["cell-x"],
        evidence_status=EvidenceStatus.ASSUMED,
    ).model_dump(mode="json")


def _cell_row(cell_id: str = "cell-x") -> dict:
    return DemandCell(
        cell_id=cell_id,
        polygon_rd={
            "type": "Polygon",
            "coordinates": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0], [0.0, 0.0]]],
        },
        year=2024,
        population_count=10.0,
        demand_weight=10.0,
    ).model_dump(mode="json")


def test_valid_seeded_scenario_resolves(repo, paths, patch_services) -> None:
    scenario_id = seed_scenario(repo, paths)
    _patch_bundle(patch_services)
    inputs = resolve_scenario(paths, repo, scenario_id)
    assert inputs.scenario.scenario_id == scenario_id
    assert inputs.case_id == "delft_urban"
    assert inputs.candidates == []
    assert inputs.receivers == []
    assert inputs.matched_cells == []
    assert inputs.extras["case_id"] == "delft_urban"


@pytest.mark.parametrize("missing_name", ["candidates.json", "receivers.json", "cells.json"])
def test_missing_frozen_file_is_stale_input_not_empty(
    repo, paths, patch_services, missing_name: str
) -> None:
    scenario_id = seed_scenario(repo, paths)
    (paths.scenario_dir(scenario_id) / missing_name).unlink()
    _patch_bundle(patch_services)
    with pytest.raises(LowairError) as excinfo:
        resolve_scenario(paths, repo, scenario_id)
    error = excinfo.value
    assert error.code == ErrorCode.STALE_INPUT
    assert f"frozen scenario file missing: {missing_name}" in error.message
    assert missing_name in error.details["missing"]


def test_missing_scenario_file_is_stale_input(repo, paths, patch_services) -> None:
    scenario_id = seed_scenario(repo, paths)
    (paths.scenario_dir(scenario_id) / "scenario.json").unlink()
    _patch_bundle(patch_services)
    with pytest.raises(LowairError) as excinfo:
        resolve_scenario(paths, repo, scenario_id)
    assert excinfo.value.code == ErrorCode.STALE_INPUT
    assert "frozen scenario file missing: scenario.json" in excinfo.value.message


def test_missing_frozen_file_blocks_task_set_submission(
    client: TestClient, repo, paths, patch_services
) -> None:
    scenario_id = seed_scenario(repo, paths)
    (paths.scenario_dir(scenario_id) / "cells.json").unlink()
    _patch_bundle(patch_services)
    response = client.post(
        "/api/v1/task-sets",
        json={
            "client_request_id": "frozen-missing-1",
            "scenario_id": scenario_id,
            "orders_per_100_residents_per_day": 4.0,
            "seed": 0,
        },
    )
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "STALE_INPUT"
    assert "frozen scenario file missing: cells.json" in body["message"]
    assert "旧场景需重建" in body["message"]
    assert repo.list_jobs(limit=10) == []


def test_tampered_candidates_rejected(repo, paths, patch_services) -> None:
    scenario_id = seed_scenario(repo, paths)
    _overwrite(paths.scenario_dir(scenario_id) / "candidates.json", [_site_row()])
    _patch_bundle(patch_services)
    with pytest.raises(LowairError) as excinfo:
        resolve_scenario(paths, repo, scenario_id)
    error = excinfo.value
    assert error.code == ErrorCode.STALE_INPUT
    checks = {item["check"] for item in error.details["failures"]}
    assert "candidate_set_hash" in checks


def test_tampered_receivers_and_cells_rejected(repo, paths, patch_services) -> None:
    scenario_id = seed_scenario(repo, paths)
    directory = paths.scenario_dir(scenario_id)
    _overwrite(directory / "receivers.json", [_receiver_row()])
    _patch_bundle(patch_services)
    with pytest.raises(LowairError) as excinfo:
        resolve_scenario(paths, repo, scenario_id)
    assert excinfo.value.code == ErrorCode.STALE_INPUT
    checks = {item["check"] for item in excinfo.value.details["failures"]}
    assert "receiver_map_hash" in checks

    # 恢复 receivers，仅篡改 cells（cell_id 列表参与 receiver_map_hash）
    _overwrite(directory / "receivers.json", [])
    _overwrite(directory / "cells.json", [_cell_row()])
    with pytest.raises(LowairError) as excinfo2:
        resolve_scenario(paths, repo, scenario_id)
    assert excinfo2.value.code == ErrorCode.STALE_INPUT
    checks2 = {item["check"] for item in excinfo2.value.details["failures"]}
    assert "receiver_map_hash" in checks2


def test_tampered_scenario_json_rejected(repo, paths, patch_services) -> None:
    scenario_id = seed_scenario(repo, paths)
    row = repo.get_scenario(scenario_id)
    scenario = Scenario.model_validate(row["snapshot"])
    tampered = scenario.model_copy(update={"seed": scenario.seed + 7})
    _overwrite(paths.scenario_dir(scenario_id) / "scenario.json", tampered)
    _patch_bundle(patch_services)
    with pytest.raises(LowairError) as excinfo:
        resolve_scenario(paths, repo, scenario_id)
    assert excinfo.value.code == ErrorCode.STALE_INPUT
    checks = {item["check"] for item in excinfo.value.details["failures"]}
    assert "scenario.json" in checks


def test_config_hash_recomputed_and_rejected_when_wrong(repo, paths, patch_services) -> None:
    scenario_id = seed_scenario(repo, paths)
    row = repo.get_scenario(scenario_id)
    scenario = Scenario.model_validate(row["snapshot"])
    tampered = scenario.model_copy(update={"config_hash": "0" * 64})
    _overwrite(paths.scenario_dir(scenario_id) / "scenario.json", tampered)
    repo.conn.execute(
        "UPDATE scenarios SET snapshot=?, config_hash=? WHERE scenario_id=?",
        (jsonio.dumps(tampered.model_dump(mode="json")), tampered.config_hash, scenario_id),
    )
    _patch_bundle(patch_services)
    with pytest.raises(LowairError) as excinfo:
        resolve_scenario(paths, repo, scenario_id)
    error = excinfo.value
    assert error.code == ErrorCode.STALE_INPUT
    checks = {item["check"] for item in error.details["failures"]}
    assert "config_hash" in checks


def test_case_hash_mismatch_rejected(repo, paths, patch_services) -> None:
    scenario_id = seed_scenario(repo, paths)
    _patch_bundle(patch_services, bundle=make_case_bundle(bundle_hash="e" * 64))
    with pytest.raises(LowairError) as excinfo:
        resolve_scenario(paths, repo, scenario_id)
    error = excinfo.value
    assert error.code == ErrorCode.STALE_INPUT
    checks = {item["check"] for item in error.details["failures"]}
    assert "case_hash" in checks
    assert "case bundle changed" in error.message or "旧场景需重建" in error.message
