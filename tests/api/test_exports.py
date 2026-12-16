"""导出包：内容完整性、CSV 防公式注入、许可分离、ZIP 防穿越与幂等。"""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api_test_support import (
    make_amazon_bundle,
    make_case_bundle,
    seed_network_run,
    seed_scenario,
    seed_solution,
    seed_task_set,
    wait_for_job,
)
from lowair.exports.csvsafe import escape_cell
from lowair.exports.importer import inspect_export
from lowair.exports.zipguard import ZipGuardError, extract_zip, inspect_zip
from lowair.jobs import registry
from lowair.schemas import (
    Assignment,
    CoverageMetrics,
    DemandCell,
    ErrorCode,
    EvidenceStatus,
    GeometryScreenStatus,
    ModelStatus,
    NetworkResult,
    Receiver,
    Route,
    RouteChecks,
    RoutePolicy,
    RunKind,
    ServiceEdge,
    ServiceMode,
    Site,
    SitingAlgorithm,
    Solution,
    SolverStatus,
)
from lowair.schemas.objects import Event, EventType
from lowair.storage import jsonio
from lowair.storage.ids import utc_now


def _write_rich_run(ctx: Any, bundle: Any, *, case_id: str) -> dict[str, Any]:
    ctx.write_json("case_bundle.json", bundle)

    site = Site(
        site_id="site-1",
        roof_id="roof-1",
        building_id="b-1",
        position_rd=[84100.0, 446800.0],
        roof_nap_m=18.0,
        geometry_screen_status=GeometryScreenStatus.REJECTED,
        rejection_reasons=["=BAD()"],
    )
    receiver = Receiver(
        receiver_id="rcv-1",
        roof_id="roof-2",
        position_rd=[84200.0, 446900.0],
        roof_nap_m=12.0,
        matched_cells=["cell-1"],
        last_leg_distance_m_proxy=35.0,
        evidence_status=EvidenceStatus.DERIVED,
    )
    cell = DemandCell(
        cell_id="cell-1",
        polygon_rd={"type": "Point", "coordinates": [84100.0, 446800.0]},
        year=2024,
        population_count=120.0,
        demand_weight=120.0,
        receiver_id="rcv-1",
    )
    route = Route(
        route_id="route-1",
        from_id="site-1",
        to_id="rcv-1",
        polyline_rd_nap=[[84100.0, 446800.0, 40.0], [84200.0, 446900.0, 40.0]],
        policy=RoutePolicy.SHORTEST,
        cruise_nap_m=40.0,
        horizontal_m=141.0,
        vertical_m=22.0,
        flight_s=30.0,
        exposure_metrics={"evaluated": False},
        checks=RouteChecks(obstacle_conflicts=1, endpoint_connected=False),
        model_status=ModelStatus.INFEASIBLE,
        evidence_status=EvidenceStatus.DERIVED,
        input_hash="a" * 64,
    )
    edge = ServiceEdge(
        candidate_id="site-1",
        cell_id="=cmd|'/c calc'!A0",
        receiver_id="rcv-1",
        service_mode=ServiceMode.FLIGHT,
        eligible=False,
        reason_codes=[ErrorCode.NO_PATH],
        input_hash="b" * 64,
    )
    network = NetworkResult(
        network_id="net-1",
        scenario_id="scn-test-1",
        case_id=case_id,
        candidates=[site],
        receivers=[receiver],
        cells=[cell],
        routes=[route],
        edges=[edge],
        grid_meta={},
        warnings=["synthetic"],
        input_hash="c" * 64,
        runtime_ms=10.0,
    )
    ctx.write_json("network.json", network)

    solution = Solution(
        solution_id="sol-1",
        algorithm=SitingAlgorithm.MILP,
        selected_sites=["site-1"],
        assignments=[
            Assignment(
                cell_id="=1+1",
                site_id="site-1",
                service_mode=ServiceMode.FLIGHT,
                delivery_s_without_queue=300.0,
                weight=120.0,
            )
        ],
        objective={"coverage": 120.0},
        coverage_metrics=CoverageMetrics(
            total_weight=120.0,
            covered_weight=120.0,
            coverage_ratio=1.0,
        ),
        status=SolverStatus.OPTIMAL,
        solver_message="optimal",
        runtime_ms=12.0,
        input_hash="d" * 64,
    )
    ctx.write_json("solution.json", solution)

    events = [
        Event(
            event_id="evt-1",
            time_s=1.0,
            sequence=0,
            type=EventType.RELEASED,
            task_id="@evil",
            payload={"formula": "=SUM(A1)"},
        )
    ]
    ctx.write_jsonl("events.jsonl", [event.model_dump(mode="json") for event in events])
    ctx.write_jsonl(
        "task_states.jsonl",
        [
            {
                "task_id": "task-1",
                "cell_id": "cell-1",
                "quantity": 1,
                "volume_cm3": 2000.0,
                "mass_kg_assumed": 0.8,
                "release_s": 0.0,
                "due_s": 3600.0,
                "priority": 1,
                "status": "rejected",
                "reason": "NO_PATH",
            }
        ],
    )
    return {"network_id": "net-1", "solution_id": "sol-1", "event_count": 1}


