"""T05/T06：固定巡航平面路径网络与服务矩阵。

入口 ``build_network`` 的签名与 ``lowair.interfaces.RoutingService`` 完全一致（冻结），
另外提供同签名的 ``RoutingService`` 类实现，便于依赖注入缓存目录与引擎参数。

结果只表示“在所述建筑模型内可行”：没有连续地形、树木、电线、真实空域与运行许可，
``operational_authorization`` 始终是 not_assessed。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..hashing import stable_hash
from ..risk.exposure import build_exposure_metrics, corridor_geometry, sample_polyline
from shapely.geometry import LineString
from ..schemas import (
    AircraftConfig,
    Building,
    DemandCell,
    ErrorCode,
    EvidenceStatus,
    ExposureMetrics,
    GeometryScreenStatus,
    ModelStatus,
    NetworkResult,
    Receiver,
    Route,
    RouteChecks,
    RouteConfig,
    ServiceEdge,
    ServiceMode,
    Site,
    WeatherSnapshot,
)
from ..schemas.common import LowairError
from .cache import DiskNetworkStore, LayeredCache
from .graph import GridGraph, SourceSearch, build_graph, multi_source_dijkstra
from .grid import GRID_MARGIN_M, SpatialModel, build_spatial_model
from .planner import (
    ENDPOINT_CONNECT_RADIUS_M,
    ISSUE_CONFLICT,
    ISSUE_MISSING_HEIGHT,
    ISSUE_NO_FREE_NODE,
    ISSUE_NO_PATH,
    ISSUE_NO_SUPPORT,
    ISSUE_OK,
    ISSUE_OUTSIDE_SUPPORT,
    ISSUE_ROOF_ABOVE_BUILDING,
    ISSUE_ROOF_BELOW_BUILDING,
    ISSUE_SUPPORT_BLOCKS_CRUISE,
    ISSUE_TAKEOFF_ABOVE_CRUISE,
    ISSUE_UNKNOWN_POPULATION,
    ISSUE_VERTICAL_CONFLICT,
    ROOF_BOUNDARY_TOLERANCE_M,
    SMOOTH_LOOKAHEAD,
    Endpoint,
    EndpointResolution,
    PlannedPath,
    plan_route,
    resolve_endpoint,
)
from .time_model import (
    FlightContext,
    delivery_time_s,
    last_leg_time_s,
    leg_flight_time_s,
    round_trip_feasible,
    sla_feasible,
)

#: 算法版本；任何会改变结果的实现改动都必须递增它，使旧缓存失效。
ALGORITHM_VERSION = "routing-1.1.0"

#: 末端代理步行速度（米/秒）。教学假设，不是实测通行时间。
LAST_LEG_SPEED_MPS = 1.2

#: 已废弃（D3）：local 判定只认同一有效屋面 ``site.roof_id == receiver.roof_id``，
#: 不再使用 XY 距离阈值；保留常量仅为兼容旧导入，不参与任何判定。
LOCAL_COINCIDENCE_M = 1.0

#: D3：local 身份规则标识（写入 grid_meta）。
LOCAL_RULE = "same_roof_id"

#: 固定免责说明：结果只是建筑模型内可行。
MODEL_LIMITATION_WARNING = (
    "路径结论仅为“建筑模型内可行”：未评估连续地形、树木、电线、真实空域、运行许可与全程 AGL 限制。"
)


def _issue_to_code(issue: str) -> ErrorCode:
    if issue == ISSUE_MISSING_HEIGHT:
        return ErrorCode.MISSING_HEIGHT
    if issue == ISSUE_UNKNOWN_POPULATION:
        return ErrorCode.UNKNOWN_POPULATION
    if issue in (
        ISSUE_NO_SUPPORT,
        ISSUE_OUTSIDE_SUPPORT,
        ISSUE_ROOF_ABOVE_BUILDING,
        ISSUE_ROOF_BELOW_BUILDING,
        ISSUE_SUPPORT_BLOCKS_CRUISE,
    ):
        return ErrorCode.VALIDATION_ERROR
    return ErrorCode.NO_PATH


@dataclass(frozen=True)
class PairResult:
    """一个 (候选站点, 接收点) 飞行对的完整结果。多个需求网格可共享同一对。"""

    site_id: str
    receiver_id: str
    outbound: Route | None
    inbound: Route | None
    outbound_flight_s: float | None
    return_flight_s: float | None
    sortie_flight_s: float | None
    delivery_s: float | None
    path_ok: bool
    weather_ok: bool
    payload_ok: bool
    endurance_ok: bool | None
    sla_ok: bool | None
    reason_codes: tuple[ErrorCode, ...]
    issue: str
    detail: str


def _route_id(from_id: str, to_id: str, policy_value: str) -> str:
    return f"{from_id}--{to_id}--{policy_value}"


def _site_endpoint(site: Site) -> Endpoint:
    return Endpoint(
        endpoint_id=site.site_id,
        x=float(site.position_rd[0]),
        y=float(site.position_rd[1]),
        roof_nap_m=float(site.roof_nap_m),
        supporting_building_id=site.building_id,
        kind="site",
    )


def _receiver_endpoint(model: SpatialModel, receiver: Receiver) -> Endpoint:
    x = float(receiver.position_rd[0])
    y = float(receiver.position_rd[1])
    support = model.geometry.supporting_building(
        x, y, float(receiver.roof_nap_m), ROOF_BOUNDARY_TOLERANCE_M
    )
    return Endpoint(
        endpoint_id=receiver.receiver_id,
        x=x,
        y=y,
        roof_nap_m=float(receiver.roof_nap_m),
        supporting_building_id=support,
        kind="receiver",
    )


def _is_local(site: Site, receiver: Receiver) -> bool:
    """D3：local 当且仅当同一有效屋面（roof_id 相同）；不再凭 XY 接近判同址。"""
    return site.roof_id == receiver.roof_id


def _site_operating(site: Site) -> bool:
    return (
        site.geometry_screen_status == GeometryScreenStatus.PASSED
        and not site.rejection_reasons
    )


class RoutingService:
    """路径与服务矩阵服务。默认只使用进程内缓存。"""

    def __init__(
        self,
        *,
        cache: LayeredCache | None = None,
        cache_dir: str | Path | None = None,
        margin_m: float = GRID_MARGIN_M,
        connect_radius_m: float = ENDPOINT_CONNECT_RADIUS_M,
        smooth: bool = True,
        lookahead: int = SMOOTH_LOOKAHEAD,
        last_leg_speed_mps: float = LAST_LEG_SPEED_MPS,
        emit_failed_routes: bool = True,
        vertical_use_buffer: bool = True,
    ) -> None:
        self.cache = cache if cache is not None else LayeredCache()
        self.disk = DiskNetworkStore(Path(cache_dir)) if cache_dir is not None else None
        self.margin_m = float(margin_m)
        self.connect_radius_m = float(connect_radius_m)
        self.smooth = bool(smooth)
        self.lookahead = int(lookahead)
        self.last_leg_speed_mps = float(last_leg_speed_mps)
        self.emit_failed_routes = bool(emit_failed_routes)
        # 竖直段是否套用巡航平面的水平缓冲轮廓（保守默认 True）。
        self.vertical_use_buffer = bool(vertical_use_buffer)

    # ------------------------------------------------------------------ 入口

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
    ) -> NetworkResult:
        started = time.perf_counter()
        buildings = list(buildings)
        cells = list(cells)
        candidates = list(candidates)
        receivers = list(receivers)

        if not math.isfinite(float(sla_s)) or float(sla_s) <= 0.0:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "sla_s must be a positive finite number")
        if not math.isfinite(float(goods_mass_kg)) or float(goods_mass_kg) < 0.0:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "goods_mass_kg must be a non-negative finite number")
        if self.last_leg_speed_mps <= 0.0:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "last_leg_speed_mps must be positive")

        case_key = stable_hash("case", ALGORITHM_VERSION, case_id, list(bbox_rd), buildings, cells)
        grid_key = stable_hash(
            "grid",
            case_key,
            float(route_config.grid_step_m),
            float(route_config.buffer_m),
            float(route_config.vertical_clearance_m),
            float(route_config.cruise_nap_m),
            bool(route_config.allow_unknown_passage),
            route_config.unknown_upper_bound_proxy,
            self.margin_m,
        )
        model: SpatialModel | None = self.cache.get("grid", grid_key)
        if model is None:
            try:
                model = build_spatial_model(
                    buildings, cells, bbox_rd, route_config, margin_m=self.margin_m
                )
            except ValueError as error:
                raise LowairError(ErrorCode.VALIDATION_ERROR, str(error)) from error
            self.cache.put("grid", grid_key, model)

        reference = model.population_reference
        input_hash = stable_hash(
            "network",
            ALGORITHM_VERSION,
            case_key,
            sorted(candidates, key=lambda site: site.site_id),
            sorted(receivers, key=lambda item: item.receiver_id),
            route_config,
            aircraft_config,
            weather,
            float(goods_mass_kg),
            float(sla_s),
            reference.value,
            reference.mode,
            self.margin_m,
            self.connect_radius_m,
            self.smooth,
            self.lookahead,
            self.last_leg_speed_mps,
            self.emit_failed_routes,
            self.vertical_use_buffer,
        )

        cached = self.cache.get("network", input_hash)
        if cached is None and self.disk is not None:
            cached = self.disk.load(input_hash)
            if cached is not None:
                self.cache.put("network", input_hash, cached)
        if cached is not None:
            return cached.model_copy(
                update={
                    "scenario_id": scenario_id,
                    "runtime_ms": (time.perf_counter() - started) * 1000.0,
                }
            )

        graph_key = stable_hash(
            "graph",
            grid_key,
            route_config.policy.value,
            float(route_config.risk_lambda),
            reference.value,
            reference.mode,
        )
        graph: GridGraph | None = self.cache.get("graph", graph_key)
        if graph is None:
            graph = build_graph(model, route_config.policy, float(route_config.risk_lambda))
            self.cache.put("graph", graph_key, graph)

        context = FlightContext.build(aircraft_config, weather, float(goods_mass_kg))
        warnings: list[str] = []

        receivers_by_id = {receiver.receiver_id: receiver for receiver in receivers}
        receiver_by_cell: dict[str, str] = {}
        for receiver in receivers:
            for cell_id in receiver.matched_cells:
                receiver_by_cell.setdefault(cell_id, receiver.receiver_id)
        for cell in cells:
            if cell.receiver_id is None and cell.cell_id in receiver_by_cell:
                warnings.append(
                    f"需求网格 {cell.cell_id} 的 receiver_id 为空，但接收点 "
                    f"{receiver_by_cell[cell.cell_id]} 的 matched_cells 声明了它；"
                    "按 matched_cells 采用，接收映射应在场景冻结前修正。"
                )
            elif cell.receiver_id is not None and cell.receiver_id not in receivers_by_id:
                warnings.append(
                    f"需求网格 {cell.cell_id} 指向不存在的接收点 {cell.receiver_id}；按 NO_RECEIVER 处理。"
                )
        # 返回的 cells 必须带上与 receivers 一致的接收映射，否则下游选址会把
        # 未覆盖原因误判为 NO_RECEIVER，并误报 no_receiver_cell_count。
        cells = [
            cell.model_copy(update={"receiver_id": receiver_by_cell[cell.cell_id]})
            if cell.receiver_id is None and cell.cell_id in receiver_by_cell
            else cell
            for cell in cells
        ]

        ordered_candidates = sorted(candidates, key=lambda site: site.site_id)
        ordered_cells = sorted(cells, key=lambda cell: cell.cell_id)

        site_endpoints = {site.site_id: _site_endpoint(site) for site in ordered_candidates}
        receiver_endpoints = {
            receiver.receiver_id: _receiver_endpoint(model, receiver)
            for receiver in sorted(receivers, key=lambda item: item.receiver_id)
        }
        unsupported = [
            receiver_id
            for receiver_id, endpoint in receiver_endpoints.items()
            if not endpoint.supporting_building_id
        ]
        if unsupported:
            warnings.append(
                f"{len(unsupported)} 个接收点无法在建筑轮廓内找到支撑建筑"
                f"（示例 {unsupported[:5]}）：对应端点按数据不一致处理，不给予出入站豁免。"
            )

        site_resolutions: dict[str, EndpointResolution] = {}
        receiver_resolutions: dict[str, EndpointResolution] = {}
        for site in ordered_candidates:
            site_resolutions[site.site_id] = resolve_endpoint(
                model,
                graph,
                site_endpoints[site.site_id],
                connect_radius_m=self.connect_radius_m,
                vertical_use_buffer=self.vertical_use_buffer,
            )
        for receiver_id, endpoint in receiver_endpoints.items():
            receiver_resolutions[receiver_id] = resolve_endpoint(
                model,
                graph,
                endpoint,
                connect_radius_m=self.connect_radius_m,
                vertical_use_buffer=self.vertical_use_buffer,
            )

        # 需要飞行边的接收点（被至少一个需求网格引用）。
        needed_receivers: list[str] = []
        for cell in ordered_cells:
            receiver_id = cell.receiver_id or receiver_by_cell.get(cell.cell_id)
            if receiver_id and receiver_id in receivers_by_id and receiver_id not in needed_receivers:
                needed_receivers.append(receiver_id)
        needed_receivers.sort()

        searches: dict[str, SourceSearch] = {}
        if context.routable:
            sources: list[int] = []
            source_sites: list[str] = []
            for site in ordered_candidates:
                resolution = site_resolutions[site.site_id]
                if resolution.ok and resolution.node >= 0:
                    sources.append(resolution.node)
                    source_sites.append(site.site_id)
            if sources:
                distance, predecessor = multi_source_dijkstra(graph, sources)
                for position, site_id in enumerate(source_sites):
                    searches[site_id] = SourceSearch(
                        node=sources[position],
                        distance=distance[position],
                        predecessor=predecessor[position],
                    )

        pair_results: dict[tuple[str, str], PairResult] = {}
        routes: list[Route] = []
        for site in ordered_candidates:
            for receiver_id in needed_receivers:
                receiver = receivers_by_id[receiver_id]
                if _is_local(site, receiver):
                    continue
                key = (site.site_id, receiver_id)
                result = self._compute_pair(
                    model=model,
                    graph=graph,
                    context=context,
                    site=site,
                    receiver=receiver,
                    source_endpoint=site_endpoints[site.site_id],
                    target_endpoint=receiver_endpoints[receiver_id],
                    source_resolution=site_resolutions[site.site_id],
                    target_resolution=receiver_resolutions[receiver_id],
                    search=searches.get(site.site_id),
                    route_config=route_config,
                    aircraft=aircraft_config,
                    sla_s=float(sla_s),
                    input_hash=input_hash,
                )
                pair_results[key] = result
                for route in (result.outbound, result.inbound):
                    if route is None:
                        continue
                    if not result.path_ok and not self.emit_failed_routes:
                        continue
                    routes.append(route)

        edges: list[ServiceEdge] = []
        local_edge_count = 0
        missing_last_leg: set[str] = set()
        for site in ordered_candidates:
            for cell in ordered_cells:
                receiver_id = cell.receiver_id or receiver_by_cell.get(cell.cell_id)
                if not receiver_id or receiver_id not in receivers_by_id:
                    edges.append(
                        ServiceEdge(
                            candidate_id=site.site_id,
                            cell_id=cell.cell_id,
                            receiver_id=receiver_id,
                            service_mode=ServiceMode.FLIGHT,
                            outbound_id=None,
                            return_id=None,
                            delivery_s_without_queue=None,
                            sortie_flight_s=None,
                            eligible=False,
                            reason_codes=[ErrorCode.NO_RECEIVER],
                            input_hash=input_hash,
                        )
                    )
                    continue
                receiver = receivers_by_id[receiver_id]
                if _is_local(site, receiver):
                    local_edge_count += 1
                    edges.append(
                        self._local_edge(
                            site=site,
                            cell=cell,
                            receiver=receiver,
                            aircraft=aircraft_config,
                            sla_s=float(sla_s),
                            input_hash=input_hash,
                            missing_last_leg=missing_last_leg,
                        )
                    )
                    continue
                result = pair_results[(site.site_id, receiver_id)]
                edges.append(
                    self._flight_edge(
                        site=site,
                        cell=cell,
                        receiver=receiver,
                        result=result,
                        input_hash=input_hash,
                    )
                )

        self._collect_warnings(
            warnings,
            model=model,
            context=context,
            route_config=route_config,
            local_edge_count=local_edge_count,
            missing_last_leg=missing_last_leg,
            pair_results=pair_results,
        )

        grid_meta: dict[str, Any] = dict(model.stats)
        grid_meta.update(
            {
                "algorithm_version": ALGORITHM_VERSION,
                "policy": route_config.policy.value,
                "risk_lambda": float(route_config.risk_lambda),
                "cruise_nap_m": float(route_config.cruise_nap_m),
                "vertical_clearance_m": float(route_config.vertical_clearance_m),
                "buffer_m": float(route_config.buffer_m),
                "corridor_half_width_m": float(route_config.corridor_half_width_m),
                "endpoint_connect_radius_m": self.connect_radius_m,
                "smoothing_enabled": self.smooth,
                "smoothing_lookahead": self.lookahead,
                "vertical_check_uses_buffer": self.vertical_use_buffer,
                "last_leg_speed_mps": self.last_leg_speed_mps,
                "local_rule": LOCAL_RULE,
                "density_unit": "persons_per_km2",
                "ground_speed_mps": context.ground_speed_mps,
                "weather_ok": context.weather_ok,
                "payload_ok": context.payload_ok,
                "usable_endurance_s": context.usable_endurance_s,
                "graph_node_count": graph.node_count,
                "graph_edge_count": graph.edge_count,
                "route_count": len(routes),
                "edge_count": len(edges),
                "eligible_edge_count": sum(1 for edge in edges if edge.eligible),
                "local_edge_count": local_edge_count,
                "operational_authorization": "not_assessed",
                "model_limitation": MODEL_LIMITATION_WARNING,
                "assumptions": [
                    "巡航高程是显式假设的固定 NAP 平面，不是 AGL，也不是法律许可线。",
                    "人口密度在源网格内均匀分布；边界格按交叠面积比例汇总。",
                    "末端代理时间 = last_leg_distance_m_proxy / last_leg_speed_mps（教学假设）。",
                    "建筑为 footprint+roof_max 的保守棱柱；缺高度建筑按全高度障碍处理。",
                    "支撑建筑例外仅限同一有效屋面（顶部 1 m 内且不阻挡巡航平面）的竖直出入站范围；"
                    "水平连接线与独立复核不再豁免支撑建筑。",
                    "local 当且仅当同一有效屋面（site.roof_id == receiver.roof_id）。",
                    "暴露密度单位为 人/km²（persons_per_km2）。",
                ],
            }
        )

        result_network = NetworkResult(
            network_id=f"net_{input_hash[:16]}",
            scenario_id=scenario_id,
            case_id=case_id,
            candidates=candidates,
            receivers=receivers,
            cells=cells,
            routes=routes,
            edges=edges,
            grid_meta=grid_meta,
            warnings=warnings,
            input_hash=input_hash,
            runtime_ms=(time.perf_counter() - started) * 1000.0,
        )
        self.cache.put("network", input_hash, result_network)
        if self.disk is not None:
            self.disk.save(input_hash, result_network)
        return result_network

    # ------------------------------------------------------------------ 飞行对

    def _compute_pair(
        self,
        *,
        model: SpatialModel,
        graph: GridGraph,
        context: FlightContext,
        site: Site,
        receiver: Receiver,
        source_endpoint: Endpoint,
        target_endpoint: Endpoint,
        source_resolution: EndpointResolution,
        target_resolution: EndpointResolution,
        search: SourceSearch | None,
        route_config: RouteConfig,
        aircraft: AircraftConfig,
        sla_s: float,
        input_hash: str,
    ) -> PairResult:
        policy_value = route_config.policy.value
        pair_hash = stable_hash("route", input_hash, site.site_id, receiver.receiver_id, policy_value)
        outbound_id = _route_id(site.site_id, receiver.receiver_id, policy_value)
        inbound_id = _route_id(receiver.receiver_id, site.site_id, policy_value)

        reasons: list[ErrorCode] = []
        if not context.weather_ok:
            reasons.append(ErrorCode.WEATHER_LIMIT)
        if not context.payload_ok:
            reasons.append(ErrorCode.PAYLOAD_LIMIT)

        if not context.routable:
            return PairResult(
                site_id=site.site_id,
                receiver_id=receiver.receiver_id,
                outbound=None,
                inbound=None,
                outbound_flight_s=None,
                return_flight_s=None,
                sortie_flight_s=None,
                delivery_s=None,
                path_ok=False,
                weather_ok=context.weather_ok,
                payload_ok=context.payload_ok,
                endurance_ok=None,
                sla_ok=None,
                reason_codes=tuple(dict.fromkeys(reasons + [ErrorCode.WEATHER_LIMIT])),
                issue="weather_ground_speed_not_positive",
                detail="地速≤0，空中时间无定义，未生成路线几何",
            )

        if not source_resolution.ok or not target_resolution.ok:
            issue = source_resolution.issue if not source_resolution.ok else target_resolution.issue
            detail = (
                f"source {site.site_id}: {source_resolution.detail}"
                if not source_resolution.ok
                else f"target {receiver.receiver_id}: {target_resolution.detail}"
            )
            path = plan_route(
                model,
                graph,
                source_endpoint,
                target_endpoint,
                search=search,
                source_resolution=source_resolution,
                target_resolution=target_resolution,
                connect_radius_m=self.connect_radius_m,
                smooth=self.smooth,
                lookahead=self.lookahead,
                vertical_use_buffer=self.vertical_use_buffer,
            )
            reasons.append(_issue_to_code(issue))
            failed = self._failed_routes(
                path=path,
                outbound_id=outbound_id,
                inbound_id=inbound_id,
                site=site,
                receiver=receiver,
                route_config=route_config,
                context=context,
                pair_hash=pair_hash,
            )
            return PairResult(
                site_id=site.site_id,
                receiver_id=receiver.receiver_id,
                outbound=failed[0],
                inbound=failed[1],
                outbound_flight_s=None,
                return_flight_s=None,
                sortie_flight_s=None,
                delivery_s=None,
                path_ok=False,
                weather_ok=context.weather_ok,
                payload_ok=context.payload_ok,
                endurance_ok=None,
                sla_ok=None,
                reason_codes=tuple(dict.fromkeys(reasons)),
                issue=issue,
                detail=detail,
            )

        path = plan_route(
            model,
            graph,
            source_endpoint,
            target_endpoint,
            search=search,
            source_resolution=source_resolution,
            target_resolution=target_resolution,
            connect_radius_m=self.connect_radius_m,
            smooth=self.smooth,
            lookahead=self.lookahead,
            vertical_use_buffer=self.vertical_use_buffer,
        )
        if not path.ok:
            reasons.append(_issue_to_code(path.issue))
            failed = self._failed_routes(
                path=path,
                outbound_id=outbound_id,
                inbound_id=inbound_id,
                site=site,
                receiver=receiver,
                route_config=route_config,
                context=context,
                pair_hash=pair_hash,
            )
            return PairResult(
                site_id=site.site_id,
                receiver_id=receiver.receiver_id,
                outbound=failed[0],
                inbound=failed[1],
                outbound_flight_s=None,
                return_flight_s=None,
                sortie_flight_s=None,
                delivery_s=None,
                path_ok=False,
                weather_ok=context.weather_ok,
                payload_ok=context.payload_ok,
                endurance_ok=None,
                sla_ok=None,
                reason_codes=tuple(dict.fromkeys(reasons)),
                issue=path.issue,
                detail=path.detail,
            )

        outbound_s = leg_flight_time_s(
            path.horizontal_m, path.climb_m, path.descent_m, aircraft, context.ground_speed_mps
        )
        # 返程几何与去程对称，但时间按反向的爬升/下降分别计算。
        return_s = leg_flight_time_s(
            path.horizontal_m, path.descent_m, path.climb_m, aircraft, context.ground_speed_mps
        )
        sortie_s = outbound_s + return_s
        endurance_ok = round_trip_feasible(outbound_s, return_s, aircraft)

        last_leg_s = 0.0
        last_leg_known = receiver.last_leg_distance_m_proxy is not None
        if last_leg_known:
            last_leg_s = last_leg_time_s(
                float(receiver.last_leg_distance_m_proxy), self.last_leg_speed_mps
            )
        delivery_s = delivery_time_s(
            float(aircraft.loading_s), outbound_s, float(aircraft.handover_s), last_leg_s
        )
        sla_ok = sla_feasible(delivery_s, sla_s) if last_leg_known else None

        if not endurance_ok:
            reasons.append(ErrorCode.ENDURANCE_LIMIT)
        if not last_leg_known:
            reasons.append(ErrorCode.PARTIAL_DATA)
        elif not sla_ok:
            reasons.append(ErrorCode.SLA_LIMIT)

        metrics = self._exposure(model, path, route_config)
        evidence = self._evidence_status(model, metrics, path_ok=True)

        checks = RouteChecks(
            obstacle_conflicts=path.obstacle_conflicts,
            corner_cut=path.corner_cut,
            vertical_segment_ok=path.vertical_segment_ok,
            endpoint_connected=path.endpoint_connected,
            smoothed_revalidated=path.smoothed_revalidated,
            weather_ok=context.weather_ok,
            payload_ok=context.payload_ok,
            endurance_ok=endurance_ok,
            sla_ok=sla_ok,
        )
        outbound = Route(
            route_id=outbound_id,
            from_id=site.site_id,
            to_id=receiver.receiver_id,
            polyline_rd_nap=path.polyline_xyz,
            policy=route_config.policy,
            cruise_nap_m=float(route_config.cruise_nap_m),
            horizontal_m=path.horizontal_m,
            vertical_m=path.vertical_m,
            flight_s=outbound_s,
            exposure_metrics=metrics,
            checks=checks,
            model_status=ModelStatus.FEASIBLE,
            evidence_status=evidence,
            input_hash=pair_hash,
        )
        inbound = Route(
            route_id=inbound_id,
            from_id=receiver.receiver_id,
            to_id=site.site_id,
            polyline_rd_nap=list(reversed(path.polyline_xyz)),
            policy=route_config.policy,
            cruise_nap_m=float(route_config.cruise_nap_m),
            horizontal_m=path.horizontal_m,
            vertical_m=path.vertical_m,
            flight_s=return_s,
            exposure_metrics=metrics,
            checks=checks,
            model_status=ModelStatus.FEASIBLE,
            evidence_status=evidence,
            input_hash=pair_hash,
        )
        return PairResult(
            site_id=site.site_id,
            receiver_id=receiver.receiver_id,
            outbound=outbound,
            inbound=inbound,
            outbound_flight_s=outbound_s,
            return_flight_s=return_s,
            sortie_flight_s=sortie_s,
            delivery_s=delivery_s if last_leg_known else None,
            path_ok=True,
            weather_ok=context.weather_ok,
            payload_ok=context.payload_ok,
            endurance_ok=endurance_ok,
            sla_ok=sla_ok,
            reason_codes=tuple(dict.fromkeys(reasons)),
            issue=ISSUE_OK,
            detail="",
        )

    def _failed_routes(
        self,
        *,
        path: PlannedPath,
        outbound_id: str,
        inbound_id: str,
        site: Site,
        receiver: Receiver,
        route_config: RouteConfig,
        context: FlightContext,
        pair_hash: str,
    ) -> tuple[Route, Route]:
        checks = RouteChecks(
            obstacle_conflicts=path.obstacle_conflicts,
            corner_cut=path.corner_cut,
            vertical_segment_ok=path.vertical_segment_ok,
            endpoint_connected=path.endpoint_connected,
            smoothed_revalidated=path.smoothed_revalidated,
            weather_ok=context.weather_ok,
            payload_ok=context.payload_ok,
            endurance_ok=None,
            sla_ok=None,
        )
        metrics = ExposureMetrics(evaluated=False)
        outbound = Route(
            route_id=outbound_id,
            from_id=site.site_id,
            to_id=receiver.receiver_id,
            polyline_rd_nap=[],
            policy=route_config.policy,
            cruise_nap_m=float(route_config.cruise_nap_m),
            horizontal_m=0.0,
            vertical_m=0.0,
            flight_s=0.0,
            exposure_metrics=metrics,
            checks=checks,
            model_status=ModelStatus.INFEASIBLE,
            evidence_status=EvidenceStatus.NOT_ASSESSED,
            input_hash=pair_hash,
        )
        inbound = Route(
            route_id=inbound_id,
            from_id=receiver.receiver_id,
            to_id=site.site_id,
            polyline_rd_nap=[],
            policy=route_config.policy,
            cruise_nap_m=float(route_config.cruise_nap_m),
            horizontal_m=0.0,
            vertical_m=0.0,
            flight_s=0.0,
            exposure_metrics=metrics,
            checks=checks,
            model_status=ModelStatus.INFEASIBLE,
            evidence_status=EvidenceStatus.NOT_ASSESSED,
            input_hash=pair_hash,
        )
        return outbound, inbound

    def _exposure(
        self, model: SpatialModel, path: PlannedPath, route_config: RouteConfig
    ) -> ExposureMetrics:
        cruise_points = path.cruise_points
        corridor = corridor_geometry(cruise_points, float(route_config.corridor_half_width_m))
        sample = sample_polyline(cruise_points, model.spec.step / 2.0)
        straight = None
        if len(cruise_points) >= 2:
            straight = math.hypot(
                cruise_points[-1][0] - cruise_points[0][0],
                cruise_points[-1][1] - cruise_points[0][1],
            )
        cruise_line = (
            LineString([(float(x), float(y)) for x, y in cruise_points])
            if len(cruise_points) >= 2
            else LineString([])
        )
        return build_exposure_metrics(
            cruise_line=cruise_line,
            corridor=corridor,
            source_cells=model.source_cells,
            unknown_region=model.geometry.unknown_region,
            sample=sample,
            density_lookup=model.grid.density_at,
            horizontal_m=path.horizontal_m,
            straight_m=straight,
            population_evaluated=model.population_reference.evaluated,
            allow_unknown_passage=model.allow_unknown_passage,
            unknown_upper_bound_proxy=model.unknown_upper_bound_proxy,
            known_cells=model.known_source_cells,
            known_tree=model._known_source_tree,
        )

    @staticmethod
    def _evidence_status(
        model: SpatialModel, metrics: ExposureMetrics, *, path_ok: bool
    ) -> EvidenceStatus:
        if not path_ok:
            return EvidenceStatus.NOT_ASSESSED
        if metrics.evaluated:
            return EvidenceStatus.DERIVED
        if model.allow_unknown_passage:
            return EvidenceStatus.ASSUMED
        return EvidenceStatus.UNKNOWN

    # ------------------------------------------------------------------ 服务边

    def _local_edge(
        self,
        *,
        site: Site,
        cell: DemandCell,
        receiver: Receiver,
        aircraft: AircraftConfig,
        sla_s: float,
        input_hash: str,
        missing_last_leg: set[str],
    ) -> ServiceEdge:
        reasons: list[ErrorCode] = []
        if not _site_operating(site):
            reasons.append(ErrorCode.VALIDATION_ERROR)
        last_leg_known = receiver.last_leg_distance_m_proxy is not None
        delivery_s: float | None = None
        if last_leg_known:
            last_leg_s = last_leg_time_s(
                float(receiver.last_leg_distance_m_proxy), self.last_leg_speed_mps
            )
            delivery_s = delivery_time_s(
                float(aircraft.loading_s), 0.0, float(aircraft.handover_s), last_leg_s
            )
            if not sla_feasible(delivery_s, sla_s):
                reasons.append(ErrorCode.SLA_LIMIT)
        else:
            missing_last_leg.add(receiver.receiver_id)
            reasons.append(ErrorCode.PARTIAL_DATA)
        return ServiceEdge(
            candidate_id=site.site_id,
            cell_id=cell.cell_id,
            receiver_id=receiver.receiver_id,
            service_mode=ServiceMode.LOCAL,
            outbound_id=None,
            return_id=None,
            delivery_s_without_queue=delivery_s,
            sortie_flight_s=0.0,
            eligible=not reasons,
            reason_codes=reasons,
            input_hash=input_hash,
        )

    def _flight_edge(
        self,
        *,
        site: Site,
        cell: DemandCell,
        receiver: Receiver,
        result: PairResult,
        input_hash: str,
    ) -> ServiceEdge:
        reasons = list(result.reason_codes)
        if not _site_operating(site) and ErrorCode.VALIDATION_ERROR not in reasons:
            reasons.append(ErrorCode.VALIDATION_ERROR)
        keep_failed = result.path_ok or self.emit_failed_routes
        return ServiceEdge(
            candidate_id=site.site_id,
            cell_id=cell.cell_id,
            receiver_id=receiver.receiver_id,
            service_mode=ServiceMode.FLIGHT,
            outbound_id=result.outbound.route_id
            if (result.outbound is not None and keep_failed)
            else None,
            return_id=result.inbound.route_id
            if (result.inbound is not None and keep_failed)
            else None,
            delivery_s_without_queue=result.delivery_s,
            sortie_flight_s=result.sortie_flight_s,
            eligible=not reasons,
            reason_codes=reasons,
            input_hash=input_hash,
        )

    # ------------------------------------------------------------------ 警告

    def _collect_warnings(
        self,
        warnings: list[str],
        *,
        model: SpatialModel,
        context: FlightContext,
        route_config: RouteConfig,
        local_edge_count: int,
        missing_last_leg: set[str],
        pair_results: dict[tuple[str, str], PairResult],
    ) -> None:
        stats = model.stats
        if stats["missing_height_building_count"]:
            warnings.append(
                f"数据不足：{stats['missing_height_building_count']} 栋建筑缺 roof_max_nap_m，"
                "已按所有研究高度下的障碍保守处理（未当作 0 m）。"
            )
        if stats["unknown_source_cell_count"] or stats["unknown_cell_count"]:
            warnings.append(
                f"人口未知区域：{stats['unknown_source_cell_count']} 个源网格未知，"
                f"{stats['unknown_cell_count']} 个细网格被标记 unknown（占比 "
                f"{stats['unknown_cell_fraction']:.4f}）。unknown 不可通行，不等于 0 人。"
            )
        if stats["clipped_source_cell_count"]:
            warnings.append(
                f"{stats['clipped_source_cell_count']} 个源网格被边界裁剪；"
                "密度按 polygon_rd 与 population_count 同域假设计算，格内均匀分布。"
            )
        if not model.population_reference.evaluated:
            warnings.append("人口指标未评估：没有任何有效人口密度值。")
        elif not model.population_reference.enabled:
            warnings.append("全部有效人口密度为 0：人口项已关闭，低暴露策略退化为最短策略。")
        if route_config.allow_unknown_passage:
            warnings.append(
                "上界情景：允许通过 unknown 区域，assumed_exposure 使用冻结代理 "
                f"{route_config.unknown_upper_bound_proxy} 人/km²，单独列示，不与观测指标混排。"
            )
        if not context.routable:
            warnings.append("地速 ≤ 0：空中时间无定义，未生成任何路线几何。")
        elif not context.weather_ok:
            warnings.append(
                f"风速 {context.wind_speed_mps:.1f} m/s 超过机型阈值 "
                f"{context.max_wind_mps:.1f} m/s：全部飞行边 WEATHER_LIMIT。"
            )
        if not context.payload_ok:
            warnings.append("参考物资质量超过机型最大载重：全部飞行边 PAYLOAD_LIMIT。")
        if local_edge_count:
            warnings.append(
                f"{local_edge_count} 条同址直接交接边（service_mode=local）："
                "不占无人机资源，空中时间与航程为 0。"
            )
        if missing_last_leg:
            warnings.append(
                f"{len(missing_last_leg)} 个接收点缺 last_leg_distance_m_proxy："
                "交付时间无法评估，对应边标记 PARTIAL_DATA。"
            )
        failed = sum(1 for result in pair_results.values() if not result.path_ok)
        if failed:
            warnings.append(f"{failed} 个飞行对未得到可行路径，原因见各边 reason_codes 与路线 checks。")
        warnings.append(MODEL_LIMITATION_WARNING)


_DEFAULT_SERVICE = RoutingService()


def default_service() -> RoutingService:
    """模块级默认服务（进程内缓存）。"""
    return _DEFAULT_SERVICE


def build_network(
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
) -> NetworkResult:
    """按冻结签名构建路径网络与服务矩阵（使用模块级默认缓存）。"""
    return _DEFAULT_SERVICE.build_network(
        scenario_id=scenario_id,
        case_id=case_id,
        bbox_rd=bbox_rd,
        buildings=buildings,
        cells=cells,
        candidates=candidates,
        receivers=receivers,
        route_config=route_config,
        aircraft_config=aircraft_config,
        weather=weather,
        goods_mass_kg=goods_mass_kg,
        sla_s=sla_s,
    )
