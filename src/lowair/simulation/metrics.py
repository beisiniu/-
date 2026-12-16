"""仿真指标口径（03 契约 §6 + D12 released/not_released）。

口径约定：
- released 只统计**实际释放过**的任务（``release_s ≤ 停止时刻``，按引擎释放进程语义），
  是完成率与准时率的分母；not_released 是已排程但停止时刻尚未释放的任务数。
- 恒等式：``released + not_released = 任务总数``；``released = delivered + rejected + unfinished``。
- delivered 只统计真正出现交付事件的任务；被拒绝的任务绝不按 0 秒计入交付时间。
- overdue = 已交付但晚于 due_s 的任务（delivered = on_time + overdue）。
- 未在停止时刻前交付、也未被拒绝的**已释放**任务记为 unfinished；未释放任务不算 unfinished
  也不进入 released 分母（已交付但无人机尚未周转完不算 unfinished）。
"""

from __future__ import annotations

import math
from typing import Sequence

from ..schemas import SimulationMetrics


def percentile_linear(values: Sequence[float], q: float) -> float:
    """线性插值分位数（与 numpy.percentile(method="linear") 等价，但不依赖 numpy 版本）。"""
    ordered = sorted(float(value) for value in values)
    if not ordered:
        raise ValueError("percentile of empty sample")
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * (q / 100.0)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def build_metrics(
    *,
    released: int,
    not_released: int = 0,
    delivered: int,
    on_time: int,
    rejected: int,
    unfinished: int,
    local_delivered: int,
    flight_delivered: int,
    delivery_times: Sequence[float],
    total_drones: int,
    peak_queue: int,
) -> SimulationMetrics:
    if len(delivery_times) != delivered:
        raise ValueError("delivery sample must cover exactly the delivered tasks")
    if released < 0 or not_released < 0:
        raise ValueError("released/not_released must be >= 0")
    if delivered + rejected + unfinished != released:
        raise ValueError(
            "released must equal delivered + rejected + unfinished "
            f"({released} != {delivered}+{rejected}+{unfinished})"
        )
    completion_rate = delivered / released if released > 0 else 0.0
    on_time_rate = on_time / released if released > 0 else 0.0
    on_time_rate_of_delivered = on_time / delivered if delivered > 0 else None
    mean_delivery_s = math.fsum(delivery_times) / delivered if delivered > 0 else None
    p90_delivery_s = percentile_linear(delivery_times, 90.0) if delivered > 0 else None
    return SimulationMetrics(
        released=released,
        not_released=not_released,
        delivered=delivered,
        on_time=on_time,
        rejected=rejected,
        overdue=delivered - on_time,
        unfinished=unfinished,
        local_delivered=local_delivered,
        flight_delivered=flight_delivered,
        completion_rate=completion_rate,
        on_time_rate=on_time_rate,
        on_time_rate_of_delivered=on_time_rate_of_delivered,
        mean_delivery_s=mean_delivery_s,
        p90_delivery_s=p90_delivery_s,
        delivered_sample=delivered,
        total_drones=total_drones,
        peak_queue=peak_queue,
    )