def _seed_run(client: TestClient, *, bundle: Any, client_request_id: str) -> str:
    def handler(ctx: Any) -> dict[str, Any]:
        return _write_rich_run(ctx, bundle, case_id=bundle.case_id)

    registry.register(RunKind.PREPARE, handler)
    response = client.post(
        "/api/v1/prepare-runs",
        json={"client_request_id": client_request_id, "case_id": bundle.case_id},
    )
    assert response.status_code == 202, response.text
    job = response.json()
    wait_for_job(client, job["job_id"], ("succeeded",))
    return job["run_id"]


def _read_zip(path: Path) -> dict[str, str]:
    with zipfile.ZipFile(path, "r") as archive:
        return {name: archive.read(name).decode("utf-8") for name in archive.namelist()}


def test_export_contains_required_sections_and_escapes_formulas(client: TestClient, paths) -> None:
    run_id = _seed_run(client, bundle=make_case_bundle(), client_request_id="exp-1")

    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-1", "run_ids": [run_id]},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["run_ids"] == [run_id]
    assert body["bytes"] > 0
    assert body["sha256"]

    download = client.get(f"/api/v1/artifacts/{body['artifact_id']}")
    assert download.status_code == 200
    zip_path = paths.exports_dir / body["export_id"] / body["filename"]
    assert zip_path.is_file()

    members = _read_zip(zip_path)
    assert "manifest.json" in members
    assert "summary.html" in members
    assert "licenses/DATA_LICENSES.md" in members
    assert "licenses/CODE_LICENSE.txt" in members
    assert any(name.startswith("parameters/") for name in members)
    assert any(name.startswith("case/") for name in members)
    assert any(name.startswith("candidates/") for name in members)
    assert any(name.startswith("routes/") for name in members)
    assert any(name.startswith("assignments/") for name in members)
    assert any(name.startswith("events/") for name in members)
    assert any(name.startswith("metrics/") for name in members)
    assert any(name.startswith("failures/") for name in members)

    # CSV 防公式注入
    edges_csv = members[f"routes/{run_id}_edges.csv"]
    rows = list(csv.reader(io.StringIO(edges_csv)))
    header, first = rows[0], rows[1]
    cell_value = first[header.index("cell_id")]
    assert cell_value.startswith("'"), cell_value

    assignments_csv = members[f"assignments/{run_id}_solution.csv"]
    rows = list(csv.reader(io.StringIO(assignments_csv)))
    assert rows[1][rows[0].index("cell_id")].startswith("'")

    events_csv = members[f"events/{run_id}_events.csv"]
    rows = list(csv.reader(io.StringIO(events_csv)))
    assert rows[1][rows[0].index("task_id")].startswith("'")
    # payload 以 { 开头的 JSON 文本不会被表格软件当作公式，原样保留
    assert rows[1][rows[0].index("payload")].startswith("{")

    failures = members[f"failures/{run_id}_failures.json"]
    assert "NO_PATH" in failures

    # HTML 摘要转义外部文本
    summary = members["summary.html"]
    assert "<script>" not in summary
    assert "低空物流网络规划实验室" in summary or "导出摘要" in summary

    # 导出的包本身必须能通过受控重载校验
    package = inspect_export(zip_path)
    assert package.run_ids == [run_id]
    assert package.export_id == body["export_id"]


