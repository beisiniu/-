"""固定总机队敏感性实验（fixed_fleet_sensitivity，03 契约 §6）。

覆盖：
- 计划构建：默认 k_values [1,2,3] → k1/k2/k3；参数含 k、fixed_total_fleet=4 与教学假设说明；
- 变体函数（假 solve / generate_task_set / simulate）：fleet_per_site = max(1, 4 // K)，
  simulation_config 与 aircraft_config 的 fleet_per_site 同步一致，total_drones 诚实报告
  且 K≤4 时不超过固定总机队 4；k<=0 诚实失败；
- 端到端（假服务）：/api/v1/experiment-runs 走真实实验处理器，行/metrics/experiment.json 完整；
- 真实 Delft 500m 端到端：真实模块实跑 K=1..3，总机队 ≤ 4、每站机队 4/2/1。
"""

from __future__ import annotations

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
    ErrorCode,
    EvidenceStatus,
    ExposureMetrics,
    GeometryScreenStatus,
    GoodsConfig,
    LowairError,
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


def _make_network(cruise_nap_m: float = 40.0) -> NetworkResult:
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
        flight_s=80.0,
        exposure_metrics=ExposureMetrics(evaluated=False),
        checks=RouteChecks(),
        model_status=ModelStatus.FEASIBLE,
        evidence_status=EvidenceStatus.ASSUMED,
        input_hash=stable_hash("route-fleet-test", cruise_nap_m),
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
        input_hash=stable_hash("edge-fleet-test", cruise_nap_m),
    )
    return NetworkResult(
        network_id=f"net-fleet-{cruise_nap_m:g}",
        scenario_id="scn-fleet",
        case_id="delft_urban",
        candidates=[site],
        receivers=[receiver],
        cells=[cell],
        routes=[route],
        edges=[edge],
        grid_meta={"cruise_nap_m": float(cruise_nap_m)},
        warnings=[],
        input_hash=stable_hash("network-fleet-test", cruise_nap_m),
        runtime_ms=1.0,
    )


def _make_solution(selected_sites: list[str]) -> Solution:
    return Solution(
        solution_id="sol-fleet",
        algorithm=SitingAlgorithm.MILP,
        selected_sites=list(selected_sites),
        assignments=[
            Assignment(
                cell_id="cell-1",
                site_id=selected_sites[0],
                service_mode=ServiceMode.FLIGHT,
                delivery_s_without_queue=140.0,
                weight=10.0,
            )
        ]
        if selected_sites
        else [],
        objective={
            "coverage_ratio": 1.0 if selected_sites else 0.0,
            "weighted_mean_delivery_s": 140.0,
            "weighted_service_time_s": 1400.0,
        },
        coverage_metrics=CoverageMetrics(
            total_weight=10.0,
            covered_weight=10.0 if selected_sites else 0.0,
            coverage_ratio=1.0 if selected_sites else 0.0,
            uncovered_by_reason={},
            served_cell_count=1 if selected_sites else 0,
        ),
        status=SolverStatus.OPTIMAL,
        solver_message="fake optimal",
        mip_gap=0.0,
        dual_bound=-10000.0,
        runtime_ms=1.0,
        stage_status={"optimality": "lexicographic_optimal"},
        input_hash=stable_hash("fake-fleet-solution", selected_sites),
    )


def _fleet_scenario() -> SimpleNamespace:
    return SimpleNamespace(
        scenario_id="scn-fleet",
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
        siting_config=SitingConfig(k_max=5),
        simulation_config=SimulationConfig(
            start_utc="2024-06-01T08:00:00Z",
            release_window_s=28800.0,
            fleet_per_site=2,
        ),
        seed=7,
    )


