"""routing 模块：固定巡航平面路径、几何复核与服务矩阵。

对外入口：``build_network``（冻结签名）与 ``RoutingService``。
可复用构件：``Grid`` / ``build_spatial_model`` / ``build_graph`` / ``plan_route``。
"""

from .cache import DiskNetworkStore, LayeredCache
from .geometry import GeometryIndex, Obstacle, build_obstacles
from .graph import GridGraph, SourceSearch, build_graph, multi_source_dijkstra, search_from
from .grid import GRID_MARGIN_M, Grid, GridSpec, SpatialModel, build_spatial_model
from .planner import (
    ENDPOINT_CONNECT_RADIUS_M,
    Endpoint,
    EndpointResolution,
    PlannedPath,
    plan_route,
    resolve_endpoint,
    smooth_polyline,
)
from .service import (
    ALGORITHM_VERSION,
    LAST_LEG_SPEED_MPS,
    LOCAL_COINCIDENCE_M,
    MODEL_LIMITATION_WARNING,
    PairResult,
    RoutingService,
    build_network,
    default_service,
)
from .time_model import (
    FlightContext,
    delivery_time_s,
    ground_speed_mps,
    last_leg_time_s,
    leg_flight_time_s,
    payload_feasible,
    round_trip_feasible,
    sla_feasible,
    usable_endurance_s,
    weather_feasible,
)

__all__ = [
    "ALGORITHM_VERSION",
    "ENDPOINT_CONNECT_RADIUS_M",
    "GRID_MARGIN_M",
    "LAST_LEG_SPEED_MPS",
    "LOCAL_COINCIDENCE_M",
    "MODEL_LIMITATION_WARNING",
    "DiskNetworkStore",
    "Endpoint",
    "EndpointResolution",
    "FlightContext",
    "GeometryIndex",
    "Grid",
    "GridGraph",
    "GridSpec",
    "LayeredCache",
    "Obstacle",
    "PairResult",
    "PlannedPath",
    "RoutingService",
    "SourceSearch",
    "SpatialModel",
    "build_graph",
    "build_network",
    "build_obstacles",
    "build_spatial_model",
    "default_service",
    "delivery_time_s",
    "ground_speed_mps",
    "last_leg_time_s",
    "leg_flight_time_s",
    "multi_source_dijkstra",
    "payload_feasible",
    "plan_route",
    "resolve_endpoint",
    "round_trip_feasible",
    "search_from",
    "sla_feasible",
    "smooth_polyline",
    "usable_endurance_s",
    "weather_feasible",
]
