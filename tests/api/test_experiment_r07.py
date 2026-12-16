"""R07 / D17 收尾：实验行结构、状态分类、天气 assumed、随机订单配对与动态停站。

覆盖：
- 13 类实验的 evidence_kind 映射齐全（含 random_orders_pairing=dynamic_simulation、
  service_target=recommendation）；
- 行结构统一 {experiment, variant_id, params, evidence_kind, status, reason, artifacts, metrics}，
  顶层计数 ok/infeasible/time_limited/failed，求 INFEASIBLE 不得记 ok，LIMIT_REACHED（非启发式）
  记 time_limited 且保留结果；启发式基线（random/greedy，status=1 编码“非最优”）仍算成功结果；
- _solution_summary 的 optimality/proven_optimal/solution_proof 来自 solution_proof；
- weather_levels / selection_stability 的天气变体：evidence_status=assumed、sha256=None、
  derived_from_source/derived_from_sha256 指向原观测，原场景不变；
- random_orders_pairing：10 个 seed（0..9）、确定性求解只做一次、配对差 milp-greedy、10 行齐全、
  paired_summary 分布；
- site_outage：base + 每站一行，基线/故障仿真同任务集，动态差值与受影响任务恢复指标；
- 导出 _metric_rows 增加 not_released 与 solution.optimality/proven_optimal。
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
    AircraftConfig,
    Assignment,
    CoverageMetrics,
    DecisionKind,
    DecisionResult,
    DemandCell,
    EvidenceStatus,
    ExposureMetrics,
    GeometryScreenStatus,
    GoodsConfig,
    ModelStatus,
    NetworkResult,
    Receiver,
    Route,
    RouteChecks,
    RouteConfig,
    RoutePolicy,
    ServiceEdge,
    ServiceMode,
    SimulationConfig,
    SimulationMetrics,
    SimulationResult,
    SitingAlgorithm,
    SitingConfig,
    Site,
    Solution,
    SolverStatus,
    Task,
    TaskSet,
    TaskStatus,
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
    "decide_outage",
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
        "coordinates": [[[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0], [0.0, 0.0]]],
    }


def _make_network() -> NetworkResult:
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
        route_id="route-1",
        from_id="site-1",
        to_id="rcv-1",
        polyline_rd_nap=[[0.0, 0.0, 18.0], [0.0, 0.0, 40.0], [50.0, 0.0, 40.0]],
        policy=RoutePolicy.SHORTEST,
        cruise_nap_m=40.0,
        horizontal_m=50.0,
        vertical_m=40.0,
        flight_s=80.0,
        exposure_metrics=ExposureMetrics(evaluated=False),
        checks=RouteChecks(),
        model_status=ModelStatus.FEASIBLE,
        evidence_status=EvidenceStatus.ASSUMED,
        input_hash=stable_hash("route-r07"),
    )
    edge = ServiceEdge(
        candidate_id="site-1",
        cell_id="cell-1",
        receiver_id="rcv-1",
        service_mode=ServiceMode.FLIGHT,
        outbound_id=route.route_id,
        return_id=route.route_id,
        delivery_s_without_queue=140.0,
        sortie_flight_s=80.0,
        eligible=True,
        reason_codes=[],
        input_hash=stable_hash("edge-r07"),
    )
    return NetworkResult(
        network_id="net-r07",
        scenario_id="scn-r07",
        case_id="delft_urban",
        candidates=[site],
        receivers=[receiver],
        cells=[cell],
        routes=[route],
        edges=[edge],
        grid_meta={"cruise_nap_m": 40.0},
        warnings=[],
        input_hash=stable_hash("network-r07"),
        runtime_ms=1.0,
    )


def _assignment(cell_id: str, site_id: str, weight: float = 10.0) -> Assignment:
    return Assignment(
        cell_id=cell_id,
        site_id=site_id,
        service_mode=ServiceMode.FLIGHT,
        delivery_s_without_queue=140.0,
        weight=weight,
    )


def _make_solution(
    selected_sites: list[str],
    *,
    algorithm: SitingAlgorithm = SitingAlgorithm.MILP,
    status: SolverStatus = SolverStatus.OPTIMAL,
    stage_status: dict | None = None,
    assignments: list[Assignment] | None = None,
    solution_id: str = "sol-r07",
    coverage_ratio: float | None = None,
    mip_gap: float | None = 0.0,
) -> Solution:
    coverage = (
        coverage_ratio
        if coverage_ratio is not None
        else (1.0 if selected_sites else 0.0)
    )
    if assignments is None:
        assignments = (
            [_assignment("cell-1", selected_sites[0])] if selected_sites else []
        )
    return Solution(
        solution_id=solution_id,
        algorithm=algorithm,
        selected_sites=list(selected_sites),
        assignments=list(assignments),
        objective={
            "coverage_ratio": coverage,
            "weighted_mean_delivery_s": 140.0,
            "weighted_service_time_s": 1400.0,
        },
        coverage_metrics=CoverageMetrics(
            total_weight=10.0,
            covered_weight=10.0 * coverage,
            coverage_ratio=coverage,
            uncovered_by_reason={},
            served_cell_count=1 if selected_sites and coverage > 0 else 0,
        ),
        status=status,
        solver_message="fake solver",
        mip_gap=mip_gap,
        dual_bound=-10000.0,
        runtime_ms=1.0,
        stage_status=dict(stage_status or {"optimality": "lexicographic_optimal"}),
        input_hash=stable_hash("fake-r07-solution", selected_sites, str(algorithm), int(status)),
    )


def _scenario(**overrides) -> SimpleNamespace:
    scenario = SimpleNamespace(
        scenario_id="scn-r07",
        route_config=RouteConfig(grid_step_m=10.0, cruise_nap_m=40.0),
        aircraft_config=AircraftConfig(
            template_id="demo",
            cruise_speed_mps=15.0,
            climb_rate_mps=3.0,
            descent_rate_mps=3.0,
            takeoff_s=30.0,
            landing_s=30.0,
            turnaround_s=120.0,
            loading_s=60.0,
            handover_s=60.0,
            endurance_s=1800.0,
            reserve_ratio=0.2,
            max_payload_kg=2.0,
            max_wind_mps=12.0,
            fleet_per_site=2,
        ),
        goods_config=GoodsConfig(
            reference_goods_id="parcel-small",
            mass_kg_assumed=0.8,
            volume_cm3_assumed=2000.0,
        ),
        weather_snapshot=WeatherSnapshot(
            source="open-meteo",
            model="era5",
            grid_lat=52.01,
            grid_lon=4.36,
            start_utc="2024-06-01T00:00:00Z",
            end_utc="2024-06-01T23:00:00Z",
            wind_speed_mps=5.0,
            sha256="a" * 64,
            evidence_status=EvidenceStatus.OBSERVED,
        ),
        siting_config=SitingConfig(k_max=5, candidate_cap=12),
        simulation_config=SimulationConfig(
            start_utc="2024-06-01T08:00:00Z", release_window_s=28800.0, fleet_per_site=2
        ),
        seed=3,
    )
    for key, value in overrides.items():
        setattr(scenario, key, value)
    return scenario


def _simulation_metrics(
    *,
    released: int = 10,
    not_released: int = 0,
    delivered: int = 8,
    on_time: int = 6,
    rejected: int = 0,
    overdue: int = 0,
    unfinished: int = 2,
    completion_rate: float = 0.8,
    on_time_rate: float = 0.6,
    mean_delivery_s: float | None = 300.0,
    p90_delivery_s: float | None = 500.0,
    peak_queue: int = 3,
    total_drones: int = 2,
) -> SimulationMetrics:
    return SimulationMetrics(
        released=released,
        not_released=not_released,
        delivered=delivered,
        on_time=on_time,
        rejected=rejected,
        overdue=overdue,
        unfinished=unfinished,
        local_delivered=0,
        flight_delivered=delivered,
        completion_rate=completion_rate,
        on_time_rate=on_time_rate,
        on_time_rate_of_delivered=on_time_rate,
        mean_delivery_s=mean_delivery_s,
        p90_delivery_s=p90_delivery_s,
        delivered_sample=delivered,
        total_drones=total_drones,
        peak_queue=peak_queue,
    )


def _sim_result(
    *,
    result_id: str,
    solution: Solution,
    task_set: TaskSet,
    metrics: SimulationMetrics,
    config: SimulationConfig,
    task_states: list[Task] | None = None,
) -> SimulationResult:
    return SimulationResult(
        result_id=result_id,
        solution_id=solution.solution_id,
        task_set_id=task_set.task_set_id,
        scenario_id="scn-r07",
        events=[],
        task_states=list(task_states or []),
        metrics=metrics,
        config=config,
        input_hash=stable_hash("sim-r07", result_id),
        runtime_ms=1.0,
        warnings=[],
    )


def _fake_base_modules(records: dict | None = None) -> dict:
    bundle = make_case_bundle()
    return {
        "lowair.case_bundles.service": FakeModule(
            load_bundle=lambda case_id: bundle,
            load_buildings=lambda case_id: [],
            load_cells=lambda case_id: [],
        ),
    }


# ------------------------------------------------------------------ 证据类型
def test_every_experiment_declares_evidence_kind():
    assert len(handlers.EXPERIMENTS) == 13
    assert set(handlers.EVIDENCE_KINDS) == set(handlers.EXPERIMENTS)
    allowed = {
        "static_network",
        "static_siting",
        "dynamic_simulation",
        "structural_validation",
        "recommendation",
    }
    assert set(handlers.EVIDENCE_KINDS.values()) <= allowed
    assert handlers.EVIDENCE_KINDS["k_budget"] == "static_siting"
    assert handlers.EVIDENCE_KINDS["siting_algorithms"] == "static_siting"
    for name in (
        "route_policies",
        "weather_levels",
        "goods_assumption",
        "missing_data_sensitivity",
        "altitude_levels",
        "selection_stability",
    ):
        assert handlers.EVIDENCE_KINDS[name] == "static_network"
    for name in (
        "demand_multiplier",
        "fixed_fleet_sensitivity",
        "random_orders_pairing",
        "site_outage",
    ):
        assert handlers.EVIDENCE_KINDS[name] == "dynamic_simulation"
    assert handlers.EVIDENCE_KINDS["service_target"] == "recommendation"
    assert "structural_validation" in handlers.EVIDENCE_KIND_NOTES
    for kind in allowed:
        assert handlers.EVIDENCE_KIND_NOTES[kind]


# ------------------------------------------------------ 解决方案证明/状态分类
def test_solution_summary_uses_solution_proof_and_never_overclaims():
    summary = handlers._solution_summary(_make_solution(["site-1"]))
    assert summary["optimality"] == "lexicographic_optimal"
    # 假解缺阶段 gap/verified：不能声称已证明最优
    assert summary["proven_optimal"] is False
    assert summary["solution_proof"] == {
        "optimality": "lexicographic_optimal",
        "proven_optimal": False,
        "stage_gaps": {"stage1": None, "stage2": None},
    }

    proven_stage = {
        "optimality": "lexicographic_optimal",
        "stage1.status_code": "0",
        "stage1.mip_gap": "0.0",
        "stage1.verified": "true",
        "stage2.status_code": "0",
        "stage2.mip_gap": "0.0",
        "stage2.verified": "true",
    }
    proven = handlers._solution_summary(
        _make_solution(["site-1"], stage_status=proven_stage)
    )
    assert proven["proven_optimal"] is True
    assert proven["solution_proof"]["proven_optimal"] is True
    assert proven["solution_proof"]["stage_gaps"] == {"stage1": 0.0, "stage2": 0.0}

    tolerance = handlers._solution_summary(
        _make_solution(
            ["site-1"],
            stage_status={**proven_stage, "optimality": "tolerance_optimal"},
        )
    )
    assert tolerance["optimality"] == "tolerance_optimal"
    assert tolerance["proven_optimal"] is False


def test_variant_status_classification_and_infeasible_not_ok():
    greedy = handlers._solution_summary(
        _make_solution(
            ["site-1"],
            algorithm=SitingAlgorithm.GREEDY,
            status=SolverStatus.LIMIT_REACHED,
            stage_status={"optimality": "heuristic_not_proven"},
            mip_gap=None,
        )
    )
    assert greedy["optimality"] == "heuristic_not_proven"
    assert greedy["proven_optimal"] is False
    # 启发式基线以 LIMIT_REACHED 编码“非最优”，属于成功结果，不记 time_limited
    assert handlers._variant_metrics_status({"greedy_solution": greedy})[0] == "ok"

    time_limited = handlers._solution_summary(
        _make_solution(
            ["site-1"],
            status=SolverStatus.LIMIT_REACHED,
            stage_status={"optimality": "time_limited_feasible"},
            mip_gap=0.1,
        )
    )
    status, reason = handlers._variant_metrics_status({"solution": time_limited})
    assert status == "time_limited"
    assert reason["code"] == "SOLVER_TIME_LIMITED"
    assert reason["solver_status"] == 1

    infeasible_solution = _make_solution(
        [],
        status=SolverStatus.INFEASIBLE,
        stage_status={"optimality": "infeasible"},
        assignments=[],
    )
    status, reason = handlers._variant_metrics_status(infeasible_solution)
    assert status == "infeasible"
    assert reason["code"] == "SOLVER_INFEASIBLE"
    assert reason["solver_status"] == 2
    # 指标里含 INFEASIBLE 方案摘要同样不得记 ok
    status, _ = handlers._variant_metrics_status(
        {"solution": handlers._solution_summary(infeasible_solution)}
    )
    assert status == "infeasible"

    empty = handlers._variant_metrics_status(
        {"infeasible": True, "infeasible_reason": "selected_site_count=0"}
    )
    assert empty[0] == "infeasible"
    assert empty[1]["code"] == "INFEASIBLE_EMPTY"


# -------------------------------------------------------------- 行结构/状态
def test_experiment_rows_have_unified_structure_and_artifacts(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths, scenario_id="scn-r07")
    network = _make_network()

    def fake_solve(network_arg, algorithm, k, siting_config, budget_assumed, seed):
        if k == 1:
            return _make_solution(["site-1"], solution_id="sol-k1")
        if k == 2:
            return _make_solution(
                [],
                status=SolverStatus.INFEASIBLE,
                stage_status={"optimality": "infeasible"},
                assignments=[],
                solution_id="sol-k2",
                coverage_ratio=0.0,
                mip_gap=None,
            )
        return _make_solution(
            ["site-1"],
            status=SolverStatus.LIMIT_REACHED,
            stage_status={"optimality": "time_limited_feasible"},
            mip_gap=0.2,
            solution_id="sol-k3",
        )

    patch_services(
        {
            **_fake_base_modules(),
            "lowair.routing.service": FakeModule(
                build_network=lambda *args, **kwargs: network
            ),
            "lowair.siting.service": FakeModule(solve=fake_solve),
        }
    )
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "r07-kbudget",
            "scenario_id": "scn-r07",
            "experiments": ["k_budget"],
            "k_values": [1, 2, 3],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 3
    assert metrics["ok_count"] == 1
    assert metrics["infeasible_count"] == 1
    assert metrics["time_limited_count"] == 1
    assert metrics["failed_count"] == 0
    assert metrics["not_ok_count"] == 2
    assert metrics["status_counts"] == {
        "ok": 1,
        "infeasible": 1,
        "time_limited": 1,
        "failed": 0,
    }
    assert metrics["experiment_kinds"] == {"k_budget": "static_siting"}
    assert "static_siting" in metrics["evidence_kind_notes"]

    run_dir = paths.run_dir(job["run_id"])
    payload = jsonio.read_json(run_dir / "experiment.json")
    assert payload["counts"] == metrics["status_counts"]
    assert payload["experiment_kinds"] == {"k_budget": "static_siting"}
    rows = payload["rows"]
    assert [row["variant_id"] for row in rows] == ["k1", "k2", "k3"]
    required_keys = {
        "experiment",
        "variant_id",
        "params",
        "evidence_kind",
        "status",
        "reason",
        "artifacts",
        "metrics",
    }
    for row in rows:
        assert required_keys <= set(row)
        assert row["evidence_kind"] == "static_siting"
        assert row["artifacts"], row
        assert any(name.endswith(".json") and name.startswith("subruns/") for name in row["artifacts"])
        for artifact in row["artifacts"]:
            assert (run_dir / artifact).is_file(), artifact

    k1, k2, k3 = rows
    assert k1["status"] == "ok" and k1["reason"] is None
    assert k1["metrics"]["status"] == 0
    assert k1["metrics"]["optimality"] == "lexicographic_optimal"
    assert "subruns/000_k_budget_k1_solution.json" in k1["artifacts"]
    assert "subruns/000_k_budget_k1.json" in k1["artifacts"]

    assert k2["status"] == "infeasible"
    assert k2["reason"]["code"] == "SOLVER_INFEASIBLE"
    assert k2["reason"]["solver_status"] == 2
    assert k2["metrics"]["status"] == 2
    assert k2["metrics"]["optimality"] == "no_solution"
    assert k2["metrics"]["proven_optimal"] is False

    assert k3["status"] == "time_limited"
    assert k3["reason"]["code"] == "SOLVER_TIME_LIMITED"
    # 限时可行不得丢结果
    assert k3["metrics"]["status"] == 1
    assert k3["metrics"]["optimality"] == "time_limited_feasible"
    assert k3["metrics"]["selected_sites"] == ["site-1"]
    assert k3["metrics"]["proven_optimal"] is False
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)


# ------------------------------------------------------------------- 天气变体
def test_weather_variants_are_assumed_and_point_to_original_source(monkeypatch):
    captured: list[WeatherSnapshot] = []
    written: list[tuple[str, object]] = []

    def fake_build_network(inputs, bundle, *, route_config=None, weather=None, goods_mass_kg=None, sla_s=3600.0):
        captured.append(weather)
        return _make_network()

    monkeypatch.setattr(handlers, "_build_network", fake_build_network)
    monkeypatch.setattr(
        handlers,
        "_solve",
        lambda network, algorithm, k, siting_config, budget_assumed, seed: _make_solution(
            ["site-1"]
        ),
    )
    scenario = _scenario()
    inputs = SimpleNamespace(scenario=scenario, case_id="delft_urban")
    ctx = SimpleNamespace(
        write_json=lambda name, value: written.append((name, value)),
        write_jsonl=lambda name, rows: written.append((name, rows)),
        check_cancelled=lambda: None,
    )
    artifacts: list[str] = []
    metrics = handlers._run_experiment_variant(
        ctx=ctx,
        name="weather_levels",
        params={"wind_speed_mps": 10.0},
        inputs=inputs,
        bundle=make_case_bundle(),
        base_network=_make_network(),
        base_k=2,
        sla_s=3600.0,
        index=0,
        artifacts=artifacts,
    )
    assert len(captured) == 1
    weather = captured[0]
    assert weather.wind_speed_mps == 10.0
    assert weather.evidence_status == EvidenceStatus.ASSUMED
    assert weather.sha256 is None
    assert weather.derived_from_source == "open-meteo"
    assert weather.derived_from_sha256 == "a" * 64
    assert weather.source == "open-meteo" and weather.model == "era5"

    snapshot = metrics["weather_snapshot"]
    assert snapshot["evidence_status"] == "assumed"
    assert snapshot["wind_speed_mps"] == 10.0
    assert snapshot["sha256"] is None
    assert snapshot["derived_from_source"] == "open-meteo"
    assert snapshot["derived_from_sha256"] == "a" * 64
    assert metrics["evidence_status"] == "assumed"
    assert metrics["weather_evidence_status"] == "assumed"

    # 原场景快照不被修改：仍是 observed 与原 sha256
    original = scenario.weather_snapshot
    assert original.evidence_status == EvidenceStatus.OBSERVED
    assert original.wind_speed_mps == 5.0
    assert original.sha256 == "a" * 64
    assert original.derived_from_source is None
    assert original.derived_from_sha256 is None

    assert artifacts == [
        "subruns/000_weather_levels_wind10_network.json",
        "subruns/000_weather_levels_wind10_solution.json",
    ]
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)


# ------------------------------------------------------- 随机订单配对（10 seed）
def test_random_orders_pairing_plan_has_ten_fixed_seeds():
    request = ExperimentRunRequest(
        client_request_id="ro-plan",
        scenario_id="scn-1",
        experiments=["random_orders_pairing"],
    )
    plan = handlers._experiment_plan(request)
    assert len(plan) == 10
    assert [variant_id for _, variant_id, _ in plan] == [f"seed{seed}" for seed in range(10)]
    assert [params["seed"] for _, _, params in plan] == list(range(10))
    assert all(name == "random_orders_pairing" for name, _, _ in plan)
    assert all(
        params["orders_per_100_residents_per_day"]
        == pytest.approx(handlers.DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY)
        for _, _, params in plan
    )
    assert handlers.RANDOM_ORDERS_PAIRING_SEEDS == tuple(range(10))


def test_random_orders_pairing_ten_seeds_paired_with_cached_solutions(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths, scenario_id="scn-r07")
    network = _make_network()
    solve_calls: list[tuple[str, int]] = []
    task_calls: list[int] = []
    simulate_calls: list[str] = []

    def fake_solve(network_arg, algorithm, k, siting_config, budget_assumed, seed):
        solve_calls.append((str(algorithm), int(k)))
        if algorithm == SitingAlgorithm.MILP:
            return _make_solution(
                ["site-1", "site-2"],
                algorithm=SitingAlgorithm.MILP,
                solution_id="sol-milp",
                assignments=[_assignment("cell-1", "site-1"), _assignment("cell-2", "site-2")],
                coverage_ratio=1.0,
            )
        return _make_solution(
            ["site-1"],
            algorithm=SitingAlgorithm.GREEDY,
            status=SolverStatus.LIMIT_REACHED,
            stage_status={"optimality": "heuristic_not_proven"},
            assignments=[_assignment("cell-1", "site-1")],
            solution_id="sol-greedy",
            coverage_ratio=0.5,
            mip_gap=None,
        )

    def fake_generate(scenario_id, case_id, cells, orders, seed_raw, mass, volume, window, sla):
        task_calls.append(int(seed_raw))
        return TaskSet(
            task_set_id=f"ts-seed{seed_raw}",
            scenario_id=str(scenario_id),
            case_id=str(case_id),
            tasks=[],
            params={"seed": int(seed_raw), "orders_per_100_residents_per_day": float(orders)},
            hash=stable_hash("r07-task-set", int(seed_raw)),
            generated_at="2026-06-01T00:00:00Z",
        )

    def fake_simulate(scenario_id, solution, network_arg, task_set, config, aircraft):
        simulate_calls.append(f"{solution.solution_id}:{task_set.task_set_id}")
        if solution.algorithm == SitingAlgorithm.MILP:
            metrics = _simulation_metrics(
                released=10,
                not_released=0,
                delivered=8,
                on_time=6,
                rejected=1,
                unfinished=1,
                completion_rate=0.8,
                on_time_rate=0.6,
                mean_delivery_s=300.0,
                p90_delivery_s=500.0,
                peak_queue=4,
                total_drones=2 * len(solution.selected_sites),
            )
        else:
            metrics = _simulation_metrics(
                released=10,
                not_released=0,
                delivered=5,
                on_time=3,
                rejected=1,
                unfinished=4,
                completion_rate=0.5,
                on_time_rate=0.3,
                mean_delivery_s=350.0,
                p90_delivery_s=600.0,
                peak_queue=6,
                total_drones=2 * len(solution.selected_sites),
            )
        return _sim_result(
            result_id=f"sim-{solution.solution_id}",
            solution=solution,
            task_set=task_set,
            metrics=metrics,
            config=config,
        )

    patch_services(
        {
            **_fake_base_modules(),
            "lowair.routing.service": FakeModule(
                build_network=lambda *args, **kwargs: network
            ),
            "lowair.siting.service": FakeModule(solve=fake_solve),
            "lowair.simulation.service": FakeModule(
                generate_task_set=fake_generate, simulate=fake_simulate
            ),
        }
    )
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "r07-random-orders",
            "scenario_id": "scn-r07",
            "experiments": ["random_orders_pairing"],
            "k_values": [2],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 10
    assert metrics["ok_count"] == 10
    assert metrics["failed_count"] == 0
    assert metrics["infeasible_count"] == 0
    assert metrics["time_limited_count"] == 0
    assert metrics["experiment_kinds"] == {
        "random_orders_pairing": "dynamic_simulation"
    }

    # 确定性求解只解一次 MILP + 一次 GREEDY，不随 10 个 seed 重复
    assert solve_calls == [("milp", 2), ("greedy", 2)]
    assert task_calls == list(range(10))
    assert len(simulate_calls) == 20
    assert all(task_set_id == f"ts-seed{index}" for index, task_set_id in enumerate(
        [call.split(":")[1] for call in simulate_calls[::2]]
    ))

    run_dir = paths.run_dir(job["run_id"])
    payload = jsonio.read_json(run_dir / "experiment.json")
    rows = payload["rows"]
    assert len(rows) == 10
    assert [row["variant_id"] for row in rows] == [f"seed{seed}" for seed in range(10)]
    assert [row["params"]["seed"] for row in rows] == list(range(10))
    for index, row in enumerate(rows):
        assert row["status"] == "ok", row
        assert row["evidence_kind"] == "dynamic_simulation"
        variant = row["metrics"]
        assert variant["seed"] == index
        assert variant["task_set_id"] == f"ts-seed{index}"
        assert variant["task_hash"] == stable_hash("r07-task-set", index)
        assert variant["task_count"] == 0
        assert variant["milp"]["completion_rate"] == pytest.approx(0.8)
        assert variant["milp"]["not_released"] == 0
        assert variant["greedy"]["completion_rate"] == pytest.approx(0.5)
        # 启发式 greedy（status=LIMIT_REACHED 编码非最优）不把行判成 time_limited
        assert variant["greedy_solution"]["optimality"] == "heuristic_not_proven"
        assert variant["greedy_solution"]["proven_optimal"] is False
        deltas = variant["deltas"]
        assert deltas["delivered"] == pytest.approx(3.0)
        assert deltas["completion_rate"] == pytest.approx(0.3)
        assert deltas["on_time_rate"] == pytest.approx(0.3)
        assert deltas["mean_delivery_s"] == pytest.approx(-50.0)
        assert deltas["p90_delivery_s"] == pytest.approx(-100.0)
        assert deltas["peak_queue"] == pytest.approx(-2.0)
        assert deltas["unfinished"] == pytest.approx(-3.0)
        assert deltas["rejected"] == pytest.approx(0.0)
        assert deltas["not_released"] == pytest.approx(0.0)
        assert variant["paired_delta"]["direction"] == "milp_minus_greedy"
        assert variant["paired_delta"]["metrics"] == deltas
        assert f"subruns/{index:03d}_random_orders_pairing_seed{index}_task_set.json" in row["artifacts"]
        assert f"subruns/{index:03d}_random_orders_pairing_seed{index}_solution_milp.json" in row["artifacts"]
        assert f"subruns/{index:03d}_random_orders_pairing_seed{index}_solution_greedy.json" in row["artifacts"]
        assert f"subruns/{index:03d}_random_orders_pairing_seed{index}_simulation_milp.json" in row["artifacts"]
        assert f"subruns/{index:03d}_random_orders_pairing_seed{index}_simulation_greedy.json" in row["artifacts"]
        for artifact in row["artifacts"]:
            assert (run_dir / artifact).is_file(), artifact

    summary = metrics["paired_summary"]
    assert summary == payload["paired_summary"]
    assert summary["declared_seed_count"] == 10
    assert summary["seed_count"] == 10
    assert summary["seeds"] == list(range(10))
    assert summary["row_count"] == 10
    assert summary["ok_count"] == 10
    assert summary["paired_delta_direction"] == "milp_minus_greedy"
    assert set(summary["task_hashes"]) == {str(seed) for seed in range(10)}
    cr = summary["metrics"]["completion_rate"]
    assert cr["milp"]["mean"] == pytest.approx(0.8)
    assert cr["milp"]["std"] == pytest.approx(0.0)
    assert cr["milp"]["min"] == pytest.approx(0.8)
    assert cr["milp"]["max"] == pytest.approx(0.8)
    assert cr["greedy"]["mean"] == pytest.approx(0.5)
    assert cr["paired_delta"]["mean"] == pytest.approx(0.3)
    assert cr["paired_delta"]["std"] == pytest.approx(0.0)
    delivered = summary["metrics"]["delivered"]["paired_delta"]
    assert delivered["mean"] == pytest.approx(3.0)
    assert delivered["min"] == pytest.approx(3.0)
    assert delivered["max"] == pytest.approx(3.0)
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)


# -------------------------------------------------------------- 动态停站实验
def _outage_fixture() -> dict:
    """两个站、两个 cell 的确定性假服务：site-a 故障可恢复细胞，site-b 故障不可恢复。"""
    base = _make_solution(
        ["site-a", "site-b"],
        solution_id="sol-base",
        assignments=[_assignment("cell-1", "site-a"), _assignment("cell-2", "site-b")],
        coverage_ratio=1.0,
    )

    def decide_outage(network, parent, site_id, siting_config, receiver_unavailable=False):
        if site_id == "site-a":
            derived = _make_solution(
                ["site-b"],
                solution_id="sol-out-a",
                assignments=[_assignment("cell-1", "site-b"), _assignment("cell-2", "site-b")],
                coverage_ratio=1.0,
            )
            deltas = {
                "recovered_cell_count": 1.0,
                "unrecoverable_cell_count": 0.0,
                "failed_site_assigned_cell_count": 1.0,
                "coverage_ratio_after": 1.0,
            }
            remaining = ["site-b"]
        else:
            derived = _make_solution(
                ["site-a"],
                solution_id="sol-out-b",
                assignments=[_assignment("cell-1", "site-a")],
                coverage_ratio=0.5,
            )
            deltas = {
                "recovered_cell_count": 0.0,
                "unrecoverable_cell_count": 1.0,
                "failed_site_assigned_cell_count": 1.0,
                "coverage_ratio_after": 0.5,
            }
            remaining = ["site-a"]
        return DecisionResult(
            decision_id=f"dec-{site_id}",
            kind=DecisionKind.OUTAGE,
            parent_solution_id=parent.solution_id,
            fixed_conditions={"remaining_sites": remaining, "failed_site": site_id},
            solution=derived,
            deltas=deltas,
            notes=[f"fake outage {site_id}"],
        )

    def generate_task_set(scenario_id, case_id, cells, orders, seed, mass, volume, window, sla):
        return TaskSet(
            task_set_id="ts-outage",
            scenario_id=str(scenario_id),
            case_id=str(case_id),
            tasks=[
                Task(
                    task_id="task-1",
                    cell_id="cell-1",
                    quantity=1,
                    volume_cm3=2000.0,
                    mass_kg_assumed=0.8,
                    release_s=0.0,
                    due_s=1800.0,
                    priority=1,
                ),
                Task(
                    task_id="task-2",
                    cell_id="cell-2",
                    quantity=1,
                    volume_cm3=2000.0,
                    mass_kg_assumed=0.8,
                    release_s=0.0,
                    due_s=1800.0,
                    priority=1,
                ),
            ],
            params={"orders_per_100_residents_per_day": float(orders)},
            hash=stable_hash("r07-outage-task-set"),
            generated_at="2026-06-01T00:00:00Z",
        )

    def simulate(scenario_id, solution, network, task_set, config, aircraft):
        mapping = {item.cell_id: item.site_id for item in solution.assignments}
        states: list[Task] = []
        for task in task_set.tasks:
            assigned = mapping.get(task.cell_id)
            states.append(
                Task(
                    task_id=task.task_id,
                    cell_id=task.cell_id,
                    quantity=task.quantity,
                    volume_cm3=task.volume_cm3,
                    mass_kg_assumed=task.mass_kg_assumed,
                    release_s=task.release_s,
                    due_s=task.due_s,
                    priority=task.priority,
                    assigned_site=assigned,
                    drone_id=None,
                    status=TaskStatus.DELIVERED if assigned else TaskStatus.UNFINISHED,
                )
            )
        delivered = sum(1 for state in states if state.status == TaskStatus.DELIVERED)
        total_tasks = len(states)
        total_drones = (
            sum(config.fleet_by_site.values())
            if config.fleet_by_site is not None
            else config.fleet_per_site * len(solution.selected_sites)
        )
        metrics = _simulation_metrics(
            released=total_tasks,
            not_released=0,
            delivered=delivered,
            on_time=delivered,
            rejected=0,
            overdue=0,
            unfinished=total_tasks - delivered,
            completion_rate=delivered / total_tasks if total_tasks else 0.0,
            on_time_rate=delivered / total_tasks if total_tasks else 0.0,
            mean_delivery_s=100.0 if delivered else None,
            p90_delivery_s=120.0 if delivered else None,
            peak_queue=2 if delivered == total_tasks else 1,
            total_drones=total_drones,
        )
        return SimulationResult(
            result_id=f"sim-{solution.solution_id}",
            solution_id=solution.solution_id,
            task_set_id=task_set.task_set_id,
            scenario_id=str(scenario_id),
            events=[],
            task_states=states,
            metrics=metrics,
            config=config,
            input_hash=stable_hash("sim-outage", solution.solution_id),
            runtime_ms=1.0,
            warnings=[],
        )

    return {"base": base, "decide_outage": decide_outage, "generate_task_set": generate_task_set, "simulate": simulate}


def test_site_outage_runs_base_and_per_site_dynamic_simulation(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths, scenario_id="scn-r07")
    network = _make_network()
    fixture = _outage_fixture()
    calls = {"solve": 0, "task_set": 0, "decision": 0, "simulate": 0}

    def fake_solve(network_arg, algorithm, k, siting_config, budget_assumed, seed):
        calls["solve"] += 1
        return fixture["base"]

    def wrapping_generate(*args, **kwargs):
        calls["task_set"] += 1
        return fixture["generate_task_set"](*args, **kwargs)

    def wrapping_decide(*args, **kwargs):
        calls["decision"] += 1
        return fixture["decide_outage"](*args, **kwargs)

    def wrapping_simulate(*args, **kwargs):
        calls["simulate"] += 1
        return fixture["simulate"](*args, **kwargs)

    patch_services(
        {
            **_fake_base_modules(),
            "lowair.routing.service": FakeModule(
                build_network=lambda *args, **kwargs: network
            ),
            "lowair.siting.service": FakeModule(solve=fake_solve),
            "lowair.decisions.service": FakeModule(decide_outage=wrapping_decide),
            "lowair.simulation.service": FakeModule(
                generate_task_set=wrapping_generate, simulate=wrapping_simulate
            ),
        }
    )
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "r07-site-outage",
            "scenario_id": "scn-r07",
            "experiments": ["site_outage"],
            "k_values": [2],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 3
    assert metrics["ok_count"] == 3
    assert metrics["failed_count"] == 0
    assert metrics["experiment_kinds"] == {"site_outage": "dynamic_simulation"}
    # 一份冻结任务集 + 基线求解一次 + base 与每站各一次仿真
    assert calls == {"solve": 1, "task_set": 1, "decision": 2, "simulate": 3}

    run_dir = paths.run_dir(job["run_id"])
    payload = jsonio.read_json(run_dir / "experiment.json")
    rows = payload["rows"]
    assert [row["variant_id"] for row in rows] == ["base", "outage_site-a", "outage_site-b"]
    assert all(row["status"] == "ok" for row in rows), rows
    assert all(row["evidence_kind"] == "dynamic_simulation" for row in rows)

    base_row, outage_a, outage_b = rows
    base_metrics = base_row["metrics"]
    assert base_metrics["selected_sites"] == ["site-a", "site-b"]
    assert base_metrics["simulation"]["total_drones"] == 4
    assert base_metrics["simulation"]["completion_rate"] == pytest.approx(1.0)
    assert base_metrics["simulation"]["not_released"] == 0
    assert base_metrics["task_set_id"] == "ts-outage"
    assert "subruns/000_site_outage_base_task_set.json" in base_row["artifacts"]
    assert "subruns/000_site_outage_base_solution.json" in base_row["artifacts"]
    assert "subruns/000_site_outage_base_simulation.json" in base_row["artifacts"]
    assert "subruns/000_site_outage_base_events.jsonl" in base_row["artifacts"]
    for artifact in base_row["artifacts"]:
        assert (run_dir / artifact).is_file(), artifact

    a = outage_a["metrics"]
    assert a["site_id"] == "site-a"
    assert a["remaining_sites"] == ["site-b"]
    assert a["remaining_site_count"] == 1
    assert a["fleet"]["fleet_per_site"] == 2
    assert a["fleet"]["original_total_drones"] == 4
    assert a["fleet"]["remaining_total_drones"] == 2
    assert a["fleet"]["drones_migrated"] == 0
    assert a["fleet"]["remaining_fleet_by_site"] == {"site-b": 2}
    assert a["static_deltas"]["recovered_cell_count"] == pytest.approx(1.0)
    assert a["recovered_cell_count"] == pytest.approx(1.0)
    assert a["unrecoverable_cell_count"] == pytest.approx(0.0)
    assert a["affected_cells"] == ["cell-1"]
    assert a["affected_tasks"] == 1
    assert a["recovered_tasks"] == 1
    assert a["recovered_ratio"] == pytest.approx(1.0)
    assert a["baseline_metrics"]["completion_rate"] == pytest.approx(1.0)
    assert a["simulation_metrics"]["completion_rate"] == pytest.approx(1.0)
    assert a["deltas"]["completion_rate"] == pytest.approx(0.0)
    assert a["deltas"]["delivered"] == pytest.approx(0.0)
    assert a["deltas"]["not_released"] == pytest.approx(0.0)
    assert a["deltas"]["rejected"] == pytest.approx(0.0)
    assert "subruns/001_site_outage_outage_site-a_decision.json" in outage_a["artifacts"]
    assert "subruns/001_site_outage_outage_site-a_solution.json" in outage_a["artifacts"]
    assert "subruns/001_site_outage_outage_site-a_simulation.json" in outage_a["artifacts"]
    assert "subruns/001_site_outage_outage_site-a_events.jsonl" in outage_a["artifacts"]
    # 故障行 artifacts 同时列出其对比所引用的基线文件（task_set/base 方案与仿真）
    assert "subruns/000_site_outage_base_task_set.json" in outage_a["artifacts"]
    assert "subruns/000_site_outage_base_simulation.json" in outage_a["artifacts"]
    for artifact in outage_a["artifacts"]:
        assert (run_dir / artifact).is_file(), artifact

    b = outage_b["metrics"]
    assert b["remaining_sites"] == ["site-a"]
    assert b["fleet"]["remaining_total_drones"] == 2
    assert b["recovered_cell_count"] == pytest.approx(0.0)
    assert b["unrecoverable_cell_count"] == pytest.approx(1.0)
    assert b["affected_tasks"] == 1
    assert b["recovered_tasks"] == 0
    assert b["recovered_ratio"] == pytest.approx(0.0)
    assert b["simulation_metrics"]["completion_rate"] == pytest.approx(0.5)
    assert b["deltas"]["completion_rate"] == pytest.approx(-0.5)
    assert b["deltas"]["on_time_rate"] == pytest.approx(-0.5)
    assert b["deltas"]["delivered"] == pytest.approx(-1.0)
    assert b["deltas"]["unfinished"] == pytest.approx(1.0)
    assert b["deltas"]["peak_queue"] == pytest.approx(-1.0)
    assert b["deltas"]["overdue"] == pytest.approx(0.0)
    assert b["deltas"]["rejected"] == pytest.approx(0.0)
    assert b["deltas"]["not_released"] == pytest.approx(0.0)
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)


# --------------------------------------------------------------------- 导出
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
            "start_utc": "2024-06-01T08:00:00Z",
            "end_utc": "2024-06-01T23:00:00Z",
            "wind_speed_mps": 5.0,
            "evidence_status": "observed",
        },
        "siting_config": {"k_max": 4, "candidate_cap": 12},
        "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        "seed": 0,
    }


@pytest.mark.skipif(
    bool(MISSING_REAL) or not DELFT_500_MANIFEST.is_file(),
    reason=f"real Delft 500m bundle/services unavailable: {MISSING_REAL}",
)
def test_random_orders_pairing_and_site_outage_on_real_delft_500m(
    client: TestClient, paths
) -> None:
    scenario = client.post(
        "/api/v1/scenarios",
        json=_real_scenario_payload("delft_500m_v1", "r07-real-scn"),
    )
    assert scenario.status_code == 201, scenario.text
    scenario_id = scenario.json()["scenario_id"]
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "r07-real-exp",
            "scenario_id": scenario_id,
            "experiments": ["random_orders_pairing", "site_outage"],
            "k_values": [2],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=900)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["failed_count"] == 0
    assert metrics["infeasible_count"] == 0
    assert metrics["time_limited_count"] == 0
    run_dir = paths.run_dir(job["run_id"])
    payload = jsonio.read_json(run_dir / "experiment.json")
    rows = payload["rows"]
    random_rows = [row for row in rows if row["experiment"] == "random_orders_pairing"]
    outage_rows = [row for row in rows if row["experiment"] == "site_outage"]
    assert metrics["row_count"] == len(rows) == 10 + len(outage_rows)
    assert len(random_rows) == 10
    assert [row["variant_id"] for row in random_rows] == [f"seed{seed}" for seed in range(10)]
    assert all(row["status"] == "ok" for row in rows), rows
    assert metrics["ok_count"] == metrics["row_count"]

    # 随机订单配对：10 个 seed 都保留 task_set_id/task_hash 与配对差
    hashes: set[str] = set()
    for seed, row in enumerate(random_rows):
        variant = row["metrics"]
        assert variant["seed"] == seed
        assert variant["task_set_id"]
        assert variant["task_hash"]
        hashes.add(variant["task_hash"])
        assert set(variant["deltas"]) >= {
            "delivered",
            "completion_rate",
            "on_time_rate",
            "mean_delivery_s",
            "p90_delivery_s",
            "peak_queue",
            "unfinished",
            "rejected",
            "not_released",
        }
        for artifact in row["artifacts"]:
            assert (run_dir / artifact).is_file(), artifact
    assert len(hashes) >= 2
    summary = metrics["paired_summary"]
    assert summary["seed_count"] == 10
    assert summary["ok_count"] == 10
    assert summary["seeds"] == list(range(10))
    assert len(summary["task_hashes"]) == 10
    for metric_name in ("completion_rate", "on_time_rate", "p90_delivery_s", "not_released"):
        stats = summary["metrics"][metric_name]
        assert stats["milp"]["mean"] is not None
        assert stats["greedy"]["mean"] is not None
        assert stats["paired_delta"]["mean"] is not None
        assert stats["paired_delta"]["std"] is not None

    # 停站（动态）：base + 每站一行，同任务集基线/故障仿真
    base_row = outage_rows[0]
    assert base_row["variant_id"] == "base"
    base_metrics = base_row["metrics"]
    base_sites = base_metrics["selected_sites"]
    assert 1 <= len(base_sites) <= 2
    assert base_metrics["task_set_id"]
    assert base_metrics["simulation"] is not None
    assert base_row["artifacts"]
    assert any(name.endswith("_task_set.json") for name in base_row["artifacts"])
    assert any(name.endswith("_simulation.json") for name in base_row["artifacts"])
    assert any(name.endswith("_events.jsonl") for name in base_row["artifacts"])
    assert base_metrics["simulation"]["total_drones"] == 2 * len(base_sites)
    assert len(outage_rows) == 1 + len(base_sites)
    for site_id, row in zip(base_sites, outage_rows[1:]):
        assert row["variant_id"] == f"outage_{site_id}"
        assert row["status"] == "ok", row
        variant = row["metrics"]
        assert variant["site_id"] == site_id
        assert variant["remaining_sites"] == [site for site in base_sites if site != site_id]
        assert variant["fleet"]["drones_migrated"] == 0
        assert variant["fleet"]["original_total_drones"] == 2 * len(base_sites)
        assert variant["fleet"]["remaining_total_drones"] == 2 * len(variant["remaining_sites"])
        assert variant["simulation_metrics"]["total_drones"] == variant["fleet"]["remaining_total_drones"]
        assert 0.0 <= variant["simulation_metrics"]["completion_rate"] <= 1.0
        assert 0.0 <= variant["simulation_metrics"]["on_time_rate"] <= 1.0
        assert variant["deltas"]["completion_rate"] == pytest.approx(
            variant["simulation_metrics"]["completion_rate"]
            - variant["baseline_metrics"]["completion_rate"]
        )
        assert variant["affected_tasks"] >= variant["recovered_tasks"] >= 0
        if variant["affected_tasks"] > 0:
            assert variant["recovered_ratio"] == pytest.approx(
                variant["recovered_tasks"] / variant["affected_tasks"]
            )
        for artifact in row["artifacts"]:
            assert (run_dir / artifact).is_file(), artifact
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)


def test_export_metric_rows_include_not_released_and_solution_proof():
    from lowair.exports.builder import _metric_rows

    rows = _metric_rows(
        "sim-run",
        {
            "result_id": "SIM-1",
            "metrics": {
                "released": 10,
                "not_released": 2,
                "delivered": 8,
                "completion_rate": 0.8,
                "on_time_rate": 0.6,
                "unfinished": 0,
            },
            "solution": {
                "optimality": "lexicographic_optimal",
                "proven_optimal": True,
            },
        },
    )
    by_name = {(name, value) for _, name, value in rows}
    assert ("simulation.not_released", 2) in by_name
    assert ("simulation.released", 10) in by_name
    assert ("solution.optimality", "lexicographic_optimal") in by_name
    assert ("solution.proven_optimal", True) in by_name