def _fake_simulation_modules(records: dict[str, list[tuple]] | None = None) -> dict[str, FakeModule]:
    """假 generate_task_set / simulate 模块；simulate 的 total_drones 由传入配置与选中站数计算。"""

    def generate_task_set(
        scenario_id, case_id, cells, orders, seed, mass, volume, release_window_s, sla_s
    ):
        if records is not None:
            records.setdefault("task_sets", []).append(
                (scenario_id, case_id, cells, orders, seed, mass, volume, release_window_s, sla_s)
            )
        return TaskSet(
            task_set_id="ts-fleet",
            scenario_id=str(scenario_id),
            case_id=str(case_id),
            tasks=[],
            params={"orders_per_100_residents_per_day": float(orders)},
            hash="7" * 64,
            generated_at="2026-06-01T00:00:00Z",
        )

    def simulate(scenario_id, solution, network, task_set, config, aircraft):
        if records is not None:
            records.setdefault("simulations", []).append(
                (scenario_id, solution, network, task_set, config, aircraft)
            )
        if config.fleet_by_site is not None:
            total = sum(config.fleet_by_site.values())
        else:
            total = config.fleet_per_site * len(solution.selected_sites)
        return SimulationResult(
            result_id="sim-fleet",
            solution_id=solution.solution_id,
            task_set_id=task_set.task_set_id,
            scenario_id=str(scenario_id),
            events=[],
            task_states=[],
            metrics=SimulationMetrics(
                released=10,
                not_released=0,
                delivered=8,
                on_time=6,
                rejected=0,
                overdue=1,
                unfinished=1,
                local_delivered=0,
                flight_delivered=8,
                completion_rate=0.8,
                on_time_rate=0.6,
                on_time_rate_of_delivered=0.75,
                mean_delivery_s=320.0,
                p90_delivery_s=540.0,
                delivered_sample=8,
                total_drones=total,
                peak_queue=3,
            ),
            config=config,
            input_hash="5" * 64,
            runtime_ms=1.0,
            warnings=[],
        )

    return {
        "lowair.simulation.service": FakeModule(
            generate_task_set=generate_task_set, simulate=simulate
        )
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
def test_fixed_fleet_plan_uses_fixed_total_fleet_for_each_k():
    assert "fixed_fleet_sensitivity" in handlers.EXPERIMENTS
    assert handlers.FIXED_TOTAL_FLEET == 4

    request = ExperimentRunRequest(
        client_request_id="ff-plan",
        scenario_id="scn-1",
        experiments=["fixed_fleet_sensitivity"],
    )
    plan = handlers._experiment_plan(request)
    assert [(name, variant_id) for name, variant_id, _ in plan] == [
        ("fixed_fleet_sensitivity", "k1"),
        ("fixed_fleet_sensitivity", "k2"),
        ("fixed_fleet_sensitivity", "k3"),
    ]
    for (name, variant_id, params), k in zip(plan, (1, 2, 3)):
        assert variant_id == f"k{k}"
        assert params["k"] == k
        assert params["fixed_total_fleet"] == 4
        # 行参数里写明：总机队固定为 4（教学假设），按实际选中站数商/余数分配
        assert "教学假设" in params["note"]
        assert "固定为 4 架" in params["note"]
        assert "商/余数" in params["note"]
        assert "fleet_by_site" in params["note"]
        assert "K_EXCEEDS_FIXED_FLEET" in params["note"]

    custom = ExperimentRunRequest(
        client_request_id="ff-plan-custom",
        scenario_id="scn-1",
        experiments=["fixed_fleet_sensitivity"],
        k_values=[2, 4],
    )
    plan_custom = handlers._experiment_plan(custom)
    assert [variant_id for _, variant_id, _ in plan_custom] == ["k2", "k4"]
    assert all(params["fixed_total_fleet"] == 4 for _, _, params in plan_custom)


# --------------------------------------------------------------------- 变体
def test_fixed_fleet_variant_derives_per_site_fleet_from_fixed_total(
    monkeypatch, patch_services
) -> None:
    records: dict[str, list[tuple]] = {}
    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(load_cells=lambda case_id: []),
            **_fake_simulation_modules(records),
        }
    )

    scenario = _fleet_scenario()
    inputs = SimpleNamespace(scenario=scenario, case_id="delft_urban")
    base_network = _make_network(40.0)
    ctx = SimpleNamespace(
        write_json=lambda name, value: None,
        write_jsonl=lambda name, rows: None,
        check_cancelled=lambda: None,
    )

    def fake_solve(network, algorithm, k, siting_config, budget_assumed, seed):
        assert network is base_network
        assert algorithm == SitingAlgorithm.MILP
        assert budget_assumed is None
        assert seed == 7
        return _make_solution([f"site-{index}" for index in range(1, min(int(k), 5) + 1)])

    monkeypatch.setattr(handlers, "_solve", fake_solve)

    # K → (fleet_allocation, 选中站数, total_drones, 是否不超过固定总机队)
    expected = {
        1: ({"site-1": 4}, 1, 4, True),
        2: ({"site-1": 2, "site-2": 2}, 2, 4, True),
        3: ({"site-1": 2, "site-2": 1, "site-3": 1}, 3, 4, True),
    }
    for k, (allocation, selected_count, total, within) in expected.items():
        records.clear()
        metrics = handlers._run_experiment_variant(
            ctx=ctx,
            name="fixed_fleet_sensitivity",
            params={"k": k, "fixed_total_fleet": handlers.FIXED_TOTAL_FLEET},
            inputs=inputs,
            bundle=make_case_bundle(),
            base_network=base_network,
            base_k=1,
            sla_s=3600.0,
            index=k,
        )
        assert metrics["k"] == k
        assert metrics["fixed_total_fleet"] == 4
        assert metrics["fleet_allocation"] == allocation
        assert metrics["fleet_by_site"] == allocation
        assert metrics["selected_site_count"] == selected_count
        assert metrics["solution"]["selected_sites"] == [
            f"site-{index}" for index in range(1, selected_count + 1)
        ]
        assert metrics["total_drones"] == total == sum(allocation.values())
        assert metrics["total_drones"] == 4
        assert metrics["within_fixed_total_fleet"] is within
        assert "fixed_total_fleet=4" in metrics["note"]
        assert "fleet_allocation=" in metrics["note"]
        assert "total_drones=sum(fleet_allocation)=4" in metrics["note"]
        assert "每站固定机队" in metrics["note"]

        # 逐站机队映射同步推导到 simulation_config 与 aircraft_config
        assert metrics["simulation_config_fleet_by_site"] == allocation
        assert metrics["aircraft_config_fleet_by_site"] == allocation

        assert metrics["simulation"]["released"] == 10
        assert metrics["simulation"]["not_released"] == 0
        assert metrics["simulation"]["delivered"] == 8
        assert metrics["simulation"]["completion_rate"] == pytest.approx(0.8)
        assert metrics["simulation"]["on_time_rate"] == pytest.approx(0.6)
        assert metrics["simulation"]["mean_delivery_s"] == pytest.approx(320.0)
        assert metrics["simulation"]["p90_delivery_s"] == pytest.approx(540.0)
        assert metrics["simulation"]["peak_queue"] == 3
        assert metrics["simulation"]["total_drones"] == total

        # generate_task_set 与 simulate 的调用签名复用 demand_multiplier 的既有约定
        assert len(records["task_sets"]) == 1
        task_args = records["task_sets"][0]
        assert task_args[0] == "scn-fleet" and task_args[1] == "delft_urban"
        assert task_args[2] == []
        assert task_args[3] == pytest.approx(handlers.DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY)
        assert task_args[4] == 7
        assert task_args[5] == pytest.approx(0.8)
        assert task_args[6] == pytest.approx(2000.0)
        assert task_args[7] == pytest.approx(28800.0)
        assert task_args[8] == pytest.approx(3600.0)

        assert len(records["simulations"]) == 1
        sim_args = records["simulations"][0]
        assert sim_args[0] == "scn-fleet"
        assert sim_args[1].selected_sites == metrics["solution"]["selected_sites"]
        assert sim_args[2] is base_network
        assert sim_args[3].task_set_id == "ts-fleet"
        sim_config, aircraft_config = sim_args[4], sim_args[5]
        assert isinstance(sim_config, SimulationConfig)
        assert isinstance(aircraft_config, AircraftConfig)
        assert sim_config.fleet_by_site == allocation
        assert aircraft_config.fleet_by_site == allocation
        assert sim_config.fleet_per_site == 0
        assert aircraft_config.fleet_per_site == 0
        assert sim_config.release_window_s == pytest.approx(28800.0)
        assert aircraft_config.template_id == "demo"
        assert aircraft_config.max_wind_mps == pytest.approx(12.0)

    # K>F（例如 K=5）不得运行 5 架机：明确失败并带原因码，不调用求解/仿真
    records.clear()
    with pytest.raises(LowairError) as excinfo:
        handlers._run_experiment_variant(
            ctx=ctx,
            name="fixed_fleet_sensitivity",
            params={"k": 5, "fixed_total_fleet": handlers.FIXED_TOTAL_FLEET},
            inputs=inputs,
            bundle=make_case_bundle(),
            base_network=base_network,
            base_k=1,
            sla_s=3600.0,
            index=5,
        )
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert excinfo.value.details["reason_code"] == "K_EXCEEDS_FIXED_FLEET"
    assert excinfo.value.details["k"] == 5
    assert "task_sets" not in records and "simulations" not in records

    # 只拷贝配置，场景快照里的默认每站机队保持不变
    assert scenario.simulation_config.fleet_per_site == 2
    assert scenario.aircraft_config.fleet_per_site == 2
    assert scenario.simulation_config.fleet_by_site is None
    assert scenario.aircraft_config.fleet_by_site is None


