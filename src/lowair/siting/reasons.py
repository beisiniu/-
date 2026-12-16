"""未覆盖原因分类：每个未覆盖格都必须有来自数据的明确原因。

分类顺序（先命中先返回）：
1. 没有任何可用边：停站排除 → NO_RECEIVER → NO_SERVICE_EDGE → EDGE_REJECTED:*
   → NO_ELIGIBLE_EDGE；
2. 容量版（``matrix.capacity_enabled``）：该格窗口内假设任务数 q_j 超过单站容量 C_i
   → CAPACITY_EXCEEDS_SITE_CAPACITY（网格整组日需求不可拆分，任何单站都无法接入）；
3. 有可用边但全部来自停用候选 → DISABLED_SITE；
4. 有可选候选可服务但未被选中：
   - 容量版下已被选中站点可服务却未分配 → CAPACITY_LIMIT（容量被占用、限时未证明
     最优或启发式分配未纳入；容量版不做事后就近重分配）；
   - 无容量版：若把最便宜的覆盖候选加入当前集合会突破假设预算 → BUDGET；否则 →
     NOT_REACHABLE_BY_SELECTED_SITE；
5. 无容量版：已被选中站点覆盖却未出现在分配中（仅应出现在异常路径）→ NOT_ASSIGNED。
"""

from __future__ import annotations

from typing import Iterable, Optional

import numpy as np
from pydantic import BaseModel, ConfigDict

from .matrix import ServiceMatrix

REASON_NO_RECEIVER = "NO_RECEIVER"
REASON_NO_SERVICE_EDGE = "NO_SERVICE_EDGE"
REASON_NO_ELIGIBLE_EDGE = "NO_ELIGIBLE_EDGE"
REASON_EDGE_REJECTED_PREFIX = "EDGE_REJECTED:"
REASON_DISABLED_SITE = "DISABLED_SITE"
REASON_BUDGET = "BUDGET"
REASON_NOT_REACHABLE = "NOT_REACHABLE_BY_SELECTED_SITE"
REASON_NOT_ASSIGNED = "NOT_ASSIGNED_BY_SOLUTION"
#: 容量版：q_j > C_i，网格整组日需求不可拆分 → 任何单站都无法接入该格
REASON_CAPACITY_EXCEEDS_SITE_CAPACITY = "CAPACITY_EXCEEDS_SITE_CAPACITY"
#: 容量版：已选站点可服务该格，但容量约束下当前分配未纳入该格
REASON_CAPACITY_LIMIT = "CAPACITY_LIMIT"

COST_TOLERANCE = 1e-9
CAPACITY_TOLERANCE = 1e-9