def test_export_keeps_data_licenses_separate(client: TestClient, paths) -> None:
    delft_run = _seed_run(client, bundle=make_case_bundle(), client_request_id="exp-delft")
    amazon_run = _seed_run(client, bundle=make_amazon_bundle(), client_request_id="exp-amazon")

    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-2", "run_ids": [delft_run, amazon_run]},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    zip_path = paths.exports_dir / body["export_id"] / body["filename"]
    members = _read_zip(zip_path)

    licenses_md = members["licenses/DATA_LICENSES.md"]
    assert "CC BY 4.0" in licenses_md
    assert "CC BY-NC 4.0" in licenses_md
    code_license = members["licenses/CODE_LICENSE.txt"]
    assert "CC BY-NC" not in code_license
    assert "代码许可" in code_license

    import json

    manifest = json.loads(members["manifest.json"])
    license_ids = {item["license_id"] for item in manifest["data_licenses"]}
    assert license_ids == {"CC BY 4.0", "CC BY-NC 4.0"}


def test_export_unknown_run_is_404(client: TestClient) -> None:
    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-404", "run_ids": ["run-does-not-exist"]},
    )
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


def test_export_is_idempotent(client: TestClient) -> None:
    run_id = _seed_run(client, bundle=make_case_bundle(), client_request_id="exp-idem")
    payload = {"client_request_id": "export-idem", "run_ids": [run_id]}

    first = client.post("/api/v1/exports", json=payload)
    second = client.post("/api/v1/exports", json=payload)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["export_id"] == second.json()["export_id"]

    conflict = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-idem", "run_ids": [run_id, run_id]},
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "CONFLICT"


def test_escape_cell_neutralises_formula_prefixes() -> None:
    assert escape_cell("=1+1").startswith("'")
    assert escape_cell("+cmd").startswith("'")
    assert escape_cell("-cmd").startswith("'")
    assert escape_cell("@SUM(A1)").startswith("'")
    assert escape_cell("\t=1").startswith("'")
    assert escape_cell("  =1").startswith("'")
    assert escape_cell("normal") == "normal"
    assert escape_cell(-3.5) == "-3.5"
    assert escape_cell(None) == ""


def test_zip_reimport_rejects_path_traversal(tmp_path: Path) -> None:
    malicious = tmp_path / "evil.zip"
    with zipfile.ZipFile(malicious, "w") as archive:
        archive.writestr("../evil.txt", "boom")
        archive.writestr("manifest.json", "{}")
        archive.writestr("summary.html", "<html></html>")

    with pytest.raises(ZipGuardError):
        inspect_zip(malicious)
    with pytest.raises(ZipGuardError):
        inspect_export(malicious)

    destination = tmp_path / "out"
    with pytest.raises(ZipGuardError):
        extract_zip(malicious, destination)
    assert not (tmp_path / "evil.txt").exists()
    assert not destination.exists() or not any(destination.iterdir())


def test_zip_reimport_rejects_absolute_and_backslash_members(tmp_path: Path) -> None:
    for name in ("/etc/passwd", "C:\\Windows\\win.ini", "a/../../b.txt"):
        archive_path = tmp_path / f"{abs(hash(name))}.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr(name, "boom")
        with pytest.raises(ZipGuardError):
            inspect_zip(archive_path)


