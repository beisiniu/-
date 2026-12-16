"""独立的穷举参考实现：不导入 lowair.siting，直接从 NetworkResult 原始字段计算。

用于与 MILP/基线结果逐项对照，同时交叉验证服务矩阵派生逻辑。
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from typing import Optional

from lowair.schemas import SitingConfig
from lowair.schemas.results import NetworkResult

COST_TOLERANCE = 1e-9


@dataclass(frozen=True)
class BruteForceResult:
    best_sites: tuple[str, ...]
    best_coverage: float
    best_scaled_coverage: float
    best_weighted_time_s: float
    all_optima: tuple[tuple[tuple[str, ...], float, float], ...]


def _raw(network: NetworkResult):
    candidates = sorted(site.site_id for site in network.candidates)
    cells = sorted(cell.cell_id for cell in network.cells)
    weights = {cell.cell_id: float(cell.demand_weight) for cell in network.cells}
    costs = {site.site_id: site.cost_assumed for site in network.candidates}
    times: dict[tuple[str, str], float] = {}
    for edge in network.edges:
        if not edge.eligible or edge.delivery_s_without_queue is None:
            continue
        key = (edge.candidate_id, edge.cell_id)
        value = float(edge.delivery_s_without_queue)
        if key not in times or value < times[key]:
            times[key] = value
    return candidates, cells, weights, costs, times


def evaluate_sites(network: NetworkResult, sites: tuple[str, ...]) -> tuple[float, float]:
    """返回 (覆盖权重, Σ w_j t_ij)。"""

    _, cells, weights, _, times = _raw(network)
    selected = set(sites)
    coverage = 0.0
    weighted_time = 0.0
    for cell_id in cells:
        best: Optional[float] = None
        for site_id in selected:
            value = times.get((site_id, cell_id))
            if value is not None and (best is None or value < best):
                best = value
        if best is not None:
            coverage += weights[cell_id]
            weighted_time += weights[cell_id] * best
    return coverage, weighted_time


def brute_force(
    network: NetworkResult,
    siting_config: SitingConfig,
    k: int,
    budget: Optional[float] = None,
) -> BruteForceResult:
    """枚举所有可行站点集合，返回字典序最优（覆盖最大、其次时间最小）。"""

    candidates, _, _, costs, _ = _raw(network)
    forced = set(siting_config.forced_sites)
    disabled = set(siting_config.disabled_sites)
    scale = int(siting_config.weight_scale)

    pool = [c for c in candidates if c not in disabled and c not in forced]
    best: Optional[tuple[float, float, tuple[str, ...]]] = None
    optima: list[tuple[tuple[str, ...], float, float]] = []

    max_extra = max(0, k - len(forced))
    for size in range(0, min(max_extra, len(pool)) + 1):
        for extra in itertools.combinations(pool, size):
            chosen = tuple(sorted(forced | set(extra)))
            if len(chosen) > k:
                continue
            if budget is not None:
                total_cost = 0.0
                feasible = True
                for site_id in chosen:
                    cost = costs.get(site_id)
                    if cost is None:
                        feasible = False
                        break
                    total_cost += float(cost)
                if not feasible or total_cost > float(budget) + COST_TOLERANCE:
                    continue
            coverage, weighted_time = evaluate_sites(network, chosen)
            scaled = round(coverage * scale)
            key = (scaled, -weighted_time)
            if best is None or key > (best[0], -best[1]):
                best = (scaled, weighted_time, chosen)
            optima.append((chosen, scaled, weighted_time))

    assert best is not None
    best_scaled, best_time, best_sites = best
    # 所有达到最优覆盖的集合
    top = tuple(
        item for item in optima if abs(item[1] - best_scaled) <= 1e-9
    )
    return BruteForceResult(
        best_sites=best_sites,
        best_coverage=best_scaled / scale,
        best_scaled_coverage=float(best_scaled),
        best_weighted_time_s=float(best_time),
        all_optima=top,
    )