def test_fixed_fleet_variant_rejects_non_positive_k():
    scenario = _fleet_scenario()
    inputs = SimpleNamespace(scenario=scenario, case_id="delft_urban")
    ctx = SimpleNamespace(
        write_json=lambda name, value: None,
        write_jsonl=lambda name, rows: None,
        check_cancelled=lambda: None,
    )
    with pytest.raises(LowairError) as excinfo:
        handlers._run_experiment_variant(
            ctx=ctx,
            name="fixed_fleet_sensitivity",
            params={"k": 0, "fixed_total_fleet": 4},
            inputs=inputs,
            bundle=make_case_bundle(),
            base_network=_make_network(40.0),
            base_k=1,
            sla_s=3600.0,
            index=0,
        )
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
    assert excinfo.value.details["k"] == 0


# ----------------------------------------------------------------- 端到端
def test_fixed_fleet_experiment_end_to_end_with_fakes(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths, scenario_id="scn-fleet")
    bundle = make_case_bundle()
    records: dict[str, list[tuple]] = {}
    simulation = _fake_simulation_modules(records)

    def fake_solve(network, algorithm, k, siting_config, budget_assumed, seed):
        assert algorithm == SitingAlgorithm.MILP
        return _make_solution([f"site-{index}" for index in range(1, min(int(k), 3) + 1)])

    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_buildings=lambda case_id: [],
                load_cells=lambda case_id: [],
            ),
            "lowair.routing.service": FakeModule(
                build_network=lambda *args, **kwargs: _make_network(40.0)
            ),
            "lowair.siting.service": FakeModule(solve=fake_solve),
            **simulation,
        }
    )

    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "exp-fleet-1",
            "scenario_id": "scn-fleet",
            "experiments": ["fixed_fleet_sensitivity"],
            "k_values": [1, 2, 3],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 3
    assert metrics["ok_count"] == 3
    assert metrics["failed_count"] == 0
    # 未请求 selection_stability 时不带 stability 摘要
    assert "stability" not in metrics

    payload = jsonio.read_json(paths.run_dir(job["run_id"]) / "experiment.json")
    assert "stability" not in payload
    rows = payload["rows"]
    assert [row["experiment"] for row in rows] == ["fixed_fleet_sensitivity"] * 3
    assert [row["variant_id"] for row in rows] == ["k1", "k2", "k3"]
    assert all(row["status"] == "ok" for row in rows), rows
    assert [row["params"]["k"] for row in rows] == [1, 2, 3]
    assert [row["params"]["fixed_total_fleet"] for row in rows] == [4, 4, 4]

    expected = [
        {"k": 1, "allocation": {"site-1": 4}, "total": 4},
        {"k": 2, "allocation": {"site-1": 2, "site-2": 2}, "total": 4},
        {"k": 3, "allocation": {"site-1": 2, "site-2": 1, "site-3": 1}, "total": 4},
    ]
    for row, exp in zip(rows, expected):
        variant = row["metrics"]
        assert variant["k"] == exp["k"]
        assert variant["fixed_total_fleet"] == 4
        assert variant["fleet_allocation"] == exp["allocation"]
        assert variant["fleet_by_site"] == exp["allocation"]
        selected = variant["solution"]["selected_sites"]
        assert len(selected) == min(exp["k"], 3)
        assert variant["total_drones"] == exp["total"] == sum(exp["allocation"].values())
        assert variant["total_drones"] == variant["simulation"]["total_drones"]
        assert variant["total_drones"] == 4
        assert variant["within_fixed_total_fleet"] is True
        assert variant["simulation_config_fleet_by_site"] == exp["allocation"]
        assert variant["aircraft_config_fleet_by_site"] == exp["allocation"]
        assert variant["simulation"]["released"] == 10
        assert variant["simulation"]["not_released"] == 0
        assert variant["simulation"]["delivered"] == 8
        assert variant["simulation"]["completion_rate"] == pytest.approx(0.8)
        assert variant["simulation"]["on_time_rate"] == pytest.approx(0.6)
        assert variant["simulation"]["mean_delivery_s"] == pytest.approx(320.0)
        assert variant["simulation"]["p90_delivery_s"] == pytest.approx(540.0)
        assert variant["simulation"]["peak_queue"] == 3

    # 仿真实际收到的两份配置的 fleet_by_site 同步一致
    assert [call[4].fleet_by_site for call in records["simulations"]] == [
        exp["allocation"] for exp in expected
    ]
    assert [call[5].fleet_by_site for call in records["simulations"]] == [
        exp["allocation"] for exp in expected
    ]
    assert [call[4].fleet_per_site for call in records["simulations"]] == [0, 0, 0]
    assert [call[5].fleet_per_site for call in records["simulations"]] == [0, 0, 0]
    assert [call[3] for call in records["task_sets"]] == [
        pytest.approx(handlers.DEFAULT_ORDERS_PER_100_RESIDENTS_PER_DAY)
    ] * 3