def test_export_zip_passes_guard(tmp_path: Path) -> None:
    from lowair.exports.zipguard import safe_member_name, write_zip

    target = write_zip(
        tmp_path / "ok.zip",
        [("manifest.json", b"{}"), ("summary.html", b"<html></html>")],
    )
    assert sorted(inspect_zip(target)) == ["manifest.json", "summary.html"]
    with pytest.raises(ZipGuardError):
        safe_member_name("../x")


# --------------------------------------------------------------------- D10 导出/导入


def _seed_computable_chain(repo, paths) -> dict[str, str]:
    """写入一条可离线复算的冻结场景→网络→方案→任务集→仿真运行链（最小合成数据）。"""
    scenario_id = seed_scenario(repo, paths)
    network_run = seed_network_run(repo, paths, run_id="network-1", scenario_id=scenario_id)
    seed_solution(
        repo,
        paths,
        run_id="siting-1",
        solution_id="sol-1",
        network_run_id=network_run,
        scenario_id=scenario_id,
    )
    seed_task_set(
        repo,
        paths,
        run_id="taskset-1",
        task_set_id="ts-1",
        scenario_id=scenario_id,
    )
    simulation_run = "simulation-1"
    run_dir = paths.run_dir(simulation_run, create=True)
    summary = {
        "result_id": "SIM-1",
        "solution_id": "sol-1",
        "task_set_id": "ts-1",
        "scenario_id": scenario_id,
        "metrics": {
            "released": 1,
            "delivered": 1,
            "on_time": 1,
            "rejected": 0,
            "overdue": 0,
            "unfinished": 0,
            "local_delivered": 0,
            "flight_delivered": 1,
            "completion_rate": 1.0,
            "on_time_rate": 1.0,
        },
        "config": {"start_utc": "2024-06-01T08:00:00Z"},
        "input_hash": "9" * 64,
        "runtime_ms": 1.0,
        "warnings": [],
    }
    jsonio.write_json_exclusive(run_dir / "simulation.json", summary)
    with (run_dir / "events.jsonl").open("x", encoding="utf-8", newline="\n"):
        pass
    now = utc_now()
    repo.create_run(
        run_id=simulation_run,
        kind="simulation",
        status="succeeded",
        input_hash="9" * 64,
        created_at=now,
        scenario_id=scenario_id,
        case_id="delft_urban",
        parent_runs=("sol-1", "ts-1", network_run),
        params={
            "scenario_id": scenario_id,
            "case_id": "delft_urban",
            "solution_id": "sol-1",
            "task_set_id": "ts-1",
            "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        },
    )
    repo.put_entity(
        object_type="simulation",
        object_id="SIM-1",
        run_id=simulation_run,
        rel_path=paths.relative(run_dir / "simulation.json"),
        meta={"solution_id": "sol-1", "task_set_id": "ts-1", "scenario_id": scenario_id},
    )
    return {"scenario_id": scenario_id, "network_run": network_run, "simulation_run": simulation_run}


def _rewrite_zip(
    source: Path,
    dest: Path,
    *,
    replace: dict[str, bytes] | None = None,
    remove: set[str] | None = None,
    add: dict[str, bytes] | None = None,
) -> Path:
    replace = replace or {}
    remove = remove or set()
    add = add or {}
    with zipfile.ZipFile(source, "r") as original, zipfile.ZipFile(
        dest, "w", zipfile.ZIP_DEFLATED
    ) as changed:
        for name in original.namelist():
            if name in remove:
                continue
            value = replace.get(name, original.read(name))
            changed.writestr(name, value)
        for name, value in add.items():
            changed.writestr(name, value)
    return dest


def test_export_v2_manifest_has_scenario_versions_closure_and_capability(
    client: TestClient, repo, paths
) -> None:
    from lowair.routing import ALGORITHM_VERSION as ROUTING_VERSION
    from lowair.simulation.tasks import GENERATOR_ID
    from lowair.siting.engine import ALGORITHM_VERSION as SITING_VERSION

    chain = _seed_computable_chain(repo, paths)
    # 只请求仿真运行：应自动带上父运行闭包
    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-v2-chain", "run_ids": [chain["simulation_run"]]},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    zip_path = paths.exports_dir / body["export_id"] / body["filename"]
    with zipfile.ZipFile(zip_path, "r") as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(members["manifest.json"].decode("utf-8"))

    assert manifest["manifest_version"] == "2"
    assert manifest["package_type"] == "recomputation_package"
    assert manifest["recompute_capable"] is True
    assert manifest["missing_for_recompute"] == []
    versions = manifest["algorithm_versions"]
    assert versions["routing"] == ROUTING_VERSION
    assert versions["siting"] == SITING_VERSION
    assert versions["task_generator"] == GENERATOR_ID

    assert set(manifest["run_ids"]) == {
        "simulation-1",
        "siting-1",
        "taskset-1",
        "network-1",
    }
    assert manifest["run_ids"][0] == "simulation-1"
    assert manifest["requested_run_ids"] == ["simulation-1"]
    assert set(body["run_ids"]) == set(manifest["run_ids"])

    scenario_id = chain["scenario_id"]
    assert scenario_id in manifest["scenario_snapshots"]
    snapshot = manifest["scenario_snapshots"][scenario_id]
    assert snapshot["scenario_id"] == scenario_id
    assert f"scenario/{scenario_id}.json" in members
    assert json.loads(members[f"scenario/{scenario_id}.json"]) == snapshot

    # manifest 自身不列入 members；每个成员都有大小与 sha256
    listed = {item["name"] for item in manifest["members"]}
    assert "manifest.json" not in listed
    assert listed == set(members) - {"manifest.json"}
    assert all(item["sha256"] and "bytes" in item for item in manifest["members"])

    summary = members["summary.html"].decode("utf-8")
    assert "recomputation_package" in summary
    assert "recompute_capable=true" in summary

    package = inspect_export(zip_path)
    assert package.manifest_version == "2"
    assert package.package_type == "recomputation_package"
    assert package.recompute_capable is True

    # 只导出方案运行：闭包仍包含父网络运行
    siting_export = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-v2-siting", "run_ids": ["siting-1"]},
    )
    assert siting_export.status_code == 201, siting_export.text
    siting_zip = (
        paths.exports_dir / siting_export.json()["export_id"] / siting_export.json()["filename"]
    )
    with zipfile.ZipFile(siting_zip, "r") as archive:
        siting_manifest = json.loads(archive.read("manifest.json"))
    assert siting_manifest["run_ids"] == ["siting-1", "network-1"]
    assert siting_manifest["recompute_capable"] is True


