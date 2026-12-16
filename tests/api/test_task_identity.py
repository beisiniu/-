"""D8 不可变任务身份与使用关系：A→B 同内容再生成后，A 的方案 + 原任务 ID 仍可仿真。"""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from api_test_support import (
    FakeModule,
    make_case_bundle,
    seed_network_run,
    seed_scenario,
    seed_solution,
    seed_task_set,
    wait_for_job,
)
from lowair.jobs.handlers import resolve_task_set
from lowair.schemas import (
    SimulationConfig,
    SimulationMetrics,
    SimulationResult,
    Task,
    TaskSet,
    TaskStatus,
)
from lowair.storage.repository import Repository

FIXED_TASK_SET_ID = "TS-0123456789abcdef"
FIXED_TASK_HASH = "f" * 64


def test_put_entity_preserves_first_pointer_and_records_usages(tmp_path) -> None:
    from lowair.storage.db import Database
    from lowair.storage.ids import utc_now
    from lowair.storage.repository import Repository

    database = Database(tmp_path / "lowair.sqlite3")
    repo = Repository(database)
    try:
        now = utc_now()
        for run_id, scenario_id, input_hash in (
            ("run-a", "scn-a", "1" * 64),
            ("run-b", "scn-b", "2" * 64),
        ):
            repo.create_run(
                run_id=run_id,
                kind="task_set",
                status="succeeded",
                input_hash=input_hash,
                created_at=now,
                scenario_id=scenario_id,
                params={},
            )
        repo.put_entity(
            object_type="task_set",
            object_id=FIXED_TASK_SET_ID,
            run_id="run-a",
            rel_path="runs/run-a/task_set.json",
            scenario_id="scn-a",
            meta={"hash": FIXED_TASK_HASH},
        )
        repo.put_entity(
            object_type="task_set",
            object_id=FIXED_TASK_SET_ID,
            run_id="run-b",
            rel_path="runs/run-b/task_set.json",
            scenario_id="scn-b",
            meta={"hash": FIXED_TASK_HASH},
        )
        entity = repo.get_entity("task_set", FIXED_TASK_SET_ID)
        assert entity is not None
        # 同内容再登记不得把 entities 指针静默改指到新运行
        assert entity["run_id"] == "run-a"
        assert entity["rel_path"] == "runs/run-a/task_set.json"
        usages = repo.list_entity_usages("task_set", FIXED_TASK_SET_ID)
        assert {item["run_id"] for item in usages} == {"run-a", "run-b"}
        assert {item["run_id"]: item["scenario_id"] for item in usages} == {
            "run-a": "scn-a",
            "run-b": "scn-b",
        }
    finally:
        database.close_all()


def test_put_entity_derives_scenario_id_from_run_when_omitted(tmp_path) -> None:
    from lowair.storage.db import Database
    from lowair.storage.ids import utc_now
    from lowair.storage.repository import Repository

    database = Database(tmp_path / "lowair.sqlite3")
    repo = Repository(database)
    try:
        repo.create_run(
            run_id="run-x",
            kind="network",
            status="succeeded",
            input_hash="3" * 64,
            created_at=utc_now(),
            scenario_id="scn-from-run",
            params={},
        )
        repo.put_entity(
            object_type="network",
            object_id="net-x",
            run_id="run-x",
            rel_path="runs/run-x/network.json",
        )
        usages = repo.list_entity_usages("network", "net-x")
        assert len(usages) == 1
        assert usages[0]["scenario_id"] == "scn-from-run"
    finally:
        database.close_all()


def test_resolve_task_set_legacy_row_without_usage_falls_back(
    client: TestClient, repo, paths
) -> None:
    seed_scenario(repo, paths)
    seed_task_set(repo, paths)
    repo.conn.execute("DELETE FROM entity_usages WHERE object_type='task_set' AND object_id='ts-1'")
    assert repo.list_entity_usages("task_set", "ts-1") == []
    run, task_set, usages = resolve_task_set(paths, repo, "ts-1")
    assert run["run_id"] == "taskset-test-1"
    assert task_set.task_set_id == "ts-1"
    assert len(usages) == 1
    assert usages[0]["run_id"] == "taskset-test-1"
    assert usages[0]["scenario_id"] == "scn-test-1"