def test_fixed_fleet_bad_variant_does_not_abort_run(
    client: TestClient, repo, paths, patch_services
) -> None:
    seed_scenario(repo, paths, scenario_id="scn-fleet")
    bundle = make_case_bundle()
    simulation = _fake_simulation_modules()
    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_buildings=lambda case_id: [],
                load_cells=lambda case_id: [],
            ),
            "lowair.routing.service": FakeModule(
                build_network=lambda *args, **kwargs: _make_network(40.0)
            ),
            "lowair.siting.service": FakeModule(
                solve=lambda network, algorithm, k, siting_config, budget_assumed, seed: _make_solution(
                    ["site-1"]
                )
            ),
            **simulation,
        }
    )
    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "exp-fleet-bad",
            "scenario_id": "scn-fleet",
            "experiments": ["fixed_fleet_sensitivity"],
            "k_values": [1, 0, 5],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=120)
    assert job["status"] == "succeeded", job
    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 3
    assert metrics["ok_count"] == 1
    assert metrics["failed_count"] == 2
    rows = jsonio.read_json(paths.run_dir(job["run_id"]) / "experiment.json")["rows"]
    assert [row["variant_id"] for row in rows] == ["k1", "k0", "k5"]
    assert rows[0]["status"] == "ok"
    assert rows[0]["metrics"]["fleet_allocation"] == {"site-1": 4}
    assert rows[0]["metrics"]["total_drones"] == 4
    assert rows[1]["status"] == "failed"
    assert rows[1]["reason"]["code"] == "VALIDATION_ERROR"
    assert rows[1]["metrics"] == {}
    # K>F：明确失败并带原因码，不出现 5 架 total_drones
    assert rows[2]["status"] == "failed"
    assert rows[2]["reason"]["reason_code"] == "K_EXCEEDS_FIXED_FLEET"
    assert rows[2]["reason"]["code"] == "VALIDATION_ERROR"
    assert rows[2]["metrics"] == {}
    assert "K_EXCEEDS_FIXED_FLEET" in rows[2]["reason"]["message"]
    assert "total_drones" not in rows[2]["metrics"]