def test_export_report_package_when_not_recomputable(client: TestClient, paths) -> None:
    run_id = _seed_run(client, bundle=make_case_bundle(), client_request_id="exp-report")
    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-report", "run_ids": [run_id]},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    zip_path = paths.exports_dir / body["export_id"] / body["filename"]
    with zipfile.ZipFile(zip_path, "r") as archive:
        manifest = json.loads(archive.read("manifest.json"))
        summary = archive.read("summary.html").decode("utf-8")
    assert manifest["manifest_version"] == "2"
    assert manifest["package_type"] == "report_package"
    assert manifest["recompute_capable"] is False
    assert manifest["missing_for_recompute"]
    assert manifest["scenario_snapshots"] == {}
    assert "report_package" in summary
    assert "recompute_capable=false" in summary
    package = inspect_export(zip_path)
    assert package.package_type == "report_package"
    assert package.recompute_capable is False


def test_export_flag_false_when_scenario_snapshot_missing(client: TestClient, repo, paths) -> None:
    seed_network_run(repo, paths, run_id="network-orphan", scenario_id="scn-missing")
    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-orphan", "run_ids": ["network-orphan"]},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    zip_path = paths.exports_dir / body["export_id"] / body["filename"]
    with zipfile.ZipFile(zip_path, "r") as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["recompute_capable"] is False
    assert manifest["package_type"] == "report_package"
    assert any("scenario snapshot missing" in item for item in manifest["missing_for_recompute"])


