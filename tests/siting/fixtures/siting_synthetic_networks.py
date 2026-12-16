"""合成 ``NetworkResult`` 夹具（仅用于 siting/decisions 测试，不进入真实城市数据层）。

所有夹具都是显式合成的：候选、需求、接收点与服务边都由本文件构造，
不依赖路由模块，也不代表 Delft 的真实网络。
"""

from __future__ import annotations

from typing import Iterable, Optional, Sequence

from lowair.hashing import stable_hash
from lowair.schemas import (
    DemandCell,
    ErrorCode,
    EvidenceStatus,
    ExposureMetrics,
    GeometryScreenStatus,
    ModelStatus,
    PermissionStatus,
    Receiver,
    Route,
    RouteChecks,
    RoutePolicy,
    ServiceEdge,
    ServiceMode,
    Site,
    SitingConfig,
)
from lowair.schemas.results import NetworkResult


# ---------------------------------------------------------------------------
# 基础对象
# ---------------------------------------------------------------------------
def _square(x: float, y: float, size: float = 10.0) -> dict:
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [x, y],
                [x + size, y],
                [x + size, y + size],
                [x, y + size],
                [x, y],
            ]
        ],
    }


def make_site(
    site_id: str,
    *,
    index: int = 0,
    roof_id: Optional[str] = None,
    cost: Optional[float] = None,
    capacity: Optional[float] = None,
) -> Site:
    return Site(
        site_id=site_id,
        roof_id=roof_id or f"roof_{site_id}",
        building_id=f"bld_{site_id}",
        position_rd=[float(index * 20), 0.0],
        roof_nap_m=20.0,
        geometry_screen_status=GeometryScreenStatus.PASSED,
        rejection_reasons=[],
        permission_status=PermissionStatus.UNKNOWN,
        capacity_assumed=capacity,
        cost_assumed=cost,
    )


def make_cell(
    cell_id: str,
    weight: float,
    *,
    index: int = 0,
    receiver_id: Optional[str] = None,
    population: Optional[float] = None,
    unknown_fields: Sequence[str] = (),
) -> DemandCell:
    return DemandCell(
        cell_id=cell_id,
        polygon_rd=_square(float(index * 20), 100.0),
        year=2024,
        population_count=population,
        housing_count=None,
        unknown_fields=list(unknown_fields),
        clip_fraction=1.0,
        demand_weight=float(weight),
        receiver_id=receiver_id,
    )


def make_receiver(
    receiver_id: str,
    *,
    roof_id: Optional[str] = None,
    index: int = 0,
    matched_cells: Sequence[str] = (),
) -> Receiver:
    return Receiver(
        receiver_id=receiver_id,
        roof_id=roof_id or f"roof_{receiver_id}",
        position_rd=[float(index * 20), 100.0],
        roof_nap_m=15.0,
        matched_cells=list(matched_cells),
        last_leg_distance_m_proxy=25.0,
        evidence_status=EvidenceStatus.ASSUMED,
    )


def make_route(route_id: str, from_id: str, to_id: str, flight_s: float) -> Route:
    return Route(
        route_id=route_id,
        from_id=from_id,
        to_id=to_id,
        polyline_rd_nap=[[0.0, 0.0, 20.0], [0.0, 0.0, 40.0], [10.0, 10.0, 40.0]],
        policy=RoutePolicy.SHORTEST,
        cruise_nap_m=40.0,
        horizontal_m=100.0,
        vertical_m=20.0,
        flight_s=float(flight_s),
        exposure_metrics=ExposureMetrics(evaluated=False),
        checks=RouteChecks(),
        model_status=ModelStatus.FEASIBLE,
        evidence_status=EvidenceStatus.ASSUMED,
        input_hash=stable_hash("route", route_id, from_id, to_id, flight_s),
    )


def make_edge(
    candidate_id: str,
    cell_id: str,
    *,
    eligible: bool = True,
    delivery_s: Optional[float] = 60.0,
    mode: ServiceMode = ServiceMode.FLIGHT,
    receiver_id: Optional[str] = None,
    reason_codes: Iterable[ErrorCode] = (),
) -> ServiceEdge:
    return ServiceEdge(
        candidate_id=candidate_id,
        cell_id=cell_id,
        receiver_id=receiver_id,
        service_mode=mode,
        outbound_id=None if mode == ServiceMode.LOCAL else f"out_{candidate_id}_{cell_id}",
        return_id=None if mode == ServiceMode.LOCAL else f"ret_{candidate_id}_{cell_id}",
        delivery_s_without_queue=delivery_s,
        sortie_flight_s=None if mode == ServiceMode.LOCAL else delivery_s,
        eligible=eligible,
        reason_codes=list(reason_codes),
        input_hash=stable_hash("edge", candidate_id, cell_id, eligible, delivery_s),
    )


