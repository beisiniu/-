"""稳定入选率实验（selection_stability，03 契约 §6 / T13）。

稳定入选率 = 在声明的参数场景集合（cruise_nap_m × wind_speed_mps 共 9 个场景）中的入选频率，
不是统计置信概率。

覆盖：
- 计划构建：3 × 3 声明网格 → alt40_wind5 … alt80_wind15 共 9 个变体；
- 变体函数（假 build_network / solve）：只改 route_config.cruise_nap_m 与 weather.wind_speed_mps，
  其余场景配置不变；返回 selected_sites / coverage_ratio / eligible_edge_count / optimality 等；
- 聚合：从成功行计算 selection_frequency（按频率降序再按 id）、stable_candidates、scenario_count，
  失败变体不进分母；note 声明“不是统计置信概率”；
- 端到端（假服务）：一个变体构建失败只记 failed 行，不中断运行；stability 摘要进入
  /runs/{id} metrics 与 experiment.json；
- 真实 Delft 500m 端到端：真实模块实跑 9 个场景并聚合稳定入选频率。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from api_test_support import FakeModule, make_case_bundle, seed_scenario, wait_for_job
from fastapi.testclient import TestClient
from lowair.hashing import stable_hash
from lowair.jobs import handlers, services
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
    WeatherSnapshot,
)
from lowair.schemas.api import ExperimentRunRequest
from lowair.storage import jsonio

REAL_SERVICES = (
    "load_bundle",
    "load_buildings",
    "load_cells",
    "extract_roof_faces",
    "screen_sites",
    "stratify_candidates",
    "match_receivers",
    "build_network",
    "solve",
    "generate_task_set",
    "simulate",
)
MISSING_REAL = [method for method in REAL_SERVICES if not services.available(method)]
DELFT_500_MANIFEST = (
    Path(__file__).resolve().parents[2] / "data" / "case_bundles" / "delft_500m_v1" / "manifest.json"
)


def _square() -> dict:
    return {
        "type": "Polygon",
        "coordinates": [
            [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0], [0.0, 0.0]]
        ],
    }


def _make_network(cruise_nap_m: float, wind_speed_mps: float = 5.0) -> NetworkResult:
    delivery = 100.0 + float(cruise_nap_m) + float(wind_speed_mps)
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
        route_id=f"route-{cruise_nap_m:g}-{wind_speed_mps:g}",
        from_id="site-1",
        to_id="rcv-1",
        polyline_rd_nap=[
            [0.0, 0.0, 18.0],
            [0.0, 0.0, float(cruise_nap_m)],
            [50.0, 0.0, float(cruise_nap_m)],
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
        input_hash=stable_hash("route-stability-test", cruise_nap_m, wind_speed_mps),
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
        input_hash=stable_hash("edge-stability-test", cruise_nap_m, wind_speed_mps),
    )
    return NetworkResult(
        network_id=f"net-stability-{cruise_nap_m:g}-{wind_speed_mps:g}",
        scenario_id="scn-stability",
        case_id="delft_urban",
        candidates=[site],
        receivers=[receiver],
        cells=[cell],
        routes=[route],
        edges=[edge],
        grid_meta={
            "cruise_nap_m": float(cruise_nap_m),
            "wind_speed_mps": float(wind_speed_mps),
        },
        warnings=[],
        input_hash=stable_hash("network-stability-test", cruise_nap_m, wind_speed_mps),
        runtime_ms=1.0,
    )


def _make_solution(
    selected_sites: list[str], *, coverage_ratio: float = 0.75, optimality: str = "lexicographic_optimal"
) -> Solution:
    return Solution(
        solution_id="sol-stability",
        algorithm=SitingAlgorithm.MILP,
        selected_sites=list(selected_sites),
        assignments=[
            Assignment(
                cell_id="cell-1",
                site_id=selected_sites[0],
                service_mode=ServiceMode.FLIGHT,
                delivery_s_without_queue=160.0,
                weight=10.0,
            )
        ]
        if selected_sites
        else [],
        objective={
            "coverage_ratio": coverage_ratio,
            "weighted_mean_delivery_s": 160.0,
            "weighted_service_time_s": 1600.0,
        },
        coverage_metrics=CoverageMetrics(
            total_weight=10.0,
            covered_weight=10.0 * coverage_ratio,
            coverage_ratio=coverage_ratio,
            uncovered_by_reason={},
            served_cell_count=1 if selected_sites else 0,
        ),
        status=SolverStatus.OPTIMAL,
        solver_message="fake optimal",
        mip_gap=0.0,
        dual_bound=-10000.0,
        runtime_ms=1.0,
        stage_status={"optimality": optimality},
        input_hash=stable_hash("fake-stability-solution", selected_sites, coverage_ratio),
    )


def _row(
    experiment: str,
    status: str,
    metrics: dict,
    params: dict | None = None,
    variant_id: str = "v",
) -> dict:
    return {
        "experiment": experiment,
        "variant_id": variant_id,
        "params": params or {},
        "status": status,
        "reason": None if status == "ok" else {"code": "INTERNAL_ERROR", "message": "injected"},
        "metrics": metrics,
    }


def _real_scenario_payload(case_id: str, client_request_id: str) -> dict:
    return {
        "client_request_id": client_request_id,
        "case_id": case_id,
        "route_config": {"grid_step_m": 10.0, "cruise_nap_m": 40.0},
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
        "siting_config": {"k_max": 4, "candidate_cap": 12},
        "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        "seed": 0,
    }


# --------------------------------------------------------------------- 计划
def test_selection_stability_plan_is_declared_3x3_grid():
    assert "selection_stability" in handlers.EXPERIMENTS
    assert handlers.STABILITY_ALTITUDES_NAP_M == (40.0, 60.0, 80.0)
    assert handlers.STABILITY_WINDS_MPS == (5.0, 10.0, 15.0)

    request = ExperimentRunRequest(
        client_request_id="ss-plan",
        scenario_id="scn-1",
        experiments=["selection_stability"],
    )
    plan = handlers._experiment_plan(request)
    expected_ids = [
        "alt40_wind5",
        "alt40_wind10",
        "alt40_wind15",
        "alt60_wind5",
        "alt60_wind10",
        "alt60_wind15",
        "alt80_wind5",
        "alt80_wind10",
        "alt80_wind15",
    ]
    assert len(plan) == 9
    assert all(name == "selection_stability" for name, _, _ in plan)
    assert [variant_id for _, variant_id, _ in plan] == expected_ids
    assert [params for _, _, params in plan] == [
        {"cruise_nap_m": altitude, "wind_speed_mps": wind}
        for altitude in (40.0, 60.0, 80.0)
        for wind in (5.0, 10.0, 15.0)
    ]


# --------------------------------------------------------------------- 变体
def test_selection_stability_variant_only_changes_altitude_and_wind(monkeypatch):
    captured: list[dict] = []
    captured_networks: list[NetworkResult] = []
    solved: list[dict] = []
    written: list[tuple[str, object]] = []

    def fake_build_network(
        inputs, bundle, *, route_config=None, weather=None, goods_mass_kg=None, sla_s=3600.0
    ):
        captured.append(
            {
                "route_config": route_config,
                "weather": weather,
                "goods_mass_kg": goods_mass_kg,
                "sla_s": sla_s,
            }
        )
        network = _make_network(float(route_config.cruise_nap_m), float(weather.wind_speed_mps))
        captured_networks.append(network)
        return network

    def fake_solve(network, algorithm, k, siting_config, budget_assumed, seed):
        solved.append(
            {
                "network": network,
                "algorithm": algorithm,
                "k": k,
                "siting_config": siting_config,
                "budget_assumed": budget_assumed,
                "seed": seed,
            }
        )
        return _make_solution(["site-A", "site-B"], coverage_ratio=0.75)

    monkeypatch.setattr(handlers, "_build_network", fake_build_network)
    monkeypatch.setattr(handlers, "_solve", fake_solve)

    scenario = SimpleNamespace(
        scenario_id="scn-stability",
        route_config=RouteConfig(
            grid_step_m=10.0,
            cruise_nap_m=40.0,
            policy=RoutePolicy.LOW_EXPOSURE,
            risk_lambda=0.25,
        ),
        weather_snapshot=WeatherSnapshot(
            source="open-meteo",
            model="era5",
            grid_lat=52.01,
            grid_lon=4.36,
            start_utc="2024-06-01T00:00:00Z",
            end_utc="2024-06-01T23:00:00Z",
            wind_speed_mps=5.0,
            evidence_status=EvidenceStatus.OBSERVED,
        ),
        siting_config=SitingConfig(k_max=5),
        seed=3,
    )
    inputs = SimpleNamespace(scenario=scenario, case_id="delft_urban")
    ctx = SimpleNamespace(
        write_json=lambda name, value: written.append((name, value)),
        check_cancelled=lambda: None,
    )

    metrics = handlers._run_experiment_variant(
        ctx=ctx,
        name="selection_stability",
        params={"cruise_nap_m": 60.0, "wind_speed_mps": 10.0},
        inputs=inputs,
        bundle=make_case_bundle(),
        base_network=_make_network(40.0, 5.0),
        base_k=2,
        sla_s=1800.0,
        index=4,
    )

    assert len(captured) == 1
    route_config = captured[0]["route_config"]
    weather = captured[0]["weather"]
    assert route_config.cruise_nap_m == 60.0
    # 只改巡航高程，其余路由配置保持场景值
    assert route_config.grid_step_m == 10.0
    assert route_config.policy == RoutePolicy.LOW_EXPOSURE
    assert route_config.risk_lambda == 0.25
    assert weather.wind_speed_mps == 10.0
    # 只改风速，其余天气快照保持场景值；修改风速的变体必须标 assumed 且记录派生来源（D17.1）
    assert weather.source == "open-meteo"
    assert weather.model == "era5"
    assert weather.start_utc == "2024-06-01T00:00:00Z"
    assert weather.evidence_status == EvidenceStatus.ASSUMED
    assert weather.sha256 is None
    assert weather.derived_from_source == "open-meteo"
    assert weather.derived_from_sha256 is None
    # 场景快照本身不被修改
    assert scenario.weather_snapshot.evidence_status == EvidenceStatus.OBSERVED
    assert scenario.weather_snapshot.wind_speed_mps == 5.0
    assert scenario.route_config.cruise_nap_m == 40.0
    assert captured[0]["sla_s"] == 1800.0
    assert captured[0]["goods_mass_kg"] is None

    assert len(solved) == 1
    assert solved[0]["algorithm"] == SitingAlgorithm.MILP
    assert solved[0]["k"] == 2
    assert solved[0]["budget_assumed"] is None
    assert solved[0]["seed"] == 3
    assert solved[0]["siting_config"].k_max == 5
    assert solved[0]["network"] is captured_networks[0]

    assert metrics["cruise_nap_m"] == 60.0
    assert metrics["wind_speed_mps"] == 10.0
    assert metrics["selected_sites"] == ["site-A", "site-B"]
    assert metrics["coverage_ratio"] == pytest.approx(0.75)
    assert metrics["eligible_edge_count"] == 1
    assert metrics["optimality"] == "lexicographic_optimal"
    assert metrics["raw_optimality"] == "lexicographic_optimal"
    assert metrics["proven_optimal"] is False
    assert metrics["solver_status"] == int(SolverStatus.OPTIMAL)
    assert metrics["mip_gap"] == pytest.approx(0.0)
    # D17.1：变体结果写入完整 weather_snapshot（assumed）与 evidence_status
    assert metrics["evidence_status"] == "assumed"
    assert metrics["weather_snapshot"]["evidence_status"] == "assumed"
    assert metrics["weather_snapshot"]["wind_speed_mps"] == 10.0
    assert metrics["weather_snapshot"]["sha256"] is None
    assert metrics["weather_snapshot"]["derived_from_source"] == "open-meteo"
    assert metrics["weather_snapshot"]["derived_from_sha256"] is None
    assert metrics["network"]["network_id"] == "net-stability-60-10"
    assert metrics["network"]["eligible_edge_count"] == 1
    assert metrics["solution"]["selected_sites"] == ["site-A", "site-B"]
    assert metrics["solution"]["coverage_metrics"]["coverage_ratio"] == pytest.approx(0.75)
    assert metrics["solution"]["optimality"] == "lexicographic_optimal"
    assert written and written[0][0] == "subruns/004_selection_stability_alt60_wind10_network.json"
    assert written[1][0] == "subruns/004_selection_stability_alt60_wind10_solution.json"
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)


# --------------------------------------------------------------------- 聚合
def test_stability_summary_counts_frequency_over_successful_rows_only():
    rows = [
        _row(
            "selection_stability",
            "ok",
            {"selected_sites": ["A", "B"]},
            {"cruise_nap_m": 40.0, "wind_speed_mps": 5.0},
            "alt40_wind5",
        ),
        _row(
            "selection_stability",
            "ok",
            {"selected_sites": ["A", "C"]},
            {"cruise_nap_m": 40.0, "wind_speed_mps": 10.0},
            "alt40_wind10",
        ),
        _row(
            "selection_stability",
            "failed",
            {},
            {"cruise_nap_m": 60.0, "wind_speed_mps": 5.0},
            "alt60_wind5",
        ),
        # 其他实验的行（即使带 selected_sites）不参与稳定入选率
        _row("k_budget", "ok", {"selected_sites": ["Z"]}, {"k": 1}, "k1"),
    ]
    summary = handlers._selection_stability_summary(rows)

    assert summary["scenario_count"] == 2
    assert summary["failed_variant_count"] == 1
    assert summary["denominator"] == "successful_variants"
    # D17.1：声明网格完成度字段
    assert summary["declared_variant_count"] == 3
    assert summary["ok_count"] == 2
    assert summary["failed_count"] == 1
    assert summary["completeness"] == pytest.approx(2 / 3)
    assert "声明网格不完整" in summary["note"]
    assert "不能作全网格稳健性结论" in summary["note"]
    assert summary["selection_frequency"] == [
        {"candidate_id": "A", "count": 2, "frequency": 1.0},
        {"candidate_id": "B", "count": 1, "frequency": 0.5},
        {"candidate_id": "C", "count": 1, "frequency": 0.5},
    ]
    assert summary["stable_candidates"] == ["A"]
    assert summary["selection_frequency"][0]["frequency"] == 1.0
    assert summary["grid"] == {"cruise_nap_m": [40.0, 60.0], "wind_speed_mps": [5.0, 10.0]}
    assert "不是统计置信概率" in summary["definition"]
    assert "不是统计置信概率" in summary["note"]
    assert "失败变体" in summary["note"]
    # 全部 JSON 可序列化且有限
    json.dumps(summary, ensure_ascii=False, allow_nan=False)


def test_stability_summary_sorts_by_frequency_then_candidate_id():
    rows = [
        _row("selection_stability", "ok", {"selected_sites": ["C", "B"]}),
        _row("selection_stability", "ok", {"selected_sites": ["C", "B"]}),
        _row("selection_stability", "ok", {"selected_sites": ["C", "A"]}),
        _row("selection_stability", "ok", {"selected_sites": ["C", "D"]}),
    ]
    summary = handlers._selection_stability_summary(rows)
    assert summary["scenario_count"] == 4
    assert summary["declared_variant_count"] == 4
    assert summary["ok_count"] == 4
    assert summary["failed_count"] == 0
    assert summary["completeness"] == pytest.approx(1.0)
    assert "声明网格不完整" not in summary["note"]
    assert summary["selection_frequency"] == [
        {"candidate_id": "C", "count": 4, "frequency": 1.0},
        {"candidate_id": "B", "count": 2, "frequency": 0.5},
        {"candidate_id": "A", "count": 1, "frequency": 0.25},
        {"candidate_id": "D", "count": 1, "frequency": 0.25},
    ]
    assert summary["stable_candidates"] == ["C"]


def test_stability_summary_handles_all_failed_or_empty_rows():
    failed_rows = [
        _row("selection_stability", "failed", {}, {"cruise_nap_m": 40.0, "wind_speed_mps": 5.0}),
        _row("selection_stability", "failed", {}, {"cruise_nap_m": 60.0, "wind_speed_mps": 10.0}),
    ]
    summary = handlers._selection_stability_summary(failed_rows)
    assert summary["scenario_count"] == 0
    assert summary["failed_variant_count"] == 2
    assert summary["selection_frequency"] == []
    assert summary["stable_candidates"] == []
    assert summary["grid"] == {"cruise_nap_m": [40.0, 60.0], "wind_speed_mps": [5.0, 10.0]}

    empty = handlers._selection_stability_summary([])
    assert empty["scenario_count"] == 0
    assert empty["failed_variant_count"] == 0
    assert empty["declared_variant_count"] == 0
    assert empty["ok_count"] == 0
    assert empty["failed_count"] == 0
    assert empty["completeness"] == 0.0
    assert empty["selection_frequency"] == []
    assert empty["stable_candidates"] == []
    json.dumps(empty, ensure_ascii=False, allow_nan=False)


# ----------------------------------------------------------------- 端到端
def test_selection_stability_experiment_end_to_end_with_fakes(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths, scenario_id="scn-stability")
    bundle = make_case_bundle()
    solve_calls: list[dict] = []

    def fake_build_network(*args, **kwargs):
        route_config = args[7]
        weather = args[9]
        altitude = float(route_config.cruise_nap_m)
        wind = float(weather.wind_speed_mps)
        if altitude == 60.0 and wind == 10.0:
            raise RuntimeError("injected build failure")
        return _make_network(altitude, wind)

    def fake_solve(network, algorithm, k, siting_config, budget_assumed, seed):
        solve_calls.append({"k": k, "seed": seed, "algorithm": algorithm})
        wind = float(network.grid_meta["wind_speed_mps"])
        selected = ["site-A", "site-B"] if wind < 7.5 else ["site-A", "site-C"]
        return _make_solution(selected, coverage_ratio=0.5 + wind / 100.0)

    def forbidden(*args, **kwargs):  # pragma: no cover - selection_stability 不应调用仿真
        raise AssertionError("selection_stability must not call simulation services")

    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_buildings=lambda case_id: [],
                load_cells=lambda case_id: [],
            ),
            "lowair.routing.service": FakeModule(build_network=fake_build_network),
            "lowair.siting.service": FakeModule(solve=fake_solve),
            "lowair.simulation.service": FakeModule(
                generate_task_set=forbidden, simulate=forbidden
            ),
        }
    )

    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "exp-stability-1",
            "scenario_id": "scn-stability",
            "experiments": ["selection_stability"],
            "k_values": [2],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 9
    assert metrics["ok_count"] == 8
    assert metrics["infeasible_count"] == 0
    assert metrics["time_limited_count"] == 0
    assert metrics["failed_count"] == 1
    assert metrics["not_ok_count"] == 1
    assert metrics["experiment_kinds"] == {"selection_stability": "static_network"}
    assert metrics["base_k"] == 2

    # 成功 8 个场景：wind5（3 个）选 {A,B}；wind10 成功 2 个 + wind15（3 个）选 {A,C}
    expected_stability = {
        "selection_frequency": [
            {"candidate_id": "site-A", "count": 8, "frequency": 1.0},
            {"candidate_id": "site-C", "count": 5, "frequency": 0.625},
            {"candidate_id": "site-B", "count": 3, "frequency": 0.375},
        ],
        "stable_candidates": ["site-A"],
    }
    assert metrics["stability"]["scenario_count"] == 8
    assert metrics["stability"]["failed_variant_count"] == 1
    assert metrics["stability"]["declared_variant_count"] == 9
    assert metrics["stability"]["ok_count"] == 8
    assert metrics["stability"]["failed_count"] == 1
    assert metrics["stability"]["completeness"] == pytest.approx(8 / 9)
    assert "声明网格不完整" in metrics["stability"]["note"]
    assert "不能作全网格稳健性结论" in metrics["stability"]["note"]
    assert metrics["stability"]["selection_frequency"] == expected_stability["selection_frequency"]
    assert metrics["stability"]["stable_candidates"] == expected_stability["stable_candidates"]
    assert metrics["stability"]["grid"] == {
        "cruise_nap_m": [40.0, 60.0, 80.0],
        "wind_speed_mps": [5.0, 10.0, 15.0],
    }
    assert "不是统计置信概率" in metrics["stability"]["note"]

    payload = jsonio.read_json(paths.run_dir(job["run_id"]) / "experiment.json")
    assert payload["stability"] == metrics["stability"]
    rows = payload["rows"]
    assert [row["experiment"] for row in rows] == ["selection_stability"] * 9
    assert [row["variant_id"] for row in rows] == [
        "alt40_wind5",
        "alt40_wind10",
        "alt40_wind15",
        "alt60_wind5",
        "alt60_wind10",
        "alt60_wind15",
        "alt80_wind5",
        "alt80_wind10",
        "alt80_wind15",
    ]
    failed = [row for row in rows if row["status"] != "ok"]
    assert len(failed) == 1
    assert failed[0]["variant_id"] == "alt60_wind10"
    assert failed[0]["reason"]["code"] == "INTERNAL_ERROR"
    assert "injected build failure" in failed[0]["reason"]["message"]
    assert failed[0]["metrics"] == {}
    assert failed[0]["params"] == {"cruise_nap_m": 60.0, "wind_speed_mps": 10.0}

    ok_rows = [row for row in rows if row["status"] == "ok"]
    assert len(ok_rows) == 8
    for row in ok_rows:
        variant = row["metrics"]
        params = row["params"]
        assert variant["cruise_nap_m"] == params["cruise_nap_m"]
        assert variant["wind_speed_mps"] == params["wind_speed_mps"]
        assert variant["selected_sites"] in (["site-A", "site-B"], ["site-A", "site-C"])
        assert variant["coverage_ratio"] == pytest.approx(0.5 + params["wind_speed_mps"] / 100.0)
        assert variant["eligible_edge_count"] == 1
        assert variant["optimality"] == "lexicographic_optimal"
        assert variant["network"]["network_id"] == (
            f"net-stability-{params['cruise_nap_m']:g}-{params['wind_speed_mps']:g}"
        )
        assert variant["solution"]["selected_sites"] == variant["selected_sites"]

    # 每个成功变体用 base_k 求解（k_values[0] = 2），失败变体未到达求解
    assert len(solve_calls) == 8
    assert all(call["k"] == 2 for call in solve_calls)
    assert all(call["algorithm"] == SitingAlgorithm.MILP for call in solve_calls)
    assert all(call["seed"] == 0 for call in solve_calls)

    # 摘要与实际行数据一致：count 之和 = 成功行选中站数之和，frequency = count / scenario_count
    total_selected = sum(len(row["metrics"]["selected_sites"]) for row in ok_rows)
    assert sum(item["count"] for item in metrics["stability"]["selection_frequency"]) == total_selected
    for item in metrics["stability"]["selection_frequency"]:
        assert item["frequency"] == pytest.approx(item["count"] / metrics["stability"]["scenario_count"])


# ------------------------------------------------------------- 真实 Delft
@pytest.mark.skipif(
    bool(MISSING_REAL) or not DELFT_500_MANIFEST.is_file(),
    reason=f"real Delft 500m bundle/services unavailable: {MISSING_REAL}",
)
def test_selection_stability_on_real_delft_500m(client: TestClient, paths) -> None:
    scenario = client.post(
        "/api/v1/scenarios", json=_real_scenario_payload("delft_500m_v1", "ss-real-scn")
    )
    assert scenario.status_code == 201, scenario.text
    scenario_id = scenario.json()["scenario_id"]

    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "ss-real-exp",
            "scenario_id": scenario_id,
            "experiments": ["selection_stability"],
            "k_values": [2],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=900)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 9
    assert (
        metrics["ok_count"]
        + metrics["infeasible_count"]
        + metrics["time_limited_count"]
        + metrics["failed_count"]
        == 9
    )
    assert metrics["ok_count"] >= 1
    assert metrics["base_k"] == 2

    stability = metrics["stability"]
    assert stability["scenario_count"] == metrics["ok_count"]
    assert stability["declared_variant_count"] == 9
    assert stability["ok_count"] == metrics["ok_count"]
    assert stability["failed_variant_count"] == metrics["not_ok_count"]
    assert stability["failed_count"] == metrics["not_ok_count"]
    assert stability["completeness"] == pytest.approx(metrics["ok_count"] / 9)
    assert stability["grid"] == {
        "cruise_nap_m": [40.0, 60.0, 80.0],
        "wind_speed_mps": [5.0, 10.0, 15.0],
    }
    assert "不是统计置信概率" in stability["note"]

    payload = jsonio.read_json(paths.run_dir(job["run_id"]) / "experiment.json")
    assert payload["stability"] == stability
    rows = payload["rows"]
    assert len(rows) == 9
    assert [row["params"] for row in rows] == [
        {"cruise_nap_m": altitude, "wind_speed_mps": wind}
        for altitude in (40.0, 60.0, 80.0)
        for wind in (5.0, 10.0, 15.0)
    ]

    ok_rows = [row for row in rows if row["status"] == "ok"]
    failed_rows = [row for row in rows if row["status"] != "ok"]
    for row in failed_rows:
        # 失败变体如实记录原因并保留，不伪造指标
        assert row["reason"] and row["reason"].get("code"), row
        assert row["metrics"] == {}

    selected_total = 0
    counts: dict[str, int] = {}
    for row in ok_rows:
        variant = row["metrics"]
        params = row["params"]
        assert variant["cruise_nap_m"] == params["cruise_nap_m"]
        assert variant["wind_speed_mps"] == params["wind_speed_mps"]
        selected = variant["selected_sites"]
        assert isinstance(selected, list) and len(selected) <= 2
        assert 0.0 <= variant["coverage_ratio"] <= 1.0
        assert variant["coverage_ratio"] == pytest.approx(
            variant["solution"]["coverage_metrics"]["coverage_ratio"]
        )
        assert variant["eligible_edge_count"] >= 0
        assert variant["optimality"] is None or isinstance(variant["optimality"], str)
        if variant["optimality"] == "lexicographic_optimal":
            assert variant["mip_gap"] is not None and 0.0 <= variant["mip_gap"] <= 1.0
        selected_total += len(selected)
        for candidate_id in set(selected):
            counts[candidate_id] = counts.get(candidate_id, 0) + 1

    assert stability["scenario_count"] == len(ok_rows)
    assert sum(item["count"] for item in stability["selection_frequency"]) == selected_total
    frequencies = stability["selection_frequency"]
    assert {item["candidate_id"] for item in frequencies} == set(counts)
    assert {item["candidate_id"]: item["count"] for item in frequencies} == counts
    for item in frequencies:
        assert item["frequency"] == pytest.approx(counts[item["candidate_id"]] / len(ok_rows))
    assert [item["frequency"] for item in frequencies] == sorted(
        (item["frequency"] for item in frequencies), reverse=True
    )
    for left, right in zip(frequencies, frequencies[1:]):
        if left["frequency"] == right["frequency"]:
            assert left["candidate_id"] < right["candidate_id"]
    assert stability["stable_candidates"] == [
        item["candidate_id"] for item in frequencies if item["frequency"] == 1.0
    ]
    assert all(
        item["candidate_id"] in stability["stable_candidates"]
        for item in frequencies
        if item["frequency"] == 1.0
    )
    # stability 摘要保持 JSON 可序列化且有限（经 /runs 接口往返后无 NaN/Infinity）
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)