def test_export_closure_exceeding_max_runs_is_validation_error(
    client: TestClient, repo, paths, monkeypatch
) -> None:
    from lowair.exports import builder
    from lowair.schemas import LowairError

    _seed_computable_chain(repo, paths)
    monkeypatch.setattr(builder, "MAX_EXPORT_RUNS", 2)
    with pytest.raises(LowairError) as excinfo:
        builder.build_export(paths, repo, ["simulation-1"])
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert excinfo.value.details["limit"] == 2


def test_inspect_export_rejects_tampered_member_sha(client: TestClient, repo, paths, tmp_path) -> None:
    _seed_computable_chain(repo, paths)
    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-tamper-src", "run_ids": ["simulation-1"]},
    )
    zip_path = paths.exports_dir / response.json()["export_id"] / response.json()["filename"]
    with zipfile.ZipFile(zip_path, "r") as archive:
        manifest = json.loads(archive.read("manifest.json"))
        target = next(item["name"] for item in manifest["members"] if item["name"].startswith("metrics/"))
        original = archive.read(target)
    # 同长度但内容不同的篡改：必须由 sha256 校验拒绝
    tampered = _rewrite_zip(
        zip_path, tmp_path / "tampered.zip", replace={target: b"X" * len(original)}
    )
    with pytest.raises(ZipGuardError) as excinfo:
        inspect_export(tampered)
    assert "sha256 mismatch" in str(excinfo.value)


def test_inspect_export_rejects_missing_and_unregistered_members(
    client: TestClient, repo, paths, tmp_path
) -> None:
    _seed_computable_chain(repo, paths)
    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-tamper-src2", "run_ids": ["simulation-1"]},
    )
    zip_path = paths.exports_dir / response.json()["export_id"] / response.json()["filename"]
    with zipfile.ZipFile(zip_path, "r") as archive:
        manifest = json.loads(archive.read("manifest.json"))
    target = next(item["name"] for item in manifest["members"] if item["name"].startswith("routes/"))

    missing = _rewrite_zip(zip_path, tmp_path / "missing.zip", remove={target})
    with pytest.raises(ZipGuardError) as excinfo:
        inspect_export(missing)
    assert "missing manifest member" in str(excinfo.value)

    extra = _rewrite_zip(zip_path, tmp_path / "extra.zip", add={"unexpected.txt": b"boom"})
    with pytest.raises(ZipGuardError) as excinfo2:
        inspect_export(extra)
    assert "unregistered member" in str(excinfo2.value)


def test_inspect_export_rejects_invalid_or_missing_members_manifest(tmp_path: Path) -> None:
    from lowair.exports.zipguard import write_zip

    no_members = write_zip(
        tmp_path / "no-members.zip",
        [
            ("manifest.json", json.dumps({"export_id": "x"}).encode("utf-8")),
            ("summary.html", b"<html></html>"),
        ],
    )
    with pytest.raises(ZipGuardError) as excinfo:
        inspect_export(no_members)
    assert "members" in str(excinfo.value)

    bad_format = write_zip(
        tmp_path / "bad-format.zip",
        [
            (
                "manifest.json",
                json.dumps({"manifest_version": "2", "members": [{"name": "summary.html"}]}).encode(
                    "utf-8"
                ),
            ),
            ("summary.html", b"<html></html>"),
        ],
    )
    with pytest.raises(ZipGuardError):
        inspect_export(bad_format)

    self_listed = write_zip(
        tmp_path / "self-listed.zip",
        [
            (
                "manifest.json",
                json.dumps(
                    {
                        "manifest_version": "2",
                        "members": [
                            {
                                "name": "manifest.json",
                                "bytes": 2,
                                "sha256": "0" * 64,
                            }
                        ],
                    }
                ).encode("utf-8"),
            ),
            ("summary.html", b"<html></html>"),
        ],
    )
    with pytest.raises(ZipGuardError):
        inspect_export(self_listed)