def build_network(
    *,
    candidates: Sequence[Site],
    cells: Sequence[DemandCell],
    receivers: Sequence[Receiver],
    edges: Sequence[ServiceEdge],
    routes: Sequence[Route] = (),
    network_id: str = "syn_network",
    scenario_id: str = "syn_scenario",
    case_id: str = "syn_case",
) -> NetworkResult:
    input_hash = stable_hash(
        "synthetic_network",
        [c.model_dump(mode="json") for c in candidates],
        [c.model_dump(mode="json") for c in cells],
        [r.model_dump(mode="json") for r in receivers],
        [e.model_dump(mode="json") for e in edges],
    )
    return NetworkResult(
        network_id=network_id,
        scenario_id=scenario_id,
        case_id=case_id,
        candidates=list(candidates),
        receivers=list(receivers),
        cells=list(cells),
        routes=list(routes),
        edges=list(edges),
        grid_meta={"synthetic": True, "note": "测试用合成网络，非真实城市数据"},
        warnings=[],
        input_hash=input_hash,
        runtime_ms=0.0,
    )


def siting_config(
    *,
    k_max: int = 10,
    budget: Optional[float] = None,
    forced: Sequence[str] = (),
    disabled: Sequence[str] = (),
    weight_scale: int = 1000,
    time_limit_s: float = 20.0,
    mip_rel_gap: float = 0.0,
    capacity_enabled: bool = False,
    capacity_per_site_tasks: Optional[float] = None,
    capacity_orders_per_100_residents_per_day: Optional[float] = None,
    capacity_window_s: float = 28800.0,
) -> SitingConfig:
    return SitingConfig(
        k_max=k_max,
        budget_assumed=budget,
        forced_sites=list(forced),
        disabled_sites=list(disabled),
        candidate_cap=60,
        weight_scale=weight_scale,
        time_limit_s=time_limit_s,
        mip_rel_gap=mip_rel_gap,
        capacity_enabled=capacity_enabled,
        capacity_per_site_tasks=capacity_per_site_tasks,
        capacity_orders_per_100_residents_per_day=capacity_orders_per_100_residents_per_day,
        capacity_window_s=capacity_window_s,
    )


def _network_from_spec(
    cover: dict[str, dict[str, float]],
    weights: dict[str, float],
    *,
    costs: Optional[dict[str, float]] = None,
    receivers: Optional[dict[str, str]] = None,
    no_receiver_cells: Sequence[str] = (),
) -> NetworkResult:
    """按 {候选: {需求: 交付秒}} 构造网络。"""

    candidates = [
        make_site(site_id, index=idx, cost=None if costs is None else costs.get(site_id))
        for idx, site_id in enumerate(sorted(cover))
    ]
    cell_ids = sorted(weights)
    receiver_map = receivers or {cid: f"rcv_{cid}" for cid in cell_ids}
    cells = [
        make_cell(
            cid,
            weights[cid],
            index=idx,
            receiver_id=None if cid in set(no_receiver_cells) else receiver_map.get(cid),
            population=weights[cid],
        )
        for idx, cid in enumerate(cell_ids)
    ]
    receiver_objs = [
        make_receiver(receiver_map[cid], index=idx, matched_cells=[cid])
        for idx, cid in enumerate(cell_ids)
        if cid not in set(no_receiver_cells)
    ]
    edges = [
        make_edge(
            site_id,
            cell_id,
            delivery_s=time_s,
            receiver_id=receiver_map.get(cell_id),
        )
        for site_id, served in sorted(cover.items())
        for cell_id, time_s in sorted(served.items())
    ]
    return build_network(
        candidates=candidates,
        cells=cells,
        receivers=receiver_objs,
        edges=edges,
    )


# ---------------------------------------------------------------------------
# 具名夹具
# ---------------------------------------------------------------------------
def truth_example() -> NetworkResult:
    """03 契约 §10.1 真值例：A={1,2,3,4}、B={1,2,5}、C={3,4,6}，K=2。

    贪心 5（先 A 后 C），最优 6（B+C）。
    """

    cover = {
        "A": {"1": 10.0, "2": 12.0, "3": 14.0, "4": 16.0},
        "B": {"1": 8.0, "2": 9.0, "5": 11.0},
        "C": {"3": 7.0, "4": 13.0, "6": 15.0},
    }
    weights = {cid: 1.0 for cid in ("1", "2", "3", "4", "5", "6")}
    return _network_from_spec(cover, weights)


