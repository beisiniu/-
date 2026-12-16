"""D 仿真的公开入口。签名与 lowair.interfaces.SimulationService 完全一致。"""

from __future__ import annotations

from ..schemas import (
    AircraftConfig,
    DemandCell,
    NetworkResult,
    SimulationConfig,
    SimulationResult,
    Solution,
    TaskSet,
)
from . import engine, tasks


class SimulationService:
    """一天任务仿真：合成任务集生成 + SimPy 事件仿真。

    需求是明确合成的模型输入，本模块不做需求预测，也不做飞控仿真。
    """

    def generate_task_set(
        self,
        scenario_id: str,
        case_id: str,
        cells: list[DemandCell],
        orders_per_100_residents_per_day: float,
        seed: int,
        goods_mass_kg: float,
        goods_volume_cm3: float,
        release_window_s: float,
        sla_s: float,
    ) -> TaskSet:
        return tasks.generate_task_set(
            scenario_id=scenario_id,
            case_id=case_id,
            cells=cells,
            orders_per_100_residents_per_day=orders_per_100_residents_per_day,
            seed=seed,
            goods_mass_kg=goods_mass_kg,
            goods_volume_cm3=goods_volume_cm3,
            release_window_s=release_window_s,
            sla_s=sla_s,
        )

    def simulate(
        self,
        scenario_id: str,
        solution: Solution,
        network: NetworkResult,
        task_set: TaskSet,
        config: SimulationConfig,
        aircraft_config: AircraftConfig,
    ) -> SimulationResult:
        return engine.run_simulation(
            scenario_id=scenario_id,
            solution=solution,
            network=network,
            task_set=task_set,
            config=config,
            aircraft_config=aircraft_config,
        )


__all__ = ["SimulationService"]
