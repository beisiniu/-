"""D10 离线复算：小型合成案例包 + 真实计算模块全链（场景→网络→选址→任务→仿真→导出→replay）。

- 用真实 roofs / receivers / routing / siting / simulation 模块跑通合成小案例；
- 只把 case_bundles 服务替换为指向临时合成案例包（不写 data/）；
- 导出包在系统临时目录解包复算，关键指标与事件数与原结果一致；
- 篡改导出包、缺案例包/包内文件、结果报告包都必须明确拒绝或清晰报错。
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api_test_support import FakeModule, wait_for_job
from lowair.exports import replay
from lowair.exports.importer import inspect_export
from lowair.exports.zipguard import ZipGuardError
from lowair.hashing import file_sha256, stable_hash
from lowair.schemas import (
    Building,
    Capability,
    CaseBundle,
    CaseType,
    DemandCell,
    RdGeometry,
    QualitySummary,
)

CASE_ID = "delft_replay_v1"
BBOX = [0.0, 0.0, 200.0, 200.0]


def _rect_geometry(x0: float, y0: float, x1: float, y1: float) -> dict[str, Any]:
    return {
        "type": "Polygon",
        "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]],
    }


def _write_synthetic_bundle(root: Path) -> tuple[Path, CaseBundle, list[Building], list[DemandCell], list[Path]]:
    bundle_dir = root / CASE_ID
    (bundle_dir / "raw").mkdir(parents=True, exist_ok=True)
    (bundle_dir / "normalized").mkdir(parents=True, exist_ok=True)

    specs = [
        ("b_site_a", 10.0, 10.0, 30.0, 30.0, 15.0),
        ("b_site_b", 170.0, 10.0, 190.0, 30.0, 18.0),
        ("b_recv_a", 40.0, 140.0, 60.0, 160.0, 12.0),
        ("b_recv_b", 140.0, 140.0, 160.0, 160.0, 20.0),
    ]
    cell_specs = [
        ("c1", 35.0, 135.0, 65.0, 165.0, 100.0),
        ("c2", 135.0, 135.0, 165.0, 165.0, 200.0),
        ("c3", 10.0, 140.0, 35.0, 170.0, 50.0),
        ("c4", 165.0, 140.0, 190.0, 170.0, 0.0),
    ]

    buildings: list[Building] = []
    building_features: list[dict[str, Any]] = []
    city_features: list[dict[str, Any]] = []
    for building_id, x0, y0, x1, y1, roof_z in specs:
        geometry = _rect_geometry(x0, y0, x1, y1)
        building_features.append(
            {
                "type": "Feature",
                "geometry": geometry,
                "properties": {
                    "building_id": building_id,
                    "ground_nap_m": 0.0,
                    "roof_max_nap_m": roof_z,
                    "source_year": 2024,
                    "quality_flags": [],
                    "source_feature_id": building_id,
                },
            }
        )
        buildings.append(
            Building(
                building_id=building_id,
                footprint_rd=RdGeometry(**geometry),
                ground_nap_m=0.0,
                roof_max_nap_m=roof_z,
                source_year=2024,
                quality_flags=[],
                source_feature_id=building_id,
            )
        )
        part_id = f"{building_id}-part"
        vertices = [
            [x0, y0, roof_z],
            [x1, y0, roof_z],
            [x1, y1, roof_z],
            [x0, y1, roof_z],
        ]
        solid = {
            "type": "Solid",
            "lod": "2.2",
            "boundaries": [[[[0, 1, 2, 3]]]],
            "semantics": {"surfaces": [{"type": "RoofSurface"}], "values": [[0]]},
        }
        city_features.append(
            {
                "id": f"feature-{building_id}",
                "type": "Feature",
                "CityObjects": {
                    building_id: {
                        "type": "Building",
                        "attributes": {},
                        "children": [part_id],
                    },
                    part_id: {
                        "type": "BuildingPart",
                        "parents": [building_id],
                        "geometry": [solid],
                    },
                },
                "vertices": vertices,
            }
        )

    buildings_path = bundle_dir / "normalized" / "buildings.geojson"
    buildings_path.write_text(
        json.dumps({"type": "FeatureCollection", "features": building_features}),
        encoding="utf-8",
    )

    cells: list[DemandCell] = []
    cell_features: list[dict[str, Any]] = []
    for cell_id, x0, y0, x1, y1, population in cell_specs:
        geometry = _rect_geometry(x0, y0, x1, y1)
        cell_features.append(
            {
                "type": "Feature",
                "geometry": geometry,
                "properties": {
                    "cell_id": cell_id,
                    "year": 2024,
                    "population_count": population,
                    "housing_count": None,
                    "unknown_fields": [],
                    "clip_fraction": 1.0,
                    "demand_weight": population,
                    "receiver_id": None,
                },
            }
        )
        cells.append(
            DemandCell(
                cell_id=cell_id,
                polygon_rd=RdGeometry(**geometry),
                year=2024,
                population_count=population,
                clip_fraction=1.0,
                demand_weight=population,
            )
        )
    cells_path = bundle_dir / "normalized" / "demand_cells.geojson"
    cells_path.write_text(
        json.dumps({"type": "FeatureCollection", "features": cell_features}),
        encoding="utf-8",
    )

    page_path = bundle_dir / "raw" / "page_01.json"
    page_path.write_text(
        json.dumps(
            {
                "type": "CityJSON",
                "version": "2.0",
                "metadata": {
                    "referenceSystem": "https://www.opengis.net/def/crs/EPSG/0/7415",
                    "transform": {"scale": [1.0, 1.0, 1.0], "translate": [0.0, 0.0, 0.0]},
                },
                "features": city_features,
            }
        ),
        encoding="utf-8",
    )

    bundle_hash = stable_hash(
        "replay-test-bundle",
        file_sha256(buildings_path),
        file_sha256(cells_path),
        file_sha256(page_path),
    )
    manifest = {
        "schema_version": "1.0.0",
        "case_id": CASE_ID,
        "case_type": "delft_urban",
        "bbox_rd": BBOX,
        "capabilities": ["urban_routing", "siting", "simulation"],
        "layers": {
            "buildings": {
                "path": "normalized/buildings.geojson",
                "bytes": buildings_path.stat().st_size,
                "sha256": file_sha256(buildings_path),
            },
            "demand_cells": {
                "path": "normalized/demand_cells.geojson",
                "bytes": cells_path.stat().st_size,
                "sha256": file_sha256(cells_path),
            },
        },
        "raw_files": [
            {
                "raw_path": "raw/page_01.json",
                "role": "cityjson_page",
                "page_index": 0,
                "bytes": page_path.stat().st_size,
                "sha256": file_sha256(page_path),
            }
        ],
        "bundle_hash": bundle_hash,
    }
    (bundle_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    bundle = CaseBundle(
        case_id=CASE_ID,
        case_type=CaseType.DELFT_URBAN,
        bbox_rd=BBOX,
        source_manifests=[],
        quality_summary=QualitySummary(
            building_count=len(buildings),
            rejected_building_count=0,
            roof_face_count=len(buildings),
            site_candidate_count=len(buildings),
            demand_cell_count=len(cells),
            unknown_population_cell_count=0,
            no_receiver_cell_count=0,
            missing_height_count=0,
            duplicate_feature_count=0,
            partial=False,
            warnings=[],
        ),
        capabilities=[
            Capability.URBAN_ROUTING,
            Capability.SITING,
            Capability.SIMULATION,
        ],
        bundle_hash=bundle_hash,
    )
    return bundle_dir, bundle, buildings, cells, [page_path]


def _scenario_payload() -> dict[str, Any]:
    return {
        "client_request_id": "replay-scn",
        "case_id": CASE_ID,
        "route_config": {
            "grid_step_m": 10.0,
            "cruise_nap_m": 40.0,
            "vertical_clearance_m": 5.0,
            "buffer_m": 3.0,
        },
        "aircraft_config": {
            "template_id": "replay-demo",
            "cruise_speed_mps": 15.0,
            "climb_rate_mps": 3.0,
            "descent_rate_mps": 3.0,
            "takeoff_s": 20.0,
            "landing_s": 20.0,
            "turnaround_s": 30.0,
            "loading_s": 15.0,
            "handover_s": 15.0,
            "endurance_s": 1800.0,
            "reserve_ratio": 0.2,
            "max_payload_kg": 2.0,
            "max_wind_mps": 12.0,
            "fleet_per_site": 1,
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
            "wind_speed_mps": 3.0,
            "evidence_status": "assumed",
            "sha256": None,
        },
        "siting_config": {"k_max": 2, "candidate_cap": 4, "time_limit_s": 5.0},
        "simulation_config": {
            "start_utc": "2024-06-01T08:00:00Z",
            "release_window_s": 28800.0,
            "horizon_s": 43200.0,
            "fleet_per_site": 1,
            "seed": 0,
        },
        "seed": 0,
    }


def _install_case_fakes(
    patch_services: Any,
    bundle_dir: Path,
    bundle: CaseBundle,
    buildings: list[Building],
    cells: list[DemandCell],
    raw_paths: list[Path],
) -> None:
    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_buildings=lambda case_id: buildings,
                load_cells=lambda case_id: cells,
                raw_cityjson_paths=lambda case_id: raw_paths,
            )
        }
    )


def _run_chain(
    client: TestClient, bundle_dir: Path, bundle: CaseBundle, buildings, cells, raw_paths
) -> dict[str, Any]:
    scenario = client.post("/api/v1/scenarios", json=_scenario_payload())
    assert scenario.status_code == 201, scenario.text
    scenario_body = scenario.json()
    scenario_id = scenario_body["scenario_id"]
    assert scenario_body["candidate_count"] > 0
    assert scenario_body["receiver_count"] > 0

    network = client.post(
        "/api/v1/network-runs",
        json={"client_request_id": "replay-net", "scenario_id": scenario_id},
    )
    assert network.status_code == 202, network.text
    network_job = wait_for_job(client, network.json()["job_id"], ("succeeded", "failed"), timeout=180)
    assert network_job["status"] == "succeeded", network_job
    network_run = network_job["run_id"]

    siting = client.post(
        "/api/v1/siting-runs",
        json={
            "client_request_id": "replay-sit",
            "network_run_id": network_run,
            "algorithm": "milp",
            "k": 1,
        },
    )
    assert siting.status_code == 202, siting.text
    siting_job = wait_for_job(client, siting.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert siting_job["status"] == "succeeded", siting_job
    siting_run = siting_job["run_id"]
    solution_id = client.get(f"/api/v1/runs/{siting_run}").json()["metrics"]["solution_id"]

    task_set = client.post(
        "/api/v1/task-sets",
        json={
            "client_request_id": "replay-ts",
            "scenario_id": scenario_id,
            "orders_per_100_residents_per_day": 4.0,
            "seed": 0,
        },
    )
    assert task_set.status_code == 202, task_set.text
    task_job = wait_for_job(client, task_set.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert task_job["status"] == "succeeded", task_job
    task_run = task_job["run_id"]
    task_set_id = client.get(f"/api/v1/runs/{task_run}").json()["metrics"]["task_set_id"]

    simulation = client.post(
        "/api/v1/simulation-runs",
        json={
            "client_request_id": "replay-sim",
            "solution_id": solution_id,
            "task_set_id": task_set_id,
            "simulation_config": {
                "start_utc": "2024-06-01T08:00:00Z",
                "release_window_s": 28800.0,
                "horizon_s": 43200.0,
                "fleet_per_site": 1,
                "seed": 0,
            },
        },
    )
    assert simulation.status_code == 202, simulation.text
    sim_job = wait_for_job(client, simulation.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert sim_job["status"] == "succeeded", sim_job
    sim_run = sim_job["run_id"]
    events = client.get(f"/api/v1/runs/{sim_run}/events", params={"limit": 1}).json()
    assert events["total"] > 0

    export = client.post(
        "/api/v1/exports",
        json={
            "client_request_id": "replay-export",
            "run_ids": [network_run, siting_run, task_run, sim_run],
        },
    )
    assert export.status_code == 201, export.text
    return {
        "scenario_id": scenario_id,
        "runs": [network_run, siting_run, task_run, sim_run],
        "export": export.json(),
    }


def test_offline_replay_recomputes_synthetic_chain_in_clean_tempdir(
    client: TestClient, paths, patch_services, tmp_path: Path
) -> None:
    bundle_dir, bundle, buildings, cells, raw_paths = _write_synthetic_bundle(tmp_path / "bundles")
    _install_case_fakes(patch_services, bundle_dir, bundle, buildings, cells, raw_paths)
    chain = _run_chain(client, bundle_dir, bundle, buildings, cells, raw_paths)

    export_body = chain["export"]
    zip_path = paths.exports_dir / export_body["export_id"] / export_body["filename"]
    package = inspect_export(zip_path)
    assert package.manifest_version == "2"
    assert package.package_type == "recomputation_package"
    assert package.recompute_capable is True
    with zipfile.ZipFile(zip_path, "r") as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert chain["scenario_id"] in manifest["scenario_snapshots"]
    assert set(manifest["run_ids"]) == set(chain["runs"])

    out_path = tmp_path / "replay_report.json"
    exit_code = replay.main(
        [str(zip_path), "--case-bundle", str(bundle_dir), "--out", str(out_path)]
    )
    assert exit_code == 0
    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["ok"] is True
    assert report["tolerances"]["siting_coverage_ratio_abs"] == 1e-6
    assert report["failed_checks"] == []
    names = {check["name"] for check in report["checks"]}
    assert any(name.endswith(":candidate_set_hash") for name in names)
    assert any(name.endswith(":receiver_map_hash") for name in names)
    assert any(":route_count" in name for name in names)
    assert any(":edge_count" in name for name in names)
    assert any(":selected_sites" in name for name in names)
    assert any(":coverage_ratio" in name for name in names)
    assert any(":regenerated_hash" in name for name in names)
    assert any(":metrics.delivered" in name for name in names)
    assert any(":event_count" in name for name in names)
    assert all(check["within_tolerance"] for check in report["checks"])
    # 复算只写临时目录与 --out，不写正式 data 根
    assert not (paths.root / "replay").exists()


def test_run_replay_rejects_tampered_export_and_reports_errors(
    client: TestClient, paths, patch_services, tmp_path: Path
) -> None:
    bundle_dir, bundle, buildings, cells, raw_paths = _write_synthetic_bundle(tmp_path / "bundles")
    _install_case_fakes(patch_services, bundle_dir, bundle, buildings, cells, raw_paths)
    chain = _run_chain(client, bundle_dir, bundle, buildings, cells, raw_paths)
    zip_path = (
        paths.exports_dir / chain["export"]["export_id"] / chain["export"]["filename"]
    )

    # 1) 篡改成员：inspect_export / replay 都必须拒绝
    with zipfile.ZipFile(zip_path, "r") as archive:
        names = archive.namelist()
        target = next(name for name in names if name.startswith("metrics/"))
        original = archive.read(target)
        tampered_path = tmp_path / "tampered.zip"
        with zipfile.ZipFile(tampered_path, "w", zipfile.ZIP_DEFLATED) as changed:
            for name in names:
                value = archive.read(name)
                if name == target:
                    value = b"X" * len(original)
                changed.writestr(name, value)
    with pytest.raises(ZipGuardError):
        inspect_export(tampered_path)
    with pytest.raises(ZipGuardError):
        replay.run_replay(tampered_path, bundle_dir)

    # 2) 缺案例包目录：清晰报错、退出码 1、错误写入 --out
    missing_out = tmp_path / "missing_bundle_report.json"
    code = replay.main(
        [
            str(zip_path),
            "--case-bundle",
            str(tmp_path / "no-such-bundle"),
            "--out",
            str(missing_out),
        ]
    )
    assert code == 1
    payload = json.loads(missing_out.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    assert "case bundle directory not found" in payload["error"]["message"]

    # 3) 案例包内文件不齐：清晰报错
    incomplete_dir = tmp_path / "incomplete_bundle"
    incomplete_dir.mkdir()
    (incomplete_dir / "manifest.json").write_text(
        (bundle_dir / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    with pytest.raises(replay.ReplayError) as excinfo:
        replay.run_replay(zip_path, incomplete_dir)
    assert "missing" in str(excinfo.value).lower()

    # 4) 结果报告包（无场景快照）不可复算
    report_run_id = None

    def prepare_handler(ctx: Any) -> dict[str, Any]:
        ctx.write_json("fake.json", {"ok": True})
        return {"ok": True}

    from lowair.jobs import registry
    from lowair.schemas import RunKind

    registry.register(RunKind.PREPARE, prepare_handler)
    prepared = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": "replay-prep", "case_id": CASE_ID},
    )
    assert prepared.status_code == 202, prepared.text
    prepare_job = wait_for_job(client, prepared.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert prepare_job["status"] == "succeeded", prepare_job
    report_run_id = prepare_job["run_id"]
    report_export = client.post(
        "/api/v1/exports",
        json={"client_request_id": "replay-report-export", "run_ids": [report_run_id]},
    )
    assert report_export.status_code == 201, report_export.text
    report_zip = (
        paths.exports_dir
        / report_export.json()["export_id"]
        / report_export.json()["filename"]
    )
    with pytest.raises(replay.ReplayError) as excinfo2:
        replay.run_replay(report_zip, bundle_dir)
    assert "recompute" in str(excinfo2.value).lower()