def z_lock_example() -> NetworkResult:
    """同覆盖水平下有多种 z 集合：固定阶段 1 的 z 会锁死更差的服务代价。

    格 1(权重6)、2(权重4) 由 A 服务且很快；格 3(权重10) 由 B 服务但很慢。
    K=1 时阶段 1 最优覆盖 10，A 与 B 都能达到；正确阶段 2 选 A。
    """

    cover = {
        "A": {"1": 1.0, "2": 1.0},
        "B": {"3": 100.0},
    }
    weights = {"1": 6.0, "2": 4.0, "3": 10.0}
    return _network_from_spec(cover, weights)


def full_coverage_city() -> NetworkResult:
    """全部需求都能被覆盖的小城区：用于验证基线不会提前停在一站。"""

    cover = {
        "S1": {"c1": 90.0, "c2": 95.0, "c3": 120.0, "c4": 140.0},
        "S2": {"c1": 40.0, "c2": 45.0, "c3": 60.0, "c4": 70.0},
        "S3": {"c3": 30.0, "c4": 35.0, "c1": 200.0, "c2": 210.0},
    }
    weights = {"c1": 10.0, "c2": 20.0, "c3": 30.0, "c4": 40.0}
    return _network_from_spec(cover, weights)


def no_improvement_network() -> NetworkResult:
    """三个候选覆盖同一批需求且时效完全相同：新增覆盖与时间改善都为 0。"""

    cover = {
        "S1": {"c1": 50.0, "c2": 60.0},
        "S2": {"c1": 50.0, "c2": 60.0},
        "S3": {"c1": 50.0, "c2": 60.0},
    }
    weights = {"c1": 10.0, "c2": 20.0}
    return _network_from_spec(cover, weights)


def no_eligible_edges() -> NetworkResult:
    """所有边都不可用（NO_PATH）。"""

    candidates = [make_site("A", index=0), make_site("B", index=1)]
    cells = [
        make_cell("1", 5.0, index=0, receiver_id="rcv_1", population=5.0),
        make_cell("2", 7.0, index=1, receiver_id="rcv_2", population=7.0),
    ]
    receivers = [
        make_receiver("rcv_1", index=0, matched_cells=["1"]),
        make_receiver("rcv_2", index=1, matched_cells=["2"]),
    ]
    edges = [
        make_edge(
            "A", "1", eligible=False, delivery_s=None, reason_codes=[ErrorCode.NO_PATH]
        ),
        make_edge(
            "B", "2", eligible=False, delivery_s=None, reason_codes=[ErrorCode.NO_PATH]
        ),
    ]
    return build_network(
        candidates=candidates, cells=cells, receivers=receivers, edges=edges
    )


def zero_weight_network() -> NetworkResult:
    """全部需求权重为 0。"""

    cover = {"A": {"1": 10.0}, "B": {"2": 20.0}}
    weights = {"1": 0.0, "2": 0.0}
    return _network_from_spec(cover, weights)


def budget_network() -> NetworkResult:
    """带假设建设成本的预算实例：A 便宜但只覆盖一半，B 贵但全覆盖。"""

    cover = {
        "A": {"1": 20.0, "2": 25.0},
        "B": {"1": 15.0, "2": 18.0, "3": 22.0, "4": 30.0},
    }
    weights = {"1": 10.0, "2": 10.0, "3": 10.0, "4": 10.0}
    return _network_from_spec(cover, weights, costs={"A": 100.0, "B": 250.0})


def disabled_network() -> NetworkResult:
    """停用点实例：B 被停用后，格 3 只能由 B 服务。"""

    cover = {
        "A": {"1": 20.0, "2": 25.0},
        "B": {"3": 15.0},
    }
    weights = {"1": 10.0, "2": 10.0, "3": 10.0}
    return _network_from_spec(cover, weights)