def _fake_task_set(scenario_id: str, case_id: str, seed: int) -> TaskSet:
    return TaskSet(
        task_set_id=FIXED_TASK_SET_ID,
        scenario_id=scenario_id,
        case_id=case_id,
        tasks=[
            Task(
                task_id="task-1",
                cell_id="cell-1",
                quantity=1,
                volume_cm3=2000.0,
                mass_kg_assumed=0.8,
                release_s=0.0,
                due_s=3600.0,
                priority=1,
                status=TaskStatus.RELEASED,
            )
        ],
        params={"seed": seed, "orders_per_100_residents_per_day": 4.0},
        hash=FIXED_TASK_HASH,
        generated_at="2026-12-15T00:00:00Z",
    )


def _fake_simulation_result(
    scenario_id: str,
    solution: Any,
    task_set: Any,
    config: SimulationConfig,
) -> SimulationResult:
    return SimulationResult(
        result_id="SIM-fixed-1",
        solution_id=solution.solution_id,
        task_set_id=task_set.task_set_id,
        scenario_id=scenario_id,
        events=[],
        task_states=[],
        metrics=SimulationMetrics(
            released=1,
            delivered=1,
            on_time=1,
            rejected=0,
            overdue=0,
            unfinished=0,
            local_delivered=0,
            flight_delivered=1,
            completion_rate=1.0,
            on_time_rate=1.0,
        ),
        config=config,
        input_hash="9" * 64,
        runtime_ms=1.0,
        warnings=[],
    )


