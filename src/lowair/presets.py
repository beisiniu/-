"""教学默认参数。全部是模型假设（assumed），不是真实运营数据或行业标准。"""

from __future__ import annotations

from .schemas import (
    AircraftConfig,
    EvidenceStatus,
    GoodsConfig,
    RouteConfig,
    RoutePolicy,
    SimulationConfig,
    SitingConfig,
    WeatherSnapshot,
)

SLA_S = 3600.0
RECEIVER_MAX_DISTANCE_M = 100.0
ORDERS_PER_100_RESIDENTS_PER_DAY = 4.0

RECEIVER_FACILITY_ASSUMPTION = (
    "P0 模型假设：社区接收屋顶是预设设施，新增建设成本为 0、接收吞吐不设瓶颈；"
    "K 与建设预算只约束发运站。这不是已建或免费开放的事实。"
)

AIRCRAFT_TEMPLATES: dict[str, AircraftConfig] = {
    "teaching_quad_2kg": AircraftConfig(
        template_id="teaching_quad_2kg",
        cruise_speed_mps=15.0,
        climb_rate_mps=3.0,
        descent_rate_mps=3.0,
        takeoff_s=20.0,
        landing_s=20.0,
        turnaround_s=120.0,
        loading_s=90.0,
        handover_s=60.0,
        endurance_s=1800.0,
        reserve_ratio=0.2,
        max_payload_kg=2.0,
        max_wind_mps=10.0,
        fleet_per_site=2,
    )
}

GOODS_TEMPLATES: dict[str, GoodsConfig] = {
    "parcel_small": GoodsConfig(
        reference_goods_id="parcel_small",
        mass_kg_assumed=0.8,
        volume_cm3_assumed=8000.0,
        evidence_status=EvidenceStatus.ASSUMED,
    )
}

DEFAULT_ROUTE_CONFIG = RouteConfig(
    grid_step_m=5.0,
    cruise_nap_m=40.0,
    vertical_clearance_m=5.0,
    buffer_m=3.0,
    policy=RoutePolicy.SHORTEST,
    risk_lambda=0.0,
    corridor_half_width_m=25.0,
    allow_unknown_passage=False,
)

DEFAULT_SITING_CONFIG = SitingConfig(
    k_max=2,
    candidate_cap=60,
    weight_scale=1000,
    time_limit_s=20.0,
    mip_rel_gap=0.0,
    capacity_enabled=False,
)

DEFAULT_SIMULATION_CONFIG = SimulationConfig(
    start_utc="2024-06-01T08:00:00Z",
    release_window_s=28800.0,
    horizon_s=43200.0,
    drain_queue=True,
    fleet_per_site=2,
    queue_policy="priority",
    late_policy="deliver_late",
    seed=0,
)


def weather_snapshot_from_sample(
    wind_speed_mps: float,
    grid_lat: float = 52.01,
    grid_lon: float = 4.36,
    start_utc: str = "2024-06-01T00:00:00Z",
    end_utc: str = "2024-06-01T23:59:59Z",
    sha256: str | None = None,
) -> WeatherSnapshot:
    return WeatherSnapshot(
        source="open-meteo archive",
        model="era5",
        grid_lat=grid_lat,
        grid_lon=grid_lon,
        start_utc=start_utc,
        end_utc=end_utc,
        wind_speed_mps=wind_speed_mps,
        evidence_status=EvidenceStatus.OBSERVED,
        sha256=sha256,
    )
