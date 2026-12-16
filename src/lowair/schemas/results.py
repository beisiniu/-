"""模块间结果对象。与 objects.py 同为冻结契约。"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import Field

from .common import FiniteFloat, OptFiniteFloat
from .objects import (
    DemandCell,
    Event,
    FrozenModel,
    Receiver,
    Route,
    ServiceEdge,
    SimulationConfig,
    Site,
    Task,
)


class NetworkResult(FrozenModel):
    network_id: str
    scenario_id: str
    case_id: str
    candidates: list[Site]
    receivers: list[Receiver]
    cells: list[DemandCell]
    routes: list[Route]
    edges: list[ServiceEdge]
    grid_meta: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    input_hash: str
    runtime_ms: FiniteFloat


class TaskSet(FrozenModel):
    task_set_id: str
    scenario_id: str
    case_id: str
    tasks: list[Task]
    params: dict[str, Any] = Field(default_factory=dict)
    hash: str
    generated_at: str


class SimulationMetrics(FrozenModel):
    released: int
    #: D12：已排程但停止时刻尚未释放的任务数（released + not_released = 任务总数）
    not_released: int = 0
    delivered: int
    on_time: int
    rejected: int
    overdue: int
    unfinished: int
    local_delivered: int
    flight_delivered: int
    completion_rate: FiniteFloat
    on_time_rate: FiniteFloat
    on_time_rate_of_delivered: OptFiniteFloat = None
    mean_delivery_s: OptFiniteFloat = None
    p90_delivery_s: OptFiniteFloat = None
    delivered_sample: int = 0
    total_drones: int = 0
    peak_queue: int = 0


class SimulationResult(FrozenModel):
    result_id: str
    solution_id: str
    task_set_id: str
    scenario_id: str
    events: list[Event]
    task_states: list[Task]
    metrics: SimulationMetrics
    config: SimulationConfig
    input_hash: str
    runtime_ms: FiniteFloat
    warnings: list[str] = Field(default_factory=list)