def test_task_identity_a_b_a_reuses_original_solution_and_task_id(
    client: TestClient, repo, paths, patch_services
) -> None:
    """A 生成任务 → B 同内容再生成 → 用 A 的方案 + 原 task_set_id 仍可仿真。"""
    seed_scenario(repo, paths, scenario_id="scn-a")
    seed_scenario(repo, paths, scenario_id="scn-b")
    seed_scenario(repo, paths, scenario_id="scn-c")

    seed_network_run(repo, paths, run_id="network-a", scenario_id="scn-a")
    seed_solution(
        repo,
        paths,
        run_id="siting-a",
        solution_id="sol-a",
        network_run_id="network-a",
        scenario_id="scn-a",
    )
    seed_network_run(repo, paths, run_id="network-c", scenario_id="scn-c")
    seed_solution(
        repo,
        paths,
        run_id="siting-c",
        solution_id="sol-c",
        network_run_id="network-c",
        scenario_id="scn-c",
    )

    bundle = make_case_bundle()

    def fake_generate_task_set(
        scenario_id: str,
        case_id: str,
        cells: Any,
        orders: float,
        seed: int,
        goods_mass: float,
        goods_volume: float,
        release_window_s: float,
        sla_s: float,
    ) -> TaskSet:
        assert scenario_id in {"scn-a", "scn-b"}
        return _fake_task_set(scenario_id, case_id, int(seed))

    def fake_simulate(
        scenario_id: str,
        solution: Any,
        network: Any,
        task_set: Any,
        config: SimulationConfig,
        aircraft_config: Any,
    ) -> SimulationResult:
        return _fake_simulation_result(scenario_id, solution, task_set, config)

    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_cells=lambda case_id: [],
                load_buildings=lambda case_id: [],
            ),
            "lowair.simulation.service": FakeModule(
                generate_task_set=fake_generate_task_set,
                simulate=fake_simulate,
            ),
        }
    )

    # 1) A 生成任务集
    task_a = client.post(
        "/api/v1/task-sets",
        json={
            "client_request_id": "ts-a",
            "scenario_id": "scn-a",
            "orders_per_100_residents_per_day": 4.0,
            "seed": 0,
        },
    )
    assert task_a.status_code == 202, task_a.text
    job_a = wait_for_job(client, task_a.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert job_a["status"] == "succeeded", job_a
    run_a = job_a["run_id"]

    # 2) B 生成相同任务内容（同 TS ID）
    task_b = client.post(
        "/api/v1/task-sets",
        json={
            "client_request_id": "ts-b",
            "scenario_id": "scn-b",
            "orders_per_100_residents_per_day": 4.0,
            "seed": 0,
        },
    )
    assert task_b.status_code == 202, task_b.text
    job_b = wait_for_job(client, task_b.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert job_b["status"] == "succeeded", job_b
    run_b = job_b["run_id"]
    assert job_b["run_id"] != run_a
    assert client.get(f"/api/v1/runs/{run_b}").json()["metrics"]["task_set_id"] == FIXED_TASK_SET_ID

    entity = repo.get_entity("task_set", FIXED_TASK_SET_ID)
    assert entity is not None and entity["run_id"] == run_a, "首指针不得被 B 静默改指"
    run, task_set, usages = resolve_task_set(paths, repo, FIXED_TASK_SET_ID)
    assert run["run_id"] == run_a
    assert task_set.task_set_id == FIXED_TASK_SET_ID
    assert {item["scenario_id"] for item in usages} == {"scn-a", "scn-b"}

    # 3) 用 A 的方案 + 原任务 ID 仿真：必须成功（反例旧行为为 STALE_INPUT/different scenarios）
    sim_a = client.post(
        "/api/v1/simulation-runs",
        json={
            "client_request_id": "sim-a",
            "solution_id": "sol-a",
            "task_set_id": FIXED_TASK_SET_ID,
            "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        },
    )
    assert sim_a.status_code == 202, sim_a.text
    sim_job = wait_for_job(client, sim_a.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert sim_job["status"] == "succeeded", sim_job

    # 4) C 的场景不在该任务集的 usage 集合中：仍必须 STALE_INPUT，并列出双方
    sim_c = client.post(
        "/api/v1/simulation-runs",
        json={
            "client_request_id": "sim-c",
            "solution_id": "sol-c",
            "task_set_id": FIXED_TASK_SET_ID,
            "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        },
    )
    assert sim_c.status_code == 202, sim_c.text
    failed_job = wait_for_job(client, sim_c.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert failed_job["status"] == "failed", failed_job
    assert failed_job["error"]["code"] == "STALE_INPUT"
    details = failed_job["error"]["details"]
    assert details["solution_scenario_id"] == "scn-c"
    assert details["task_set_scenario_ids"] == ["scn-a", "scn-b"]
    assert "solution_run_id" in details and "task_set_run_id" in details


def test_solution_same_content_in_new_scenario_simulates_with_new_task_set(
    client: TestClient, repo, paths, patch_services
) -> None:
    """同内容方案 (sol) 旧场景首登记 + 新场景复现：用新场景任务集仿真必须成功（场景按 usage 交集选择）。"""
    seed_scenario(repo, paths, scenario_id="scn-old")
    seed_scenario(repo, paths, scenario_id="scn-new")
    seed_network_run(repo, paths, run_id="network-old", scenario_id="scn-old")
    seed_network_run(repo, paths, run_id="network-new", scenario_id="scn-new")
    seed_solution(
        repo,
        paths,
        run_id="siting-old",
        solution_id="sol-same",
        network_run_id="network-old",
        scenario_id="scn-old",
    )
    seed_solution(
        repo,
        paths,
        run_id="siting-new",
        solution_id="sol-same",
        network_run_id="network-new",
        scenario_id="scn-new",
    )
    entity = repo.get_entity("solution", "sol-same")
    assert entity is not None and entity["run_id"] == "siting-old"

    bundle = make_case_bundle()

    def fake_generate_task_set(
        scenario_id: str,
        case_id: str,
        cells: Any,
        orders: float,
        seed: int,
        goods_mass: float,
        goods_volume: float,
        release_window_s: float,
        sla_s: float,
    ) -> TaskSet:
        return _fake_task_set(scenario_id, case_id, int(seed))

    def fake_simulate(
        scenario_id: str,
        solution: Any,
        network: Any,
        task_set: Any,
        config: SimulationConfig,
        aircraft_config: Any,
    ) -> SimulationResult:
        assert scenario_id == "scn-new"
        assert str(network.scenario_id) == "scn-new"
        return _fake_simulation_result(scenario_id, solution, task_set, config)

    patch_services(
        {
            "lowair.case_bundles.service": FakeModule(
                load_bundle=lambda case_id: bundle,
                load_cells=lambda case_id: [],
                load_buildings=lambda case_id: [],
            ),
            "lowair.simulation.service": FakeModule(
                generate_task_set=fake_generate_task_set,
                simulate=fake_simulate,
            ),
        }
    )

    task_new = client.post(
        "/api/v1/task-sets",
        json={
            "client_request_id": "ts-new-8",
            "scenario_id": "scn-new",
            "orders_per_100_residents_per_day": 8.0,
            "seed": 0,
        },
    )
    assert task_new.status_code == 202, task_new.text
    task_job = wait_for_job(client, task_new.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert task_job["status"] == "succeeded", task_job

    sim = client.post(
        "/api/v1/simulation-runs",
        json={
            "client_request_id": "sim-same-sol",
            "solution_id": "sol-same",
            "task_set_id": FIXED_TASK_SET_ID,
            "simulation_config": {"start_utc": "2024-06-01T08:00:00Z"},
        },
    )
    assert sim.status_code == 202, sim.text
    sim_job = wait_for_job(client, sim.json()["job_id"], ("succeeded", "failed"), timeout=60)
    assert sim_job["status"] == "succeeded", sim_job
