"""T15 多固定高程比较（40/60/80 m NAP）实验。

覆盖：
- 计划构建：altitude_levels 产生 3 个变体 altitude40/altitude60/altitude80，参数 cruise_nap_m；
- 变体函数（假 build_network / solve）：route_config 只改 cruise_nap_m，其余保持场景配置；
  返回结构包含 NAP 说明、单平面证据、network 与 solution 摘要（coverage_ratio / weighted_mean_delivery_s）；
- 端到端：通过 /api/v1/experiment-runs 走真实实验处理器 + 真实 siting 求解（build_network 用假服务
  按不同巡航平面生成不同交付时间），3 行全部 ok 且 cruise_nap_m 互不相同、摘要诚实。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from api_test_support import FakeModule, make_case_bundle, seed_scenario, wait_for_job
from fastapi.testclient import TestClient
from lowair.hashing import stable_hash
from lowair.jobs import handlers
from lowair.schemas import (
    Assignment,
    CoverageMetrics,
    DemandCell,
    EvidenceStatus,
    ExposureMetrics,
    GeometryScreenStatus,
    ModelStatus,
    NetworkResult,
    Receiver,
    Route,
    RouteChecks,
    RouteConfig,
    RoutePolicy,
    ServiceEdge,
    ServiceMode,
    SitingAlgorithm,
    SitingConfig,
    Site,
    Solution,
    SolverStatus,
)
from lowair.schemas.api import ExperimentRunRequest
from lowair.storage import jsonio


def _square() -> dict:
    return {
        "type": "Polygon",
        "coordinates": [
            [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0], [0.0, 0.0]]
        ],
    }


def _make_network(cruise_nap_m: float, delivery_s: float | None = None) -> NetworkResult:
    delivery = float(100.0 + cruise_nap_m if delivery_s is None else delivery_s)
    site = Site(
        site_id="site-1",
        roof_id="roof-site-1",
        building_id="bld-site-1",
        position_rd=[0.0, 0.0],
        roof_nap_m=18.0,
        geometry_screen_status=GeometryScreenStatus.PASSED,
        cost_assumed=None,
    )
    receiver = Receiver(
        receiver_id="rcv-1",
        roof_id="roof-rcv-1",
        position_rd=[50.0, 0.0],
        roof_nap_m=12.0,
        matched_cells=["cell-1"],
        last_leg_distance_m_proxy=25.0,
        evidence_status=EvidenceStatus.DERIVED,
    )
    cell = DemandCell(
        cell_id="cell-1",
        polygon_rd=_square(),
        year=2024,
        population_count=10.0,
        demand_weight=10.0,
        receiver_id="rcv-1",
    )
    route = Route(
        route_id=f"route-{cruise_nap_m:g}",
        from_id="site-1",
        to_id="rcv-1",
        polyline_rd_nap=[
            [0.0, 0.0, 18.0],
            [0.0, 0.0, cruise_nap_m],
            [50.0, 0.0, cruise_nap_m],
        ],
        policy=RoutePolicy.SHORTEST,
        cruise_nap_m=float(cruise_nap_m),
        horizontal_m=50.0,
        vertical_m=float(cruise_nap_m),
        flight_s=delivery - 60.0,
        exposure_metrics=ExposureMetrics(evaluated=False),
        checks=RouteChecks(),
        model_status=ModelStatus.FEASIBLE,
        evidence_status=EvidenceStatus.ASSUMED,
        input_hash=stable_hash("route-altitude-test", cruise_nap_m, delivery),
    )
    edge = ServiceEdge(
        candidate_id="site-1",
        cell_id="cell-1",
        receiver_id="rcv-1",
        service_mode=ServiceMode.FLIGHT,
        outbound_id=route.route_id,
        return_id=route.route_id,
        delivery_s_without_queue=delivery,
        sortie_flight_s=delivery - 60.0,
        eligible=True,
        reason_codes=[],
        input_hash=stable_hash("edge-altitude-test", cruise_nap_m, delivery),
    )
    return NetworkResult(
        network_id=f"net-altitude-{cruise_nap_m:g}",
        scenario_id="scn-altitude",
        case_id="delft_urban",
        candidates=[site],
        receivers=[receiver],
        cells=[cell],
        routes=[route],
        edges=[edge],
        grid_meta={"cruise_nap_m": float(cruise_nap_m)},
        warnings=[],
        input_hash=stable_hash("network-altitude-test", cruise_nap_m, delivery),
        runtime_ms=1.0,
    )


def test_altitude_plan_contains_three_fixed_nap_variants():
    assert "altitude_levels" in handlers.EXPERIMENTS
    assert handlers.ALTITUDE_LEVELS_NAP_M == (40.0, 60.0, 80.0)

    request = ExperimentRunRequest(
        client_request_id="alt-plan",
        scenario_id="scn-1",
        experiments=["altitude_levels"],
    )
    plan = handlers._experiment_plan(request)
    assert plan == [
        ("altitude_levels", "altitude40", {"cruise_nap_m": 40.0}),
        ("altitude_levels", "altitude60", {"cruise_nap_m": 60.0}),
        ("altitude_levels", "altitude80", {"cruise_nap_m": 80.0}),
    ]


def test_altitude_variant_uses_single_plane_route_config(monkeypatch):
    captured: list[RouteConfig] = []
    written: list[tuple[str, object]] = []

    def fake_build_network(inputs, bundle, *, route_config=None, weather=None, goods_mass_kg=None, sla_s=3600.0):
        captured.append(route_config)
        return _make_network(float(route_config.cruise_nap_m))

    def fake_solve(network, algorithm, k, siting_config, budget_assumed, seed):
        assert isinstance(network, NetworkResult)
        assert algorithm == SitingAlgorithm.MILP
        return Solution(
            solution_id="sol-alt",
            algorithm=SitingAlgorithm.MILP,
            selected_sites=["site-1"],
            assignments=[
                Assignment(
                    cell_id="cell-1",
                    site_id="site-1",
                    service_mode=ServiceMode.FLIGHT,
                    delivery_s_without_queue=float(140.0),
                    weight=10.0,
                )
            ],
            objective={
                "coverage_ratio": 1.0,
                "weighted_mean_delivery_s": 140.0,
                "weighted_service_time_s": 1400.0,
            },
            coverage_metrics=CoverageMetrics(
                total_weight=10.0,
                covered_weight=10.0,
                coverage_ratio=1.0,
                uncovered_by_reason={},
                served_cell_count=1,
            ),
            status=SolverStatus.OPTIMAL,
            solver_message="fake optimal",
            mip_gap=0.0,
            dual_bound=-10000.0,
            runtime_ms=1.0,
            stage_status={"optimality": "lexicographic_optimal"},
            input_hash=stable_hash("fake-solution"),
        )

    monkeypatch.setattr(handlers, "_build_network", fake_build_network)
    monkeypatch.setattr(handlers, "_solve", fake_solve)

    scenario = SimpleNamespace(
        scenario_id="scn-alt",
        route_config=RouteConfig(
            grid_step_m=10.0,
            cruise_nap_m=40.0,
            policy=RoutePolicy.LOW_EXPOSURE,
            risk_lambda=0.25,
        ),
        siting_config=SitingConfig(k_max=2),
        seed=0,
    )
    inputs = SimpleNamespace(scenario=scenario, case_id="delft_urban")
    ctx = SimpleNamespace(
        write_json=lambda name, value: written.append((name, value)),
        check_cancelled=lambda: None,
    )

    metrics = handlers._run_experiment_variant(
        ctx=ctx,
        name="altitude_levels",
        params={"cruise_nap_m": 60.0},
        inputs=inputs,
        bundle=make_case_bundle(),
        base_network=_make_network(40.0),
        base_k=1,
        sla_s=3600.0,
        index=1,
    )

    assert len(captured) == 1
    route_config = captured[0]
    assert route_config.cruise_nap_m == 60.0
    # 只改巡航平面，其余路由配置保持场景值（每条完整路径只用这一个平面）
    assert route_config.grid_step_m == 10.0
    assert route_config.policy == RoutePolicy.LOW_EXPOSURE
    assert route_config.risk_lambda == 0.25

    assert metrics["cruise_nap_m"] == 60.0
    assert metrics["altitude_datum"] == "NAP"
    assert "NAP" in metrics["note"] and "不是 AGL" in metrics["note"]
    assert metrics["route_config"]["cruise_nap_m"] == 60.0
    assert metrics["route_cruise_nap_levels_m"] == [60.0]
    assert metrics["route_planes_match_variant"] is True

    assert metrics["network"]["network_id"] == "net-altitude-60"
    assert metrics["network"]["eligible_edge_count"] == 1
    assert metrics["solution"]["objective"]["coverage_ratio"] == 1.0
    assert metrics["solution"]["objective"]["weighted_mean_delivery_s"] == 140.0
    assert metrics["solution"]["coverage_metrics"]["coverage_ratio"] == 1.0
    assert metrics["solution"]["stage_status"]["optimality"] == "lexicographic_optimal"
    assert metrics["solution"]["optimality"] == "lexicographic_optimal"
    assert metrics["solution"]["proven_optimal"] is False  # 假解缺阶段 gap/verified，不能声称已证明最优
    assert metrics["solution"]["solution_proof"]["optimality"] == "lexicographic_optimal"
    assert written and written[0][0] == "subruns/001_altitude_levels_altitude60_network.json"
    assert written[1][0] == "subruns/001_altitude_levels_altitude60_solution.json"


def test_altitude_levels_experiment_end_to_end(client: TestClient, repo, paths, patch_services) -> None:
    seed_scenario(repo, paths, scenario_id="scn-altitude")
    bundle = make_case_bundle()

    def fake_build_network(*args, **kwargs):
        route_config = args[7]
        altitude = float(route_config.cruise_nap_m)
        return _make_network(altitude, delivery_s=100.0 + altitude)

    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_buildings=lambda case_id: [],
                load_cells=lambda case_id: [],
            ),
            "lowair.routing.service": FakeModule(build_network=fake_build_network),
        }
    )

    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "exp-alt-1",
            "scenario_id": "scn-altitude",
            "experiments": ["altitude_levels"],
            "k_values": [1],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 3
    assert metrics["ok_count"] == 3
    assert metrics["failed_count"] == 0

    payload = jsonio.read_json(paths.run_dir(job["run_id"]) / "experiment.json")
    rows = payload["rows"]
    assert [row["experiment"] for row in rows] == ["altitude_levels"] * 3
    assert [row["variant_id"] for row in rows] == [
        "altitude40",
        "altitude60",
        "altitude80",
    ]
    assert all(row["status"] == "ok" for row in rows), rows

    altitudes = [row["metrics"]["cruise_nap_m"] for row in rows]
    assert altitudes == [40.0, 60.0, 80.0]
    assert [row["params"]["cruise_nap_m"] for row in rows] == [40.0, 60.0, 80.0]

    means: list[float] = []
    for row, altitude in zip(rows, altitudes):
        variant = row["metrics"]
        assert variant["altitude_datum"] == "NAP"
        assert variant["route_config"]["cruise_nap_m"] == altitude
        assert variant["route_cruise_nap_levels_m"] == [altitude]
        assert variant["route_planes_match_variant"] is True
        assert variant["network"]["eligible_edge_count"] == 1
        solution = variant["solution"]
        assert solution["status"] == int(SolverStatus.OPTIMAL)
        assert solution["selected_sites"] == ["site-1"]
        assert solution["objective"]["coverage_ratio"] == pytest.approx(1.0)
        means.append(float(solution["objective"]["weighted_mean_delivery_s"]))
    # 假网络交付时间 = 100 + 巡航平面高程（NAP 米）：三种高程结果必须互不相同
    assert means == pytest.approx([140.0, 160.0, 180.0])