# ------------------------------------------------------------- 真实 Delft
@pytest.mark.skipif(
    bool(MISSING_REAL) or not DELFT_500_MANIFEST.is_file(),
    reason=f"real Delft 500m bundle/services unavailable: {MISSING_REAL}",
)
def test_fixed_fleet_experiment_on_real_delft_500m(client: TestClient, paths) -> None:
    scenario = client.post(
        "/api/v1/scenarios", json=_real_scenario_payload("delft_500m_v1", "ff-real-scn")
    )
    assert scenario.status_code == 201, scenario.text
    scenario_id = scenario.json()["scenario_id"]

    response = client.post(
        "/api/v1/experiment-runs",
        json={
            "client_request_id": "ff-real-exp",
            "scenario_id": scenario_id,
            "experiments": ["fixed_fleet_sensitivity"],
            "k_values": [1, 2, 3],
        },
    )
    assert response.status_code == 202, response.text
    job = wait_for_job(client, response.json()["job_id"], ("succeeded", "failed"), timeout=600)
    assert job["status"] == "succeeded", job

    metrics = client.get(f"/api/v1/runs/{job['run_id']}").json()["metrics"]
    assert metrics["row_count"] == 3
    assert metrics["ok_count"] == 3
    assert metrics["failed_count"] == 0
    rows = jsonio.read_json(paths.run_dir(job["run_id"]) / "experiment.json")["rows"]
    assert [row["variant_id"] for row in rows] == ["k1", "k2", "k3"]
    for row, k in zip(rows, (1, 2, 3)):
        assert row["status"] == "ok", row
        assert row["params"]["k"] == k
        assert row["params"]["fixed_total_fleet"] == 4
        variant = row["metrics"]
        selected = variant["solution"]["selected_sites"]
        assert 1 <= len(selected) <= k
        n = len(selected)
        base, rem = divmod(4, n)
        expected_allocation = {
            site_id: base + (1 if position < rem else 0)
            for position, site_id in enumerate(sorted(selected))
        }
        assert variant["k"] == k
        assert variant["fleet_allocation"] == expected_allocation
        assert variant["fleet_by_site"] == expected_allocation
        assert variant["selected_site_count"] == n
        assert variant["total_drones"] == sum(expected_allocation.values()) == 4
        assert variant["within_fixed_total_fleet"] is True
        assert variant["simulation_config_fleet_by_site"] == expected_allocation
        assert variant["aircraft_config_fleet_by_site"] == expected_allocation
        simulation = variant["simulation"]
        assert simulation["total_drones"] == 4
        assert simulation["released"] > 0
        assert simulation["delivered"] > 0
        assert 0.0 <= simulation["completion_rate"] <= 1.0
        assert 0.0 <= simulation["on_time_rate"] <= 1.0
        assert simulation["mean_delivery_s"] is not None and simulation["mean_delivery_s"] > 0.0
        assert simulation["p90_delivery_s"] is not None and simulation["p90_delivery_s"] > 0.0
        assert simulation["peak_queue"] >= 0
        # 两份配置的 fleet_by_site 同步一致，仿真器不产生“不一致”告警
        assert not any("不一致" in warning for warning in simulation["warnings"])