class UncoveredCell(BaseModel):
    """单个未覆盖格的分类结果（非契约对象，供 API/前端解释使用）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cell_id: str
    weight: float
    reason: str
    detail: str
    receiver_id: Optional[str] = None
    eligible_candidate_ids: tuple[str, ...] = ()
    disabled_candidate_ids: tuple[str, ...] = ()
    edge_reason_codes: tuple[str, ...] = ()
    #: 容量版：该格释放窗口内假设任务数 q_j（非容量版为 None）
    tasks_assumed: Optional[float] = None
    #: 容量版：单站同一窗口内假设任务容量 C_i（非容量版为 None）
    site_capacity_tasks: Optional[float] = None


def classify_uncovered(
    matrix: ServiceMatrix,
    selected_mask: np.ndarray,
    covered_mask: np.ndarray,
    budget: Optional[float] = None,
) -> list[UncoveredCell]:
    """对每个未覆盖格给出显式原因（容量版额外区分超容量与容量耗尽）。"""

    selected = np.asarray(selected_mask, dtype=bool)
    covered = np.asarray(covered_mask, dtype=bool)
    base_cost = (
        float(matrix.costs[selected].sum())
        if matrix.costs is not None and matrix.m
        else 0.0
    )
    capacity_active = matrix.capacity_enabled
    site_capacity = (
        float(matrix.site_capacity_tasks)
        if capacity_active and matrix.site_capacity_tasks is not None
        else None
    )

    out: list[UncoveredCell] = []
    for j in range(matrix.n):
        if covered[j]:
            continue
        cell_id = matrix.cell_ids[j]
        eligible_idx = np.flatnonzero(matrix.eligible[:, j]) if matrix.m else np.zeros(0, dtype=int)
        eligible_ids = tuple(matrix.candidate_ids[int(i)] for i in eligible_idx)
        disabled_ids = tuple(
            matrix.candidate_ids[int(i)]
            for i in eligible_idx
            if not matrix.selectable[int(i)]
        )
        edge_codes = matrix.cell_edge_codes.get(cell_id, ())
        excluded_codes = matrix.cell_excluded_codes.get(cell_id, ())
        cell_q = (
            float(matrix.cell_tasks[j])
            if capacity_active and matrix.cell_tasks is not None
            else None
        )
        cap_fields: dict[str, Optional[float]] = {
            "tasks_assumed": cell_q,
            "site_capacity_tasks": site_capacity,
        }

        if eligible_idx.size == 0:
            if excluded_codes:
                reason = excluded_codes[0]
                detail = "该格的可用边因停站场景被排除：" + "+".join(excluded_codes)
            elif matrix.receiver_ids[j] is None:
                reason = REASON_NO_RECEIVER
                detail = "该需求格没有匹配到接收屋顶（receiver_id 为空）"
            elif cell_id not in matrix.cells_with_edges:
                reason = REASON_NO_SERVICE_EDGE
                detail = "网络中没有该格的任何服务边记录"
            elif edge_codes:
                reason = REASON_EDGE_REJECTED_PREFIX + "+".join(edge_codes)
                detail = "该格的服务边全部未通过核验：" + "+".join(edge_codes)
            else:
                reason = REASON_NO_ELIGIBLE_EDGE
                detail = "该格存在服务边但没有一条 eligible，且未记录原因码"
            out.append(
                UncoveredCell(
                    cell_id=cell_id,
                    weight=float(matrix.weights[j]),
                    reason=reason,
                    detail=detail,
                    receiver_id=matrix.receiver_ids[j],
                    eligible_candidate_ids=eligible_ids,
                    disabled_candidate_ids=disabled_ids,
                    edge_reason_codes=edge_codes,
                    **cap_fields,
                )
            )
            continue

        if (
            capacity_active
            and cell_q is not None
            and site_capacity is not None
            and cell_q > site_capacity + CAPACITY_TOLERANCE * max(1.0, site_capacity)
        ):
            out.append(
                UncoveredCell(
                    cell_id=cell_id,
                    weight=float(matrix.weights[j]),
                    reason=REASON_CAPACITY_EXCEEDS_SITE_CAPACITY,
                    detail=(
                        f"该格释放窗口内假设任务数 q_j={cell_q:.6g} 超过单站容量 "
                        f"C={site_capacity:.6g}；按“网格整组日需求不可拆分”规则，"
                        "任何单站都无法接入该格"
                    ),
                    receiver_id=matrix.receiver_ids[j],
                    eligible_candidate_ids=eligible_ids,
                    disabled_candidate_ids=disabled_ids,
                    edge_reason_codes=edge_codes,
                    **cap_fields,
                )
            )
            continue

        selectable_idx = [int(i) for i in eligible_idx if matrix.selectable[int(i)]]
        if not selectable_idx:
            out.append(
                UncoveredCell(
                    cell_id=cell_id,
                    weight=float(matrix.weights[j]),
                    reason=REASON_DISABLED_SITE,
                    detail="可服务该格的候选全部被停用：" + ",".join(disabled_ids),
                    receiver_id=matrix.receiver_ids[j],
                    eligible_candidate_ids=eligible_ids,
                    disabled_candidate_ids=disabled_ids,
                    edge_reason_codes=edge_codes,
                    **cap_fields,
                )
            )
            continue

        selected_serving = [i for i in selectable_idx if selected[i]]
        if selected_serving:
            if capacity_active and cell_q is not None and site_capacity is not None:
                out.append(
                    UncoveredCell(
                        cell_id=cell_id,
                        weight=float(matrix.weights[j]),
                        reason=REASON_CAPACITY_LIMIT,
                        detail=(
                            "已选站点可服务该格，但容量约束下当前分配未纳入该格"
                            f"（q_j={cell_q:.6g}，单站容量 C={site_capacity:.6g}；"
                            "站点容量被其他需求占用、限时未证明最优或启发式分配未纳入）；"
                            "容量版不做事后就近重分配"
                        ),
                        receiver_id=matrix.receiver_ids[j],
                        eligible_candidate_ids=eligible_ids,
                        disabled_candidate_ids=disabled_ids,
                        edge_reason_codes=edge_codes,
                        **cap_fields,
                    )
                )
            else:
                out.append(
                    UncoveredCell(
                        cell_id=cell_id,
                        weight=float(matrix.weights[j]),
                        reason=REASON_NOT_ASSIGNED,
                        detail="已选站点可服务该格，但求解结果未给出分配（异常路径）",
                        receiver_id=matrix.receiver_ids[j],
                        eligible_candidate_ids=eligible_ids,
                        disabled_candidate_ids=disabled_ids,
                        edge_reason_codes=edge_codes,
                        **cap_fields,
                    )
                )
            continue

        reason = REASON_NOT_REACHABLE
        detail = (
            "存在可服务该格的候选，但当前已选站点集合中没有站点可覆盖它："
            + ",".join(matrix.candidate_ids[i] for i in selectable_idx)
        )
        if budget is not None and matrix.costs is not None:
            affordable = [
                i
                for i in selectable_idx
                if base_cost + float(matrix.costs[i]) <= float(budget) + COST_TOLERANCE
            ]
            if not affordable:
                reason = REASON_BUDGET
                detail = (
                    "把任一可服务该格的候选加入当前集合都会突破假设预算："
                    f"已选成本={base_cost}，预算={budget}"
                )
        out.append(
            UncoveredCell(
                cell_id=cell_id,
                weight=float(matrix.weights[j]),
                reason=reason,
                detail=detail,
                receiver_id=matrix.receiver_ids[j],
                eligible_candidate_ids=eligible_ids,
                disabled_candidate_ids=disabled_ids,
                edge_reason_codes=edge_codes,
                **cap_fields,
            )
        )
    return out


def aggregate_reasons(cells: Iterable[UncoveredCell]) -> dict[str, float]:
    """按原因汇总未覆盖权重（原始权重单位）。"""

    out: dict[str, float] = {}
    for cell in cells:
        out[cell.reason] = out.get(cell.reason, 0.0) + float(cell.weight)
    return out
