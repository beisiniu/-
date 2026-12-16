"""时间、载荷、续航与 SLA 规则。

规则（03 §4）：

- 保守地速 = 空速 − 场景风速；地速 ≤ 0 或风速超机型阈值 → WEATHER_LIMIT。不模拟精细风向。
- 空中时间 = 水平距离/地速 + 上升高度/爬升速度 + 下降高度/下降速度 + 固定起降时间。
- 去程与返程分别计算；往返空中时间 ≤ 续航 × (1 − 预留比例)。只验单程不算通过。
- 规划交付时间 = 装载 + 去程 + 交接 + 末端代理时间，不含队列。
- 边界精确：等于阈值算通过，超过即拒绝（不使用容差放宽）。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..schemas import AircraftConfig, WeatherSnapshot


def ground_speed_mps(aircraft: AircraftConfig, weather: WeatherSnapshot) -> float:
    """保守地速（米/秒）。"""
    return float(aircraft.cruise_speed_mps) - float(weather.wind_speed_mps)


def weather_feasible(aircraft: AircraftConfig, weather: WeatherSnapshot) -> bool:
    """地速必须为正，且风速不超过机型阈值。"""
    speed = ground_speed_mps(aircraft, weather)
    if speed <= 0.0:
        return False
    return float(weather.wind_speed_mps) <= float(aircraft.max_wind_mps)


def payload_feasible(goods_mass_kg: float, aircraft: AircraftConfig) -> bool:
    """质量含包装；等于最大载重算通过。"""
    return float(goods_mass_kg) <= float(aircraft.max_payload_kg)


def usable_endurance_s(aircraft: AircraftConfig) -> float:
    """续航 × (1 − 预留比例)。"""
    return float(aircraft.endurance_s) * (1.0 - float(aircraft.reserve_ratio))


def leg_flight_time_s(
    horizontal_m: float,
    climb_m: float,
    descent_m: float,
    aircraft: AircraftConfig,
    ground_speed: float,
) -> float:
    """单程空中时间（含固定起降时间）。"""
    if ground_speed <= 0.0:
        raise ValueError("ground speed must be positive")
    if float(aircraft.climb_rate_mps) <= 0.0 or float(aircraft.descent_rate_mps) <= 0.0:
        raise ValueError("climb/descent rate must be positive")
    return (
        float(horizontal_m) / float(ground_speed)
        + float(climb_m) / float(aircraft.climb_rate_mps)
        + float(descent_m) / float(aircraft.descent_rate_mps)
        + float(aircraft.takeoff_s)
        + float(aircraft.landing_s)
    )


def round_trip_feasible(outbound_s: float, return_s: float, aircraft: AircraftConfig) -> bool:
    """往返空中时间必须整体满足续航。"""
    return float(outbound_s) + float(return_s) <= usable_endurance_s(aircraft)


def last_leg_time_s(distance_m_proxy: float, speed_mps: float) -> float:
    """末端代理时间（居民到接收屋顶的楼内/步行通行未知，只是几何代理）。"""
    if speed_mps <= 0.0:
        raise ValueError("last leg speed must be positive")
    return float(distance_m_proxy) / float(speed_mps)


def delivery_time_s(
    loading_s: float,
    outbound_flight_s: float,
    handover_s: float,
    last_leg_s: float,
) -> float:
    """规划交付时间（不含队列）。"""
    return float(loading_s) + float(outbound_flight_s) + float(handover_s) + float(last_leg_s)


def sla_feasible(delivery_s: float, sla_s: float) -> bool:
    """等于时限算通过，超过即 SLA_LIMIT。"""
    return float(delivery_s) <= float(sla_s)


@dataclass(frozen=True)
class FlightContext:
    """一次网络计算的全局飞行条件。"""

    ground_speed_mps: float
    wind_speed_mps: float
    max_wind_mps: float
    weather_ok: bool
    payload_ok: bool
    usable_endurance_s: float
    routable: bool

    @classmethod
    def build(
        cls, aircraft: AircraftConfig, weather: WeatherSnapshot, goods_mass_kg: float
    ) -> "FlightContext":
        speed = ground_speed_mps(aircraft, weather)
        weather_ok = weather_feasible(aircraft, weather)
        return cls(
            ground_speed_mps=speed,
            wind_speed_mps=float(weather.wind_speed_mps),
            max_wind_mps=float(aircraft.max_wind_mps),
            weather_ok=weather_ok,
            payload_ok=payload_feasible(goods_mass_kg, aircraft),
            usable_endurance_s=usable_endurance_s(aircraft),
            # 地速 ≤ 0 时空中时间无定义，不生成路线几何。
            routable=speed > 0.0,
        )
