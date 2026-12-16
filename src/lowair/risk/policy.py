"""两条主路径策略的代价模型。

最短：最小化 ΣL。
低暴露：最小化 Σ L×(1+λ·ρ_norm)，其中 ρ_norm = ρ/ρ_reference。

代价单位是“广义米”，不是事故概率，也不构成任何安全结论。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ..schemas import RoutePolicy
from .population import PopulationReference, normalized_density

POLICY_SHORTEST = RoutePolicy.SHORTEST
POLICY_LOW_EXPOSURE = RoutePolicy.LOW_EXPOSURE


@dataclass(frozen=True)
class CostModel:
    """节点权重：一条边的代价 = 长度 × (w_a + w_b) / 2。

    边穿过两个细网格各一半，(ρ_a+ρ_b)/2 正好是这条边的长度加权密度，
    因此代价对方向对称，可以用无向图一次 Dijkstra 覆盖去程与返程几何。
    """

    policy: RoutePolicy
    risk_lambda: float
    reference: PopulationReference
    weights: np.ndarray

    @property
    def population_term_active(self) -> bool:
        return bool(
            self.policy == POLICY_LOW_EXPOSURE
            and self.reference.enabled
            and self.risk_lambda > 0.0
        )

    def edge_cost(self, length_m: float, weight_a: float, weight_b: float) -> float:
        return float(length_m) * (float(weight_a) + float(weight_b)) / 2.0


def build_cost_model(
    density: np.ndarray,
    reference: PopulationReference,
    policy: RoutePolicy,
    risk_lambda: float,
) -> CostModel:
    """构造节点权重数组（与密度数组同形）。"""
    density = np.asarray(density, dtype=float)
    if policy == POLICY_LOW_EXPOSURE and reference.enabled and risk_lambda > 0.0:
        rho_norm = normalized_density(density, reference)
        weights = 1.0 + float(risk_lambda) * rho_norm
    else:
        weights = np.ones_like(density, dtype=float)
    return CostModel(
        policy=policy,
        risk_lambda=float(risk_lambda),
        reference=reference,
        weights=weights,
    )
