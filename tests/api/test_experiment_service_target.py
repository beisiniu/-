"""服务达标推荐实验 service_target（D17.4 / 任务书 §6）。

覆盖：
- 请求字段与校验：k_values 1..6（默认 [1,2,3]）、fleet_values 正整数（默认 [2,4,8]）、
  组合数超过 max_combos（默认 16）或取值越界 → 422 VALIDATION_ERROR；
- D11 商/余数分配（含 F%n、selected_site_count < K 时仍分配 F 架）；
- 每组合 MILP 求解 + 同一冻结任务集仿真（保存到 run 根目录 task_set.json）；
- meets_target / qualified / all_failed_target；
- Pareto 前沿：严格支配才剔除，完全相等都保留；
- infeasible 组合（空站点/求解器 INFEASIBLE）记 infeasible 且不仿真；
- 结果含 service_target 汇总、task_set_id/hash、行 artifacts。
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
    TaskSet,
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
        route_id="route-st",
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
        input_hash=stable_hash("route-st"),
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
        input_hash=stable_hash("edge-st"),
    )
    return NetworkResult(
        network_id="net-st",
        scenario_id="scn-st",
        case_id="delft_urban",
        candidates=[site],
        receivers=[receiver],
        cells=[cell],
        routes=[route],
        edges=[edge],
        grid_meta={"cruise_nap_m": 40.0},
        warnings=[],
        input_hash=stable_hash("network-st"),
        runtime_ms=1.0,
    )


def _make_solution(
    selected_sites: list[str],
    *,
    status: SolverStatus = SolverStatus.OPTIMAL,
    stage_status: dict | None = None,
    solution_id: str | None = None,
    k: int | None = None,
) -> Solution:
    assignments = [
        Assignment(
            cell_id=f"cell-{index}",
            site_id=site_id,
            service_mode=ServiceMode.FLIGHT,
            delivery_s_without_queue=140.0,
            weight=10.0,
        )
        for index, site_id in enumerate(selected_sites, start=1)
    ]
    coverage = 1.0 if selected_sites else 0.0
    return Solution(
        solution_id=solution_id or f"sol-{'-'.join(selected_sites) or 'empty'}",
        algorithm=SitingAlgorithm.MILP,
        selected_sites=list(selected_sites),
        assignments=assignments,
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
            served_cell_count=len(assignments),
        ),
        status=status,
        solver_message="fake solver",
        mip_gap=0.0 if status == SolverStatus.OPTIMAL else None,
        dual_bound=-10000.0 if status == SolverStatus.OPTIMAL else None,
        runtime_ms=1.0,
        stage_status=dict(
            stage_status
            or (
                {"optimality": "lexicographic_optimal"}
                if status == SolverStatus.OPTIMAL
                else {"optimality": "infeasible"}
            )
        ),
        input_hash=stable_hash("fake-st-solution", selected_sites, int(status)),
        k=k,
    )


def _scenario() -> SimpleNamespace:
    return SimpleNamespace(
        scenario_id="scn-st",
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
            evidence_status=EvidenceStatus.OBSERVED,
        ),
        siting_config=SitingConfig(k_max=6, candidate_cap=12),
        simulation_config=SimulationConfig(
            start_utc="2024-06-01T08:00:00Z", release_window_s=28800.0, fleet_per_site=2
        ),
        seed=0,
    )


def _sim_metrics(
    *,
    completion_rate: float,
    on_time_rate: float,
    peak_queue: int,
    p90_delivery_s: float,
    total_drones: int,
    released: int = 10,
    not_released: int = 1,
) -> SimulationMetrics:
    delivered = round(completion_rate * released)
    on_time = round(on_time_rate * released)
    return SimulationMetrics(
        released=released,
        not_released=not_released,
        delivered=delivered,
        on_time=on_time,
        rejected=0,
        overdue=1,
        unfinished=released - delivered,
        local_delivered=0,
        flight_delivered=delivered,
        completion_rate=completion_rate,
        on_time_rate=on_time_rate,
        on_time_rate_of_delivered=on_time_rate,
        mean_delivery_s=300.0,
        p90_delivery_s=p90_delivery_s,
        delivered_sample=delivered,
        total_drones=total_drones,
        peak_queue=peak_queue,
    )


def _synthetic_row(
    variant_id: str,
    params: dict,
    metrics: dict | None,
    status: str = "ok",
) -> dict:
    return {
        "experiment": "service_target",
        "variant_id": variant_id,
        "params": params,
        "evidence_kind": "recommendation",
        "status": status,
        "reason": None if status == "ok" else {"code": "X", "message": "injected"},
        "artifacts": [],
        "metrics": metrics or {},
    }


# ------------------------------------------------------------------ 计划/校验
def test_service_target_plan_defaults_and_custom_grid():
    request = ExperimentRunRequest(
        client_request_id="st-plan",
        scenario_id="scn-1",
        experiments=["service_target"],
    )
    assert request.fleet_values == []
    assert request.max_combos == 16
    assert request.target_completion_rate is None
    assert request.target_on_time_rate is None
    plan = handlers._experiment_plan(request)
    assert [(name, variant_id) for name, variant_id, _ in plan] == [
        ("service_target", f"k{k}_f{fleet}")
        for k in (1, 2, 3)
        for fleet in (2, 4, 8)
    ]
    assert [(params["k"], params["fleet"]) for _, _, params in plan] == [
        (k, fleet) for k in (1, 2, 3) for fleet in (2, 4, 8)
    ]
    assert all("商/余数" in params["note"] for _, _, params in plan)

    custom = ExperimentRunRequest(
        client_request_id="st-plan-custom",
        scenario_id="scn-1",
        experiments=["service_target"],
        k_values=[2, 1, 2],
        fleet_values=[4, 2, 4],
    )
    plan_custom = handlers._experiment_plan(custom)
    # 去重保序
    assert [variant_id for _, variant_id, _ in plan_custom] == ["k2_f4", "k2_f2", "k1_f4", "k1_f2"]

    with pytest.raises(Exception):
        ExperimentRunRequest(
            client_request_id="st-plan-budget",
            scenario_id="scn-1",
            experiments=["service_target"],
            k_values=[1, 2, 3, 4],
            fleet_values=[2, 4, 8],
            max_combos=10,
        )
    with pytest.raises(Exception):
        ExperimentRunRequest(
            client_request_id="st-plan-k0",
            scenario_id="scn-1",
            experiments=["service_target"],
            k_values=[0],
        )
    with pytest.raises(Exception):
        ExperimentRunRequest(
            client_request_id="st-plan-k7",
            scenario_id="scn-1",
            experiments=["service_target"],
            k_values=[7],
        )
    with pytest.raises(Exception):
        ExperimentRunRequest(
            client_request_id="st-plan-f0",
            scenario_id="scn-1",
            experiments=["service_target"],
            fleet_values=[0],
        )
    with pytest.raises(Exception):
        ExperimentRunRequest(
            client_request_id="st-plan-target",
            scenario_id="scn-1",
            experiments=["service_target"],
            target_completion_rate=1.5,
        )
    with pytest.raises(Exception):
        ExperimentRunRequest(
            client_request_id="st-plan-target2",
            scenario_id="scn-1",
            experiments=["service_target"],
            target_on_time_rate=-0.1,
        )
    # 非 service_target 请求不受影响（旧客户端 k_values 含 0/5 仍可提交，交由变体行失败）
    legacy = ExperimentRunRequest(
        client_request_id="st-plan-legacy",
        scenario_id="scn-1",
        experiments=["fixed_fleet_sensitivity"],
        k_values=[1, 0, 5],
    )
    assert legacy.k_values == [1, 0, 5]


def test_service_target_invalid_grid_returns_422(client: TestClient) -> None:
    cases = [
        {
            "experiments": ["service_target"],
            "k_values": [1, 2, 3, 4],
            "fleet_values": [2, 4, 8],
            "max_combos": 10,
        },
        {"experiments": ["service_target"], "k_values": [0]},
        {"experiments": ["service_target"], "k_values": [7]},
        {"experiments": ["service_target"], "fleet_values": [0]},
        {"experiments": ["service_target"], "target_completion_rate": 1.2},
        {"experiments": ["service_target"], "target_on_time_rate": -0.1},
    ]
    for index, extra in enumerate(cases):
        payload = {
            "client_request_id": f"st-422-{index}",
            "scenario_id": "scn-does-not-matter-yet",
            **extra,
        }
        response = client.post("/api/v1/experiment-runs", json=payload)
        assert response.status_code == 422, (index, response.text)
        body = response.json()
        assert body["code"] == "VALIDATION_ERROR"
        assert body["retryable"] is False

    # 边界：3×3=9 ≤ max_combos=9 通过请求校验（随后因场景不存在返回 404，不是 422）
    ok = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "st-422-ok",
            "scenario_id": "scn-does-not-matter-yet",
            "experiments": ["service_target"],
            "max_combos": 9,
        },
    )
    assert ok.status_code == 404, ok.text


# --------------------------------------------------------------- 分配/Pareto
def test_fleet_allocation_quotient_remainder_rule():
    assert handlers._allocate_fleet_by_remainder(4, ["site-b", "site-a"]) == {
        "site-a": 2,
        "site-b": 2,
    }
    assert handlers._allocate_fleet_by_remainder(5, ["site-b", "site-a"]) == {
        "site-a": 3,
        "site-b": 2,
    }
    assert handlers._allocate_fleet_by_remainder(2, ["site-c", "site-a"]) == {
        "site-a": 1,
        "site-c": 1,
    }
    assert handlers._allocate_fleet_by_remainder(2, ["site-a"]) == {"site-a": 2}
    assert handlers._allocate_fleet_by_remainder(2, ["site-a", "site-b", "site-c"]) == {
        "site-a": 1,
        "site-b": 1,
        "site-c": 0,
    }
    assert handlers._allocate_fleet_by_remainder(2, []) == {}


def _combo_metrics(
    k: int,
    sites: int,
    total_fleet: int,
    *,
    completion_rate: float,
    on_time_rate: float,
    peak_queue: int,
    meets_target: bool | None,
) -> dict:
    return {
        "k": k,
        "selected_site_count": sites,
        "selected_sites": [f"site-{index}" for index in range(sites)],
        "total_fleet": total_fleet,
        "fleet_allocation": {"site-0": total_fleet},
        "coverage_ratio": 1.0,
        "completion_rate": completion_rate,
        "on_time_rate": on_time_rate,
        "p90_delivery_s": 400.0,
        "unfinished": 2,
        "not_released": 1,
        "peak_queue": peak_queue,
        "optimality": "lexicographic_optimal",
        "proven_optimal": False,
        "meets_target": meets_target,
        "solution": {"solution_id": f"sol-{k}"},
        "simulation_result_id": f"sim-{k}",
    }


def test_service_target_summary_pareto_and_targets():
    rows = [
        _synthetic_row(
            "k1_f2",
            {"k": 1, "fleet": 2},
            _combo_metrics(1, 1, 2, completion_rate=0.5, on_time_rate=0.4, peak_queue=5, meets_target=False),
        ),
        _synthetic_row(
            "k1_f4",
            {"k": 1, "fleet": 4},
            _combo_metrics(1, 1, 4, completion_rate=0.7, on_time_rate=0.5, peak_queue=4, meets_target=False),
        ),
        _synthetic_row(
            "k2_f4",
            {"k": 2, "fleet": 4},
            _combo_metrics(2, 2, 4, completion_rate=0.8, on_time_rate=0.8, peak_queue=2, meets_target=True),
        ),
        # 与 k2_f4 目标向量完全相等：无严格支配，应都保留在前沿
        _synthetic_row(
            "k2_f4b",
            {"k": 2, "fleet": 4},
            _combo_metrics(2, 2, 4, completion_rate=0.8, on_time_rate=0.8, peak_queue=2, meets_target=True),
        ),
        # 被 k2_f4 严格支配（覆盖/准时更高、排队更少、机队相同、站数更少）
        _synthetic_row(
            "k3_f4",
            {"k": 3, "fleet": 4},
            _combo_metrics(3, 3, 4, completion_rate=0.6, on_time_rate=0.6, peak_queue=4, meets_target=False),
        ),
        _synthetic_row(
            "k5_f2", {"k": 5, "fleet": 2}, {"k": 5, "infeasible": True}, status="infeasible"
        ),
        _synthetic_row("k6_f4", {"k": 6, "fleet": 4}, {}, status="failed"),
    ]
    summary = handlers._service_target_summary(
        rows, target_completion_rate=0.75, target_on_time_rate=None
    )
    assert [item["variant_id"] for item in summary["combos"]] == [
        "k1_f2",
        "k1_f4",
        "k2_f4",
        "k2_f4b",
        "k3_f4",
        "k5_f2",
        "k6_f4",
    ]
    assert summary["pareto_front"] == ["k1_f2", "k1_f4", "k2_f4", "k2_f4b"]
    assert summary["qualified"] == ["k2_f4", "k2_f4b"]
    assert summary["all_failed_target"] is False
    assert summary["targets"] == {"completion_rate": 0.75, "on_time_rate": None}
    assert "仅对所枚举组合、选址方法与机队分配规则负责" in summary["note"]
    assert "不宣称全局联合最优" in summary["note"]
    assert "无成本来源不比较货币成本" in summary["note"]
    assert "严格支配" in summary["pareto_definition"]
    assert "都保留在前沿" in summary["pareto_definition"]
    json.dumps(summary, ensure_ascii=False, allow_nan=False)

    # 所有组合未达标：all_failed_target=True 且说明诚实
    failed = handlers._service_target_summary(
        [
            _synthetic_row(
                "k1_f2",
                {"k": 1, "fleet": 2},
                _combo_metrics(1, 1, 2, completion_rate=0.5, on_time_rate=0.4, peak_queue=5, meets_target=False),
            )
        ],
        target_completion_rate=0.9,
        target_on_time_rate=None,
    )
    assert failed["qualified"] == []
    assert failed["all_failed_target"] is True
    assert "无达标组合" in failed["note"]

    # 未设置目标：meets_target=None，不误报 all_failed_target
    no_targets = handlers._service_target_summary(
        [
            _synthetic_row(
                "k1_f2",
                {"k": 1, "fleet": 2},
                _combo_metrics(1, 1, 2, completion_rate=0.5, on_time_rate=0.4, peak_queue=5, meets_target=None),
            )
        ],
        target_completion_rate=None,
        target_on_time_rate=None,
    )
    assert no_targets["qualified"] == []
    assert no_targets["all_failed_target"] is False
    assert "未设置服务目标" in no_targets["note"]
    assert no_targets["pareto_front"] == ["k1_f2"]


# --------------------------------------------------------- 端到端（假服务）
def _fake_sim_table() -> dict[tuple[int, int], dict]:
    return {
        (1, 2): {"completion_rate": 0.5, "on_time_rate": 0.4, "peak_queue": 5, "p90_delivery_s": 600.0},
        (1, 4): {"completion_rate": 0.7, "on_time_rate": 0.5, "peak_queue": 4, "p90_delivery_s": 550.0},
        (2, 2): {"completion_rate": 0.8, "on_time_rate": 0.7, "peak_queue": 3, "p90_delivery_s": 400.0},
        (2, 4): {"completion_rate": 0.8, "on_time_rate": 0.9, "peak_queue": 2, "p90_delivery_s": 350.0},
    }


def _fake_sim_modules(records: dict) -> dict:
    bundle = make_case_bundle()

    def generate_task_set(scenario_id, case_id, cells, orders, seed, mass, volume, window, sla):
        records.setdefault("task_sets", []).append(
            {"scenario_id": scenario_id, "seed": seed, "orders": orders, "window": window, "sla": sla}
        )
        return TaskSet(
            task_set_id="ts-st",
            scenario_id=str(scenario_id),
            case_id=str(case_id),
            tasks=[],
            params={"orders_per_100_residents_per_day": float(orders)},
            hash="c" * 64,
            generated_at="2026-06-01T00:00:00Z",
        )

    def simulate(scenario_id, solution, network, task_set, config, aircraft):
        records.setdefault("simulations", []).append(
            {
                "solution_id": solution.solution_id,
                "selected_sites": list(solution.selected_sites),
                "sim_config": config,
                "aircraft_config": aircraft,
                "task_set_id": task_set.task_set_id,
            }
        )
        mapping = dict(config.fleet_by_site or {})
        total = sum(mapping.values()) if mapping else config.fleet_per_site * len(solution.selected_sites)
        table = _fake_sim_table()
        values = table.get(
            (len(solution.selected_sites), total),
            {"completion_rate": 0.9, "on_time_rate": 0.8, "peak_queue": 1, "p90_delivery_s": 300.0},
        )
        metrics = _sim_metrics(
            completion_rate=values["completion_rate"],
            on_time_rate=values["on_time_rate"],
            peak_queue=values["peak_queue"],
            p90_delivery_s=values["p90_delivery_s"],
            total_drones=total,
        )
        return SimulationResult(
            result_id=f"sim-{solution.solution_id}",
            solution_id=solution.solution_id,
            task_set_id=task_set.task_set_id,
            scenario_id=str(scenario_id),
            events=[],
            task_states=[],
            metrics=metrics,
            config=config,
            input_hash=stable_hash("sim-st", solution.solution_id),
            runtime_ms=1.0,
            warnings=[],
        )

    return {
        "lowair.case_bundles.service": FakeModule(
            load_bundle=lambda case_id: bundle,
            load_buildings=lambda case_id: [],
            load_cells=lambda case_id: [],
        ),
        "lowair.simulation.service": FakeModule(
            generate_task_set=generate_task_set, simulate=simulate
        ),
    }


def test_service_target_end_to_end_with_fakes(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths, scenario_id="scn-st")
    network = _make_network()
    records: dict = {}

    def fake_solve(network_arg, algorithm, k, siting_config, budget_assumed, seed):
        records.setdefault("solves", []).append({"k": k, "algorithm": str(algorithm)})
        if k == 1:
            return _make_solution(["site-b"], k=k)
        return _make_solution(["site-b", "site-a"], k=k)

    patch_services(
        {
            **_fake_sim_modules(records),
            "lowair.routing.service": FakeModule(
                build_network=lambda *args, **kwargs: network
            ),
            "lowair.siting.service": FakeModule(solve=fake_solve),
        }
    )
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "st-e2e",
            "scenario_id": "scn-st",
            "experiments": ["service_target"],
            "k_values": [1, 2],
            "fleet_values": [2, 4],
            "target_completion_rate": 0.75,
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 4
    assert metrics["ok_count"] == 4
    assert metrics["failed_count"] == 0
    assert metrics["infeasible_count"] == 0
    assert metrics["time_limited_count"] == 0
    assert metrics["experiment_kinds"] == {"service_target": "recommendation"}

    # 一份冻结任务集：run 根目录 task_set.json，payload/metrics 写 task_set_id/hash
    assert len(records["task_sets"]) == 1
    assert metrics["task_set_id"] == "ts-st"
    assert metrics["task_hash"] == "c" * 64
    run_dir = paths.run_dir(job["run_id"])
    root_task_set = jsonio.read_json(run_dir / "task_set.json")
    assert root_task_set["task_set_id"] == "ts-st"
    assert root_task_set["hash"] == "c" * 64

    payload = jsonio.read_json(run_dir / "experiment.json")
    assert payload["task_set_id"] == "ts-st"
    assert payload["task_hash"] == "c" * 64
    assert payload["service_target"] == metrics["service_target"]
    rows = payload["rows"]
    assert [row["variant_id"] for row in rows] == ["k1_f2", "k1_f4", "k2_f2", "k2_f4"]
    assert all(row["status"] == "ok" for row in rows), rows
    assert all(row["evidence_kind"] == "recommendation" for row in rows)

    expected = {
        "k1_f2": ({"site-b": 2}, 2, 1),
        "k1_f4": ({"site-b": 4}, 4, 1),
        "k2_f2": ({"site-a": 1, "site-b": 1}, 2, 2),
        "k2_f4": ({"site-a": 2, "site-b": 2}, 4, 2),
    }
    expected_meets = {"k1_f2": False, "k1_f4": False, "k2_f2": True, "k2_f4": True}
    expected_cr = {"k1_f2": 0.5, "k1_f4": 0.7, "k2_f2": 0.8, "k2_f4": 0.8}
    for position, row in enumerate(rows):
        variant_id = row["variant_id"]
        variant = row["metrics"]
        allocation, total_fleet, selected_count = expected[variant_id]
        assert variant["k"] == int(variant_id.split("_")[0][1:])
        assert variant["selected_site_count"] == selected_count
        assert variant["total_fleet"] == total_fleet
        assert variant["allocated_fleet"] == total_fleet
        assert variant["fleet_allocation"] == allocation
        assert variant["completion_rate"] == pytest.approx(expected_cr[variant_id])
        assert variant["meets_target"] is expected_meets[variant_id]
        assert variant["coverage_ratio"] == pytest.approx(1.0)
        assert variant["not_released"] == 1
        assert variant["peak_queue"] >= 0
        assert variant["p90_delivery_s"] is not None
        assert variant["optimality"] == "lexicographic_optimal"
        assert variant["proven_optimal"] is False  # 假解缺阶段 gap/verified
        assert sorted(variant["solution"]["selected_sites"]) == sorted(allocation)
        assert variant["task_set_id"] == "ts-st"
        assert variant["task_hash"] == "c" * 64
        for artifact in row["artifacts"]:
            assert (run_dir / artifact).is_file(), artifact
        assert f"subruns/{position:03d}_service_target_{variant_id}_solution.json" in row["artifacts"]
        assert f"subruns/{position:03d}_service_target_{variant_id}_simulation.json" in row["artifacts"]

    # 逐站机队映射同步传给 simulation_config 与 aircraft_config（fleet_per_site 保持原值）
    for record, variant_id in zip(records["simulations"], ["k1_f2", "k1_f4", "k2_f2", "k2_f4"]):
        allocation = expected[variant_id][0]
        assert record["sim_config"].fleet_by_site == allocation
        assert record["aircraft_config"].fleet_by_site == allocation
        assert record["sim_config"].fleet_per_site == 2
        assert record["aircraft_config"].fleet_per_site == 2
        assert record["task_set_id"] == "ts-st"
    # 4 个组合各求解一次 MILP
    assert [item["k"] for item in records["solves"]] == [1, 1, 2, 2]
    assert all(item["algorithm"] == "milp" for item in records["solves"])

    summary = metrics["service_target"]
    assert [item["variant_id"] for item in summary["combos"]] == [
        "k1_f2",
        "k1_f4",
        "k2_f2",
        "k2_f4",
    ]
    assert summary["targets"] == {"completion_rate": 0.75, "on_time_rate": None}
    assert summary["qualified"] == ["k2_f2", "k2_f4"]
    assert summary["all_failed_target"] is False
    # 4 个组合目标向量互不支配（站数少 vs 机队少/准时高），全部在前沿
    assert summary["pareto_front"] == ["k1_f2", "k1_f4", "k2_f2", "k2_f4"]
    assert summary["task_set_id"] == "ts-st"
    assert summary["task_hash"] == "c" * 64
    assert "不宣称全局联合最优" in summary["note"]
    assert summary["combos"][2]["meets_target"] is True
    assert summary["combos"][0]["meets_target"] is False
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)


def test_service_target_selected_fewer_than_k_still_allocates_total_fleet(monkeypatch):
    records: dict = {}
    scenario = _scenario()
    inputs = SimpleNamespace(scenario=scenario, case_id="delft_urban")
    ctx = SimpleNamespace(
        write_json=lambda name, value: records.setdefault("written", []).append(name),
        write_jsonl=lambda name, rows: records.setdefault("written_jsonl", []).append(name),
        check_cancelled=lambda: None,
    )
    bundle = make_case_bundle()
    patch = _fake_sim_modules(records)
    # 直接替换 services._import_module（与 tests conftest 的 patch_services 等价）
    import importlib

    real_import = importlib.import_module

    def fake_import(name: str):
        if name in patch:
            return patch[name]
        return real_import(name)

    monkeypatch.setattr(services, "_import_module", fake_import)
    services.reset_cache()

    monkeypatch.setattr(
        handlers,
        "_solve",
        lambda network, algorithm, k, siting_config, budget_assumed, seed: _make_solution(
            ["site-c", "site-a"], k=k
        ),
    )
    state = handlers._prepare_service_target(ctx=ctx, inputs=inputs, sla_s=3600.0)
    assert state["error"] is None
    assert "task_set.json" in records["written"]
    artifacts: list[str] = []
    metrics = handlers._run_experiment_variant(
        ctx=ctx,
        name="service_target",
        params={"k": 3, "fleet": 5},
        inputs=inputs,
        bundle=bundle,
        base_network=_make_network(),
        base_k=1,
        sla_s=3600.0,
        index=0,
        variant_id="k3_f5",
        shared={"service_target": state},
        artifacts=artifacts,
    )
    # K=3 实际只选中 2 站：仍把 F=5 按商/余数分配到 2 站（3+2）
    assert metrics["k"] == 3
    assert metrics["selected_site_count"] == 2
    assert metrics["selected_sites"] == ["site-a", "site-c"]
    assert metrics["total_fleet"] == 5
    assert metrics["fleet_allocation"] == {"site-a": 3, "site-c": 2}
    assert metrics["meets_target"] is None
    assert metrics["task_set_id"] == "ts-st"
    assert metrics["task_hash"] == "c" * 64
    sim_record = records["simulations"][-1]
    assert sim_record["sim_config"].fleet_by_site == {"site-a": 3, "site-c": 2}
    assert sim_record["aircraft_config"].fleet_by_site == {"site-a": 3, "site-c": 2}
    assert metrics["total_drones"] == 5
    assert artifacts == [
        "subruns/000_service_target_k3_f5_solution.json",
        "subruns/000_service_target_k3_f5_simulation.json",
        "subruns/000_service_target_k3_f5_events.jsonl",
    ]
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)


def test_service_target_infeasible_combo_is_infeasible_not_ok(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths, scenario_id="scn-st")
    network = _make_network()
    records: dict = {}

    def fake_solve(network_arg, algorithm, k, siting_config, budget_assumed, seed):
        if k == 1:
            return _make_solution(["site-a"], k=k, solution_id="sol-k1")
        return _make_solution(
            [],
            status=SolverStatus.INFEASIBLE,
            stage_status={"optimality": "infeasible"},
            solution_id="sol-k2-infeasible",
            k=k,
        )

    patch_services(
        {
            **_fake_sim_modules(records),
            "lowair.routing.service": FakeModule(
                build_network=lambda *args, **kwargs: network
            ),
            "lowair.siting.service": FakeModule(solve=fake_solve),
        }
    )
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "st-infeasible",
            "scenario_id": "scn-st",
            "experiments": ["service_target"],
            "k_values": [1, 2],
            "fleet_values": [2],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 2
    assert metrics["ok_count"] == 1
    assert metrics["infeasible_count"] == 1
    assert metrics["failed_count"] == 0
    assert metrics["time_limited_count"] == 0
    # 不可行组合不得运行仿真：只对 k=1 的组合仿真
    assert [call["solution_id"] for call in records["simulations"]] == ["sol-k1"]

    rows = jsonio.read_json(paths.run_dir(job["run_id"]) / "experiment.json")["rows"]
    ok_row, bad_row = rows
    assert ok_row["variant_id"] == "k1_f2" and ok_row["status"] == "ok"
    assert bad_row["variant_id"] == "k2_f2"
    assert bad_row["status"] == "infeasible"
    assert bad_row["reason"]["code"] == "SOLVER_INFEASIBLE"
    bad = bad_row["metrics"]
    assert bad["infeasible"] is True
    assert bad["selected_site_count"] == 0
    assert bad["fleet_allocation"] == {}
    assert bad["total_fleet"] == 2
    assert bad["completion_rate"] is None
    assert bad["meets_target"] is None
    assert bad["solution"]["status"] == int(SolverStatus.INFEASIBLE)
    assert bad["optimality"] == "no_solution"
    assert bad["simulation"] is None
    assert "INFEASIBLE" in bad["infeasible_reason"]

    summary = metrics["service_target"]
    assert summary["pareto_front"] == ["k1_f2"]
    assert summary["qualified"] == []
    assert summary["all_failed_target"] is False
    statuses = {item["variant_id"]: item["status"] for item in summary["combos"]}
    assert statuses == {"k1_f2": "ok", "k2_f2": "infeasible"}


# ------------------------------------------------------------- 真实 Delft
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
def test_service_target_on_real_delft_500m(client: TestClient, paths) -> None:
    scenario = client.post(
        "/api/v1/scenarios",
        json=_real_scenario_payload("delft_500m_v1", "st-real-scn"),
    )
    assert scenario.status_code == 201, scenario.text
    scenario_id = scenario.json()["scenario_id"]
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "st-real-exp",
            "scenario_id": scenario_id,
            "experiments": ["service_target"],
            "k_values": [2, 3],
            "fleet_values": [2, 4],
            "target_completion_rate": 0.5,
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=900)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 4
    assert (
        metrics["ok_count"]
        + metrics["infeasible_count"]
        + metrics["time_limited_count"]
        + metrics["failed_count"]
        == 4
    )
    assert metrics["failed_count"] == 0
    assert metrics["experiment_kinds"] == {"service_target": "recommendation"}
    assert metrics["task_set_id"] == "TS-" + metrics["task_hash"][:16]
    run_dir = paths.run_dir(job["run_id"])
    root_task_set = jsonio.read_json(run_dir / "task_set.json")
    assert root_task_set["task_set_id"] == metrics["task_set_id"]
    assert root_task_set["hash"] == metrics["task_hash"]

    payload = jsonio.read_json(run_dir / "experiment.json")
    assert payload["task_set_id"] == metrics["task_set_id"]
    assert payload["task_hash"] == metrics["task_hash"]
    rows = payload["rows"]
    assert [row["variant_id"] for row in rows] == [
        "k2_f2",
        "k2_f4",
        "k3_f2",
        "k3_f4",
    ]
    assert all(row["evidence_kind"] == "recommendation" for row in rows)
    for row in rows:
        if row["status"] == "failed":
            continue
        variant = row["metrics"]
        assert row["status"] in {"ok", "infeasible", "time_limited"}
        if row["status"] == "infeasible":
            assert variant["completion_rate"] is None
            assert variant["fleet_allocation"] == {}
            continue
        selected = variant["selected_sites"]
        allocation = variant["fleet_allocation"]
        assert variant["selected_site_count"] == len(selected)
        assert set(allocation) == set(selected)
        assert sum(allocation.values()) == variant["total_fleet"]
        # D11 商/余数分配：升序前 rem 站 base+1
        base, rem = divmod(variant["total_fleet"], len(selected))
        assert allocation == {
            site: base + (1 if position < rem else 0)
            for position, site in enumerate(sorted(selected))
        }
        assert variant["optimality"] in {
            "lexicographic_optimal",
            "tolerance_optimal",
            "time_limited_feasible",
            "not_proven",
        }
        assert isinstance(variant["proven_optimal"], bool)
        if variant["proven_optimal"]:
            assert variant["optimality"] == "lexicographic_optimal"
        assert 0.0 <= variant["completion_rate"] <= 1.0
        assert 0.0 <= variant["on_time_rate"] <= 1.0
        assert variant["p90_delivery_s"] is None or variant["p90_delivery_s"] >= 0.0
        assert variant["not_released"] >= 0
        assert variant["task_hash"] == metrics["task_hash"]
        for artifact in row["artifacts"]:
            assert (run_dir / artifact).is_file(), artifact

    summary = metrics["service_target"]
    assert [item["variant_id"] for item in summary["combos"]] == [
        "k2_f2",
        "k2_f4",
        "k3_f2",
        "k3_f4",
    ]
    assert summary["targets"] == {"completion_rate": 0.5, "on_time_rate": None}
    feasible_ids = [
        item["variant_id"]
        for item in summary["combos"]
        if item["status"] in {"ok", "time_limited"} and item["completion_rate"] is not None
    ]
    assert set(summary["pareto_front"]) <= set(feasible_ids)
    assert set(summary["qualified"]) <= set(feasible_ids)
    expected_qualified = [
        item["variant_id"] for item in summary["combos"] if item["meets_target"] is True
    ]
    assert summary["qualified"] == expected_qualified
    assert summary["all_failed_target"] is (not expected_qualified)
    assert summary["note"]
    assert "不宣称全局联合最优" in summary["note"]
    json.dumps(metrics, ensure_ascii=False, allow_nan=False)