def mixed_reason_network() -> NetworkResult:
    """覆盖多种未覆盖原因：无接收点、无边、边被拒、停用、预算。"""

    candidates = [
        make_site("A", index=0, cost=100.0),
        make_site("B", index=1, cost=300.0),
        make_site("C", index=2, cost=200.0),
    ]
    cells = [
        make_cell("n1", 10.0, index=0, receiver_id=None, population=10.0),
        make_cell("n2", 10.0, index=1, receiver_id="rcv_n2", population=10.0),
        make_cell("n3", 10.0, index=2, receiver_id="rcv_n3", population=10.0),
        make_cell("n4", 10.0, index=3, receiver_id="rcv_n4", population=10.0),
        make_cell("n5", 10.0, index=4, receiver_id="rcv_n5", population=10.0),
    ]
    receivers = [
        make_receiver("rcv_n2", index=1, matched_cells=["n2"]),
        make_receiver("rcv_n3", index=2, matched_cells=["n3"]),
        make_receiver("rcv_n4", index=3, matched_cells=["n4"]),
        make_receiver("rcv_n5", index=4, matched_cells=["n5"]),
    ]
    edges = [
        # n1 无接收点：没有边记录
        # n2 有接收点但没有任何边记录
        make_edge(
            "A",
            "n3",
            eligible=False,
            delivery_s=None,
            receiver_id="rcv_n3",
            reason_codes=[ErrorCode.NO_PATH],
        ),
        make_edge(
            "B",
            "n3",
            eligible=False,
            delivery_s=None,
            receiver_id="rcv_n3",
            reason_codes=[ErrorCode.ENDURANCE_LIMIT],
        ),
        make_edge("C", "n4", delivery_s=30.0, receiver_id="rcv_n4"),
        make_edge("A", "n5", delivery_s=40.0, receiver_id="rcv_n5"),
    ]
    return build_network(
        candidates=candidates, cells=cells, receivers=receivers, edges=edges
    )


def outage_network() -> NetworkResult:
    """停站实例：站点 S1 的屋顶同时是接收点 rcv_shared 的屋顶。"""

    candidates = [
        make_site("S1", index=0, roof_id="roof_shared"),
        make_site("S2", index=1, roof_id="roof_s2"),
    ]
    cells = [
        make_cell("c1", 10.0, index=0, receiver_id="rcv_shared", population=10.0),
        make_cell("c2", 10.0, index=1, receiver_id="rcv_other", population=10.0),
    ]
    receivers = [
        make_receiver("rcv_shared", roof_id="roof_shared", index=0, matched_cells=["c1"]),
        make_receiver("rcv_other", roof_id="roof_other", index=1, matched_cells=["c2"]),
    ]
    edges = [
        make_edge("S1", "c1", delivery_s=30.0, receiver_id="rcv_shared"),
        make_edge("S1", "c2", delivery_s=35.0, receiver_id="rcv_other"),
        make_edge("S2", "c1", delivery_s=50.0, receiver_id="rcv_shared"),
        make_edge("S2", "c2", delivery_s=55.0, receiver_id="rcv_other"),
    ]
    return build_network(
        candidates=candidates, cells=cells, receivers=receivers, edges=edges
    )


def capacity_example() -> NetworkResult:
    """P1 容量版合成实例（权重即窗口内假设任务数：orders=100/百人/日，window=86400s）。

    - 候选 A、B，K=1；格 c1(w=6)、c2(w=4)、c3(w=2)、c4(w=10)；
    - A 服务全部四格；B 服务全部四格但 c1 很慢；
    - 单站容量 C=8：c4 的 q=10 > 8 单站永远无法接入（不可拆分）；
      c1+c2 的 q=10 > 8 无法同站；最优容量解覆盖 c1+c3（权重 8，A 更快）。

    无容量时最优覆盖全部四格（权重 22），会违反容量 C=8。
    """

    cover = {
        "A": {"c1": 10.0, "c2": 12.0, "c3": 100.0, "c4": 20.0},
        "B": {"c1": 50.0, "c2": 20.0, "c3": 5.0, "c4": 25.0},
    }
    weights = {"c1": 6.0, "c2": 4.0, "c3": 2.0, "c4": 10.0}
    return _network_from_spec(cover, weights)


def random_instance(
    seed: int,
    *,
    n_candidates: int = 5,
    n_cells: int = 6,
    density: float = 0.5,
    with_costs: bool = False,
) -> NetworkResult:
    """可复现的随机小实例（用于与穷举对照）。"""

    import numpy as np

    rng = np.random.default_rng(seed)
    candidate_ids = [f"S{idx}" for idx in range(n_candidates)]
    cell_ids = [f"C{idx}" for idx in range(n_cells)]
    weights = {
        cid: float(rng.integers(1, 9)) for cid in cell_ids
    }
    cover: dict[str, dict[str, float]] = {}
    for site_id in candidate_ids:
        served: dict[str, float] = {}
        for cell_id in cell_ids:
            if rng.random() < density:
                served[cell_id] = float(rng.integers(5, 60))
        cover[site_id] = served
    costs = (
        {site_id: float(rng.integers(50, 300)) for site_id in candidate_ids}
        if with_costs
        else None
    )
    return _network_from_spec(cover, weights, costs=costs)
