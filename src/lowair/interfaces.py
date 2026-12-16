"""各模块必须实现的函数签名（冻结）。实现方不得改动签名；如需变更，交总协调者。

约定：
- 所有函数纯本地运行，不联网；只有 prepare 阶段可联网且代理为显式可选参数。
- 所有函数返回 schemas 中的冻结对象，不得返回自定义 dict 充当契约。
- 输入 hash 一律用 lowair.hashing.stable_hash 计算。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from .schemas import (
    AircraftConfig,
    BenchmarkResult,
    Building,
    CaseBundle,
    DecisionResult,
    DemandCell,
    Receiver,
    RoofFace,
    Route,
    RouteConfig,
    SimulationConfig,
    SimulationResult,
    Site,
    SitingAlgorithm,
    SitingConfig,
    Solution,
    Task,
    WeatherSnapshot,
)
from .schemas.api import CaseSummary, PrepareRunRequest
from .schemas.results import NetworkResult, TaskSet


class DataService(Protocol):
    """A 数据工程：sources/ normalize/ case_bundles/"""

    def list_cases(self) -> list[CaseSummary]: ...

    def prepare_case(self, request: PrepareRunRequest) -> CaseBundle: ...

    def load_bundle(self, case_id: str) -> CaseBundle: ...

    def load_buildings(self, case_id: str) -> list[Building]: ...

    def load_cells(self, case_id: str) -> list[DemandCell]: ...

    def load_weather(self, case_id: str) -> WeatherSnapshot: ...

    def raw_cityjson_paths(self, case_id: str) -> list[Path]: ...


class RoofService(Protocol):
    """B 空间：roofs/ receivers/"""

    def extract_roof_faces(
        self, cityjson_paths: list[Path], buildings: list[Building]
    ) -> list[RoofFace]: ...

    def screen_sites(
        self,
        roof_faces: list[RoofFace],
        buildings: list[Building],
        route_config: RouteConfig,
    ) -> list[Site]: ...

    def stratify_candidates(
        self, sites: list[Site], cap: int, forced_sites: list[str]
    ) -> list[Site]: ...

    def match_receivers(
        self,
        cells: list[DemandCell],
        roof_faces: list[RoofFace],
        max_distance_m: float = 100.0,
        *,
        buildings: list[Building] | None = None,
        route_config: RouteConfig | None = None,
    ) -> tuple[list[Receiver], list[DemandCell]]: ...


class RoutingService(Protocol):
    """B 空间：routing/ risk/"""

    def build_network(
        self,
        scenario_id: str,
        case_id: str,
        bbox_rd: list[float],
        buildings: list[Building],
        cells: list[DemandCell],
        candidates: list[Site],
        receivers: list[Receiver],
        route_config: RouteConfig,
        aircraft_config: AircraftConfig,
        weather: WeatherSnapshot,
        goods_mass_kg: float,
        sla_s: float,
    ) -> NetworkResult: ...


class SitingService(Protocol):
    """C 选址：siting/ decisions/"""

    def solve(
        self,
        network: NetworkResult,
        algorithm: SitingAlgorithm,
        k: int,
        siting_config: SitingConfig,
        budget_assumed: float | None = None,
        seed: int = 0,
    ) -> Solution: ...

    def decide_add_one(
        self, network: NetworkResult, parent: Solution, siting_config: SitingConfig
    ) -> DecisionResult: ...

    def decide_force_site(
        self,
        network: NetworkResult,
        parent: Solution,
        site_id: str,
        siting_config: SitingConfig,
    ) -> DecisionResult: ...

    def decide_outage(
        self,
        network: NetworkResult,
        parent: Solution,
        site_id: str,
        siting_config: SitingConfig,
        receiver_unavailable: bool = False,
    ) -> DecisionResult: ...


class SimulationService(Protocol):
    """D 仿真：simulation/"""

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
    ) -> TaskSet: ...

    def simulate(
        self,
        scenario_id: str,
        solution: Solution,
        network: NetworkResult,
        task_set: TaskSet,
        config: SimulationConfig,
        aircraft_config: AircraftConfig,
    ) -> SimulationResult: ...


class BenchmarkService(Protocol):
    """D 业务验证：benchmark/"""

    def run_amazon_integrity(self, case_id: str) -> BenchmarkResult: ...


class StorageService(Protocol):
    """D 后端：storage/ jobs/ api/ exports/"""

    def create_app(self) -> Any: ...


__all__ = [
    "BenchmarkService",
    "DataService",
    "RoofService",
    "RoutingService",
    "SimulationService",
    "SitingService",
    "StorageService",
    "Task",
]