def test_inspect_export_v1_compatibility(client: TestClient, repo, paths, tmp_path) -> None:
    _seed_computable_chain(repo, paths)
    response = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-v1-src", "run_ids": ["simulation-1"]},
    )
    zip_path = paths.exports_dir / response.json()["export_id"] / response.json()["filename"]
    with zipfile.ZipFile(zip_path, "r") as archive:
        manifest = json.loads(archive.read("manifest.json"))
    legacy_manifest = {
        "export_id": manifest["export_id"],
        "created_at": manifest["created_at"],
        "schema_version": manifest["schema_version"],
        "run_ids": manifest["run_ids"],
        "member_count": manifest["member_count"],
        "members": manifest["members"],
        "recompute_capable": True,
        "package_type": "recomputation_package",
    }
    v1_zip = _rewrite_zip(
        zip_path,
        tmp_path / "legacy-v1.zip",
        replace={"manifest.json": (json.dumps(legacy_manifest) + "\n").encode("utf-8")},
    )
    package = inspect_export(v1_zip)
    assert package.manifest_version == "1"
    assert package.package_type == "report_package"
    assert package.recompute_capable is False
    assert package.scenario_snapshots == {}

    # v1 但缺 members：拒绝
    broken_manifest = {key: value for key, value in legacy_manifest.items() if key not in {"members", "member_count"}}
    broken = _rewrite_zip(
        zip_path,
        tmp_path / "legacy-broken.zip",
        replace={"manifest.json": json.dumps(broken_manifest).encode("utf-8")},
    )
    with pytest.raises(ZipGuardError):
        inspect_export(broken)


def test_report_only_runs_do_not_downgrade_recomputation_package(
    client: TestClient, repo, paths
) -> None:
    chain = _seed_computable_chain(repo, paths)
    run_dir = paths.run_dir("decision-extra", create=True)
    jsonio.write_json_exclusive(
        run_dir / "decision.json",
        {
            "decision_id": "dec-extra",
            "kind": "add_one",
            "parent_solution_id": "sol-1",
            "fixed_conditions": {},
            "solution": None,
            "deltas": {},
            "notes": [],
        },
    )
    repo.create_run(
        run_id="decision-extra",
        kind="decision",
        status="succeeded",
        input_hash="d" * 64,
        created_at=utc_now(),
        scenario_id=chain["scenario_id"],
        case_id="delft_urban",
        parent_runs=(),
        params={},
    )
    response = client.post(
        "/api/v1/exports",
        json={
            "client_request_id": "export-report-only",
            "run_ids": [chain["simulation_run"], "decision-extra"],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    zip_path = paths.exports_dir / body["export_id"] / body["filename"]
    with zipfile.ZipFile(zip_path, "r") as archive:
        manifest = json.loads(archive.read("manifest.json"))
    # decision 等报告型运行随包做成员哈希校验，但不应把可复算链降级为报告包
    assert manifest["package_type"] == "recomputation_package"
    assert manifest["recompute_capable"] is True
    assert manifest["missing_for_recompute"] == []
    assert "decision-extra" in manifest["report_only_runs"]
    package = inspect_export(zip_path)
    assert package.recompute_capable is True
    assert "decision-extra" in package.report_only_runs

    # 只有报告型运行（没有可复算计算链）时仍须是 report_package
    only_report = client.post(
        "/api/v1/exports",
        json={"client_request_id": "export-report-only-2", "run_ids": ["decision-extra"]},
    )
    assert only_report.status_code == 201, only_report.text
    only_body = only_report.json()
    only_zip = paths.exports_dir / only_body["export_id"] / only_body["filename"]
    with zipfile.ZipFile(only_zip, "r") as archive:
        only_manifest = json.loads(archive.read("manifest.json"))
    assert only_manifest["package_type"] == "report_package"
    assert only_manifest["recompute_capable"] is False
    assert any("no replayable compute runs" in item for item in only_manifest["missing_for_recompute"])
