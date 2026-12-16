"""两阶段字典序 MILP（SciPy milp / HiGHS）。

阶段 1（覆盖优先）：最大化 Σ W_j z_j，约束 Σ x_i ≤ K、z_j ≤ Σ a_ij x_i、
停用点 x_i = 0、强制点 x_i = 1、可选预算 Σ c_i x_i ≤ B。

阶段 2（服务代价次优）：保留 Σ W_j z_j ≥ C*（阶段 1 的覆盖值），
**不固定阶段 1 的具体 z_j 集合**，增加二元 y_ij，满足 Σ_i y_ij = z_j、
y_ij ≤ a_ij x_i，最小化 Σ W_j t_ij y_ij。

附加的“服务完整性”约束 z_j ≥ x_i（对每条可用边）保证：只要已选站点能够服务
某格，该格就必须被覆盖。这与随机/贪心基线的固定集合分配语义一致，也避免
零权重格被求解器静默丢弃；该约束只在无容量模型下成立。

P1 静态容量版（03 契约 §5.2，``matrix.capacity_enabled``）：
- **阶段 1 与阶段 2 都**引入二元分配 y_ij，z_j = Σ_i y_ij、y_ij ≤ a_ij x_i、y_ij ≤ 1；
- 对每个候选 i 增加容量行 ``Σ_j q_j y_ij − C_i x_i ≤ 0``（q_j、C_i 是同一释放
  窗口内的假设任务数，不是人口权重 w_j；网格整组日需求不可拆分）；
- 容量版取消“服务完整性” z_j ≥ x_i（单站容量有限，可服务不等于必须覆盖）；
- 分配只取求解器的 y_ij，任何情况下都不做事后最短时效/就近重分配。

所有权重使用 ``siting_config.weight_scale`` 整数化，固定覆盖值 C* 因此是精确
整数，不会与浮点面积权重发生数值冲突。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
import scipy.sparse as sp
from scipy.optimize import Bounds, LinearConstraint, milp

from ..schemas import ErrorCode, LowairError, SolverStatus
from .assignment import evaluate_site_set
from .matrix import ServiceMatrix

#: 解后约束复核的绝对容差（整数化权重单位）
VERIFICATION_TOLERANCE = 1e-6

#: D6 solution_proof 的 optimality 取值集合
PROOF_OPTIMALITY_VALUES = (
    "lexicographic_optimal",
    "tolerance_optimal",
    "time_limited_feasible",
    "not_proven",
    "heuristic_not_proven",
    "no_solution",
)


@dataclass(frozen=True)
class SitingConditions:
    """求解条件；``fixed_mask`` 仅供决策模块的固定站点集合求解使用。"""

    k: int
    budget: Optional[float]
    time_limit_s: float
    mip_rel_gap: float
    fixed_mask: Optional[np.ndarray] = None


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    max_violation: float
    worst_constraint: str
    violations: dict[str, float]


@dataclass(frozen=True)
class StageReport:
    """单阶段求解报告：状态、界、容差、限时与解后复核结果。"""

    name: str
    status: SolverStatus
    message: str
    has_solution: bool
    verified: bool
    max_violation: Optional[float]
    worst_constraint: Optional[str]
    mip_gap: Optional[float]
    dual_bound: Optional[float]
    node_count: Optional[int]
    objective: Optional[float]
    runtime_ms: float
    time_limit_s: float
    mip_rel_gap: float
    x: Optional[np.ndarray] = None
    z: Optional[np.ndarray] = None
    y: Optional[dict[tuple[int, int], float]] = None


@dataclass(frozen=True)
class TwoStageResult:
    stage1: StageReport
    stage2: Optional[StageReport]
    selected_mask: np.ndarray
    covered_mask: np.ndarray
    assignment: dict[int, int]  # cell index -> site index
    assignment_source: str
    coverage_scaled: float
    cost_scaled: float
    overall_status: SolverStatus
    optimality: str
    message: str


class _LinearModel:
    """最小化的线性模型拼装器（COO 三元组）。"""

    def __init__(self, n_vars: int) -> None:
        self.n_vars = n_vars
        self.c = np.zeros(n_vars, dtype=float)
        self.lb = np.zeros(n_vars, dtype=float)
        self.ub = np.ones(n_vars, dtype=float)
        self.integrality = np.ones(n_vars, dtype=float)
        self._rows: list[int] = []
        self._cols: list[int] = []
        self._vals: list[float] = []
        self._row_lb: list[float] = []
        self._row_ub: list[float] = []
        self._row_count = 0

    def add_row(
        self, cols: np.ndarray, vals: np.ndarray, lower: float, upper: float
    ) -> None:
        cols = np.asarray(cols, dtype=int)
        vals = np.asarray(vals, dtype=float)
        if cols.size == 0:
            # 空行：用一个显式零行保持行数一致（仅在退化模型中出现）
            self._rows.append(self._row_count)
            self._cols.append(0)
            self._vals.append(0.0)
        else:
            self._rows.extend([self._row_count] * int(cols.size))
            self._cols.extend(int(c) for c in cols)
            self._vals.extend(float(v) for v in vals)
        self._row_lb.append(float(lower))
        self._row_ub.append(float(upper))
        self._row_count += 1

    def solve(self, time_limit_s: float, mip_rel_gap: float):
        n_vars = self.n_vars
        if n_vars == 0:
            # 无决策变量（无候选）：补一个固定哑变量，让求解器仍给出真实状态
            c = np.zeros(1, dtype=float)
            lb = np.zeros(1, dtype=float)
            ub = np.zeros(1, dtype=float)
            integrality = np.ones(1, dtype=float)
        else:
            c, lb, ub, integrality = self.c, self.lb, self.ub, self.integrality

        constraints = []
        if self._row_count > 0:
            matrix = sp.coo_matrix(
                (
                    np.asarray(self._vals, dtype=float),
                    (
                        np.asarray(self._rows, dtype=int),
                        np.asarray(self._cols, dtype=int),
                    ),
                ),
                shape=(self._row_count, max(n_vars, 1)),
            ).tocsc()
            constraints.append(
                LinearConstraint(
                    matrix,
                    np.asarray(self._row_lb, dtype=float),
                    np.asarray(self._row_ub, dtype=float),
                )
            )
        options = {
            "disp": False,
            "presolve": True,
            "time_limit": max(0.0, float(time_limit_s)),
            "mip_rel_gap": max(0.0, float(mip_rel_gap)),
        }
        return milp(
            c,
            integrality=integrality,
            bounds=Bounds(lb, ub),
            constraints=constraints,
            options=options,
        )


def _status(raw: object) -> SolverStatus:
    try:
        return SolverStatus(int(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError):  # pragma: no cover - SciPy 只会返回 0..4
        return SolverStatus.ERROR


def _pairs(matrix: ServiceMatrix, conditions: SitingConditions) -> np.ndarray:
    """可用且可选的 (i, j) 边对；停用或被固定排除的候选不产生 y 变量。"""

    if matrix.m == 0 or matrix.n == 0:
        return np.zeros((0, 2), dtype=int)
    allowed = matrix.eligible & matrix.selectable[:, None]
    if conditions.fixed_mask is not None:
        allowed = allowed & np.asarray(conditions.fixed_mask, dtype=bool)[:, None]
    rows, cols = np.nonzero(allowed)
    return np.stack([rows, cols], axis=1).astype(int)


def _coverable_cells(matrix: ServiceMatrix, conditions: SitingConditions) -> np.ndarray:
    if matrix.m == 0 or matrix.n == 0:
        return np.zeros(0, dtype=int)
    allowed = matrix.eligible & matrix.selectable[:, None]
    if conditions.fixed_mask is not None:
        allowed = allowed & np.asarray(conditions.fixed_mask, dtype=bool)[:, None]
    return np.flatnonzero(allowed.any(axis=0)).astype(int)


def _apply_site_bounds(
    model: _LinearModel, matrix: ServiceMatrix, conditions: SitingConditions
) -> None:
    m = matrix.m
    lb = np.zeros(m, dtype=float)
    ub = np.ones(m, dtype=float)
    ub[~matrix.selectable] = 0.0
    ub[matrix.forced] = 1.0
    lb[matrix.forced] = 1.0
    if conditions.fixed_mask is not None:
        fixed = np.asarray(conditions.fixed_mask, dtype=bool)
        lb = np.where(fixed, 1.0, 0.0)
        ub = np.where(fixed, 1.0, 0.0)
    model.lb[:m] = lb
    model.ub[:m] = ub


def _add_site_and_coverage_rows(
    model: _LinearModel,
    matrix: ServiceMatrix,
    conditions: SitingConditions,
    z_index: dict[int, int],
) -> None:
    """两阶段共有的站点侧约束：Σx≤K、可选预算、z_j ≤ Σ_{i∈E_j} x_i。"""

    m = matrix.m
    # Σ x_i ≤ K
    model.add_row(
        np.arange(m),
        np.ones(m, dtype=float),
        -np.inf,
        float(conditions.k),
    )
    # Σ c_i x_i ≤ B
    if conditions.budget is not None:
        if matrix.costs is None:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                "启用了假设成本预算，但候选缺少 cost_assumed，无法核验预算约束",
            )
        model.add_row(
            np.arange(m),
            matrix.costs.astype(float),
            -np.inf,
            float(conditions.budget),
        )
    # z_j - Σ_{i∈E_j} x_i ≤ 0
    for j, z_col in z_index.items():
        reach = np.flatnonzero(matrix.eligible[:, j] & matrix.selectable)
        cols = np.concatenate([np.array([z_col]), reach])
        vals = np.concatenate([np.array([1.0]), -np.ones(reach.size)])
        model.add_row(cols, vals, -np.inf, 0.0)


def _add_service_completeness_rows(
    model: _LinearModel,
    z_index: dict[int, int],
    pairs: np.ndarray,
) -> None:
    """无容量模型专属：z_j ≥ x_i（每条可用边一行），可服务即必须覆盖。"""

    for idx in range(pairs.shape[0]):
        i = int(pairs[idx, 0])
        j = int(pairs[idx, 1])
        model.add_row(
            np.array([z_index[j], i]),
            np.array([1.0, -1.0]),
            0.0,
            np.inf,
        )


def _add_assignment_rows(
    model: _LinearModel,
    matrix: ServiceMatrix,
    z_index: dict[int, int],
    pairs: np.ndarray,
    y_offset: int,
) -> None:
    """分配变量 y_ij 的约束块：z_j = Σ_i y_ij、y_ij ≤ a_ij x_i、容量行（若启用）。"""

    # Σ_i y_ij - z_j = 0
    for j, z_col in z_index.items():
        member = np.flatnonzero(pairs[:, 1] == j) if pairs.size else np.zeros(0, dtype=int)
        cols = np.concatenate([np.array([z_col]), member + y_offset])
        vals = np.concatenate([np.array([-1.0]), np.ones(member.size)])
        model.add_row(cols, vals, 0.0, 0.0)

    # y_ij - x_i ≤ 0（每条可用边一行；y_ij ≤ 1 由变量上界保证）
    for idx in range(pairs.shape[0]):
        i = int(pairs[idx, 0])
        model.add_row(
            np.array([y_offset + idx, i]),
            np.array([1.0, -1.0]),
            -np.inf,
            0.0,
        )

    # 容量行：Σ_j q_j y_ij − C_i x_i ≤ 0（每个候选一行）
    if matrix.capacity_enabled:
        assert matrix.cell_tasks is not None and matrix.site_capacity_tasks is not None
        q = np.asarray(matrix.cell_tasks, dtype=float)
        capacity = float(matrix.site_capacity_tasks)
        for i in range(matrix.m):
            member = np.flatnonzero(pairs[:, 0] == i) if pairs.size else np.zeros(0, dtype=int)
            cols = np.concatenate([member + y_offset, np.array([i])])
            vals = np.concatenate([q[pairs[member, 1]], np.array([-capacity])])
            model.add_row(cols, vals, -np.inf, 0.0)


def _build_model(
    matrix: ServiceMatrix,
    conditions: SitingConditions,
    *,
    stage: int,
    floor_scaled: Optional[float] = None,
) -> tuple[_LinearModel, dict[int, int], np.ndarray, Optional[int]]:
    """拼装阶段 1/2 模型；返回 (model, z_index, pairs, y_offset)。"""

    m = matrix.m
    cells = _coverable_cells(matrix, conditions)
    z_index = {int(j): m + idx for idx, j in enumerate(cells)}
    pairs = _pairs(matrix, conditions)
    with_y = stage == 2 or matrix.capacity_enabled
    y_offset = m + len(cells) if with_y else None
    n_vars = m + len(cells) + (int(pairs.shape[0]) if with_y else 0)
    model = _LinearModel(n_vars)
    _apply_site_bounds(model, matrix, conditions)
    _add_site_and_coverage_rows(model, matrix, conditions, z_index)
    if matrix.capacity_enabled:
        # 容量版：阶段 1、2 都带 y 变量与容量行；取消服务完整性 z_j ≥ x_i
        assert y_offset is not None
        _add_assignment_rows(model, matrix, z_index, pairs, y_offset)
    elif with_y:
        # 无容量阶段 2：服务完整性 + 分配块
        _add_service_completeness_rows(model, z_index, pairs)
        assert y_offset is not None
        _add_assignment_rows(model, matrix, z_index, pairs, y_offset)
    else:
        # 无容量阶段 1：仅 x、z 与服务完整性
        _add_service_completeness_rows(model, z_index, pairs)

    # 阶段 2：保留覆盖水平 Σ W_j z_j ≥ C*
    if stage == 2:
        assert floor_scaled is not None
        if z_index:
            cols = np.array(list(z_index.values()), dtype=int)
            vals = np.array(
                [float(matrix.scaled_weights[j]) for j in z_index], dtype=float
            )
            model.add_row(cols, vals, float(floor_scaled), np.inf)

    if stage == 1:
        # 目标：最大化 Σ W_j z_j（SciPy 最小化取负）
        for j, z_col in z_index.items():
            model.c[z_col] = -float(matrix.scaled_weights[j])
    else:
        # 目标：Σ W_j t_ij y_ij
        assert y_offset is not None
        for idx, (i, j) in enumerate(pairs):
            model.c[y_offset + idx] = float(matrix.scaled_weights[j]) * float(
                matrix.time_s[int(i), int(j)]
            )
    return model, z_index, pairs, y_offset


def verify_solution(
    matrix: ServiceMatrix,
    conditions: SitingConditions,
    *,
    x: np.ndarray,
    z: np.ndarray,
    y: Optional[dict[tuple[int, int], float]] = None,
    floor_scaled: Optional[float] = None,
    objective: Optional[float] = None,
    tolerance: float = VERIFICATION_TOLERANCE,
) -> VerificationResult:
    """对原始问题约束做解后复核（不是对求解器内部矩阵做复核）。

    D6 解后有限性检查：x/z/y/目标值（objective）任一非有限（NaN/Inf）直接判
    verified=False，worst_constraint="non_finite"（不做任何 NaN 比较）。
    """

    x = np.asarray(x, dtype=float)
    z = np.asarray(z, dtype=float)
    y_values = np.fromiter(y.values(), dtype=float) if y else np.zeros(0, dtype=float)

    def _is_finite(value: Any) -> bool:
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError):
            return False

    non_finite = not (
        bool(np.all(np.isfinite(x)))
        and bool(np.all(np.isfinite(z)))
        and (y is None or bool(np.all(np.isfinite(y_values))))
    )
    if objective is not None and not _is_finite(objective):
        non_finite = True
    if floor_scaled is not None and not _is_finite(floor_scaled):
        non_finite = True
    if non_finite:
        return VerificationResult(
            ok=False,
            max_violation=float("inf"),
            worst_constraint="non_finite",
            violations={"non_finite": float("inf")},
        )

    worst = 0.0
    worst_name = "none"
    violations: dict[str, float] = {}

    def note(value: float, name: str) -> None:
        nonlocal worst, worst_name
        value = float(value)
        if value > violations.get(name, 0.0):
            violations[name] = value
        if value > worst:
            worst = value
            worst_name = name

    for name, arr in (("x", x), ("z", z)):
        if arr.size:
            note(float(np.max(np.abs(arr - np.rint(arr)))), f"{name}.integrality")
            note(float(np.max(np.maximum(0.0, -arr))), f"{name}.lower_bound")
            note(float(np.max(np.maximum(0.0, arr - 1.0))), f"{name}.upper_bound")

    if y:
        note(float(np.max(np.abs(y_values - np.rint(y_values)))), "y.integrality")
        note(float(np.max(np.maximum(0.0, -y_values))), "y.lower_bound")
        note(float(np.max(np.maximum(0.0, y_values - 1.0))), "y.upper_bound")

    if matrix.m:
        note(max(0.0, float(x.sum()) - float(conditions.k)), "k_limit")
        if np.any(~matrix.selectable):
            note(float(np.max(x[~matrix.selectable])), "disabled_site")
        if np.any(matrix.forced):
            note(float(np.max(1.0 - x[matrix.forced])), "forced_site")
        if conditions.fixed_mask is not None:
            fixed = np.asarray(conditions.fixed_mask, dtype=float)
            note(float(np.max(np.abs(x - fixed))), "fixed_sites")
        if conditions.budget is not None:
            if matrix.costs is None:
                raise LowairError(
                    ErrorCode.VALIDATION_ERROR,
                    "启用了假设成本预算，但候选缺少 cost_assumed，无法核验预算约束",
                )
            note(
                max(0.0, float((matrix.costs * x).sum()) - float(conditions.budget)),
                "budget",
            )

    if matrix.n:
        if matrix.m:
            reach = (
                matrix.eligible_selectable().astype(float).T @ x
            )  # (n,)
        else:
            reach = np.zeros(matrix.n, dtype=float)
        note(float(np.max(np.maximum(0.0, z - reach))), "coverage_link")

    pairs = _pairs(matrix, conditions)
    if pairs.size and not matrix.capacity_enabled:
        # “可服务即必须覆盖”只属于无容量模型；容量版由 y_ij 与容量行约束分配。
        note(
            float(np.max(np.maximum(0.0, x[pairs[:, 0]] - z[pairs[:, 1]]))),
            "service_completeness",
        )

    if floor_scaled is not None:
        note(
            max(0.0, float(floor_scaled) - float((matrix.scaled_weights * z).sum())),
            "coverage_floor",
        )

    if y is not None:
        per_cell: dict[int, float] = {}
        link_violation = 0.0
        for (i, j), value in y.items():
            per_cell[int(j)] = per_cell.get(int(j), 0.0) + float(value)
            link_violation = max(link_violation, float(value) - float(x[i]))
        note(link_violation, "assignment_link")
        cells = _coverable_cells(matrix, conditions)
        for j in cells:
            note(
                abs(per_cell.get(int(j), 0.0) - float(z[j])),
                "assignment_balance",
            )

    # 容量行复核：Σ_j q_j y_ij − C_i x_i ≤ 0（每个候选 i）
    if matrix.capacity_enabled:
        assert matrix.cell_tasks is not None and matrix.site_capacity_tasks is not None
        if y is not None:
            q = np.asarray(matrix.cell_tasks, dtype=float)
            capacity = float(matrix.site_capacity_tasks)
            loads = np.zeros(matrix.m, dtype=float)
            for (i, j), value in y.items():
                loads[int(i)] += float(q[int(j)]) * float(value)
            if matrix.m:
                slack = loads - capacity * x
                note(float(np.max(np.maximum(0.0, slack))), "site_capacity")
        elif matrix.m and matrix.n:
            # 容量版两阶段都带 y 变量；没有 y 就无法核验容量，不能判为通过
            note(1.0, "site_capacity_unverifiable")

    return VerificationResult(
        ok=worst <= tolerance,
        max_violation=float(worst),
        worst_constraint=worst_name,
        violations=violations,
    )


def _solution_stage_status(solution: Any) -> dict[str, Any]:
    if isinstance(solution, dict):
        data = solution.get("stage_status")
    else:
        data = getattr(solution, "stage_status", None)
    return data if isinstance(data, dict) else {}


def _solution_field(solution: Any, name: str, default: Any = None) -> Any:
    if isinstance(solution, dict):
        return solution.get(name, default)
    return getattr(solution, name, default)


def _parse_gap_token(token: Any) -> Optional[float]:
    if token is None or isinstance(token, bool):
        return None
    try:
        value = float(str(token).strip()) if isinstance(token, str) else float(token)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _stage_code(stage_status: dict[str, Any], stage: str) -> Optional[int]:
    token = stage_status.get(f"{stage}.status_code")
    if token is not None and not isinstance(token, bool):
        try:
            return int(float(str(token).strip()) if isinstance(token, str) else float(token))
        except (TypeError, ValueError):
            return None
    name = stage_status.get(f"{stage}.status")
    if name is None:
        return None
    return {
        "optimal": 0,
        "limit_reached": 1,
        "infeasible": 2,
        "unbounded": 3,
        "error": 4,
    }.get(str(name).strip().lower())


def _stage_verified(stage_status: dict[str, Any], stage: str) -> bool:
    token = stage_status.get(f"{stage}.verified")
    if isinstance(token, bool):
        return token
    return str(token).strip().lower() in {"true", "1", "yes"}


def _solution_values_finite(solution: Any) -> bool:
    """D6 解有限值检查：objectives/assignments/coverage 等数值字段全部有限。"""

    def walk(value: Any) -> bool:
        if value is None or isinstance(value, (bool, str)):
            return True
        if isinstance(value, (int, float)):
            return math.isfinite(float(value))
        if isinstance(value, dict):
            return all(walk(item) for item in value.values())
        if isinstance(value, (list, tuple)):
            return all(walk(item) for item in value)
        return True

    try:
        if hasattr(solution, "model_dump"):
            data = solution.model_dump(mode="json")
        else:
            data = solution
    except Exception:  # noqa: BLE001 - 无法序列化/含非有限值时按不通过处理
        return False
    if isinstance(data, dict):
        data = {key: value for key, value in data.items() if key != "stage_status"}
    return walk(data)


def _proof_from_two_stage(result: Any) -> dict[str, Any]:
    """兼容直接传入 ``TwoStageResult`` 的调用（与 Solution 判定口径一致）。"""

    stage1 = getattr(result, "stage1", None)
    stage2 = getattr(result, "stage2", None)
    raw = str(getattr(result, "optimality", "not_proven"))
    optimality = raw if raw in PROOF_OPTIMALITY_VALUES else "not_proven"

    def _gap(report: Any) -> Optional[float]:
        if report is None:
            return None
        value = getattr(report, "mip_gap", None)
        if value is None:
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    gaps = {"stage1": _gap(stage1), "stage2": _gap(stage2)}
    proven = False
    if optimality == "lexicographic_optimal" and stage1 is not None and stage2 is not None:
        stages_ok = True
        for report, gap in ((stage1, gaps["stage1"]), (stage2, gaps["stage2"])):
            objective = getattr(report, "objective", None)
            status_value = getattr(report, "status", None)
            try:
                status_code = int(status_value) if status_value is not None else -1
            except (TypeError, ValueError):
                status_code = -1
            if not (
                status_code == 0
                and bool(getattr(report, "verified", False))
                and gap is not None
                and math.isfinite(gap)
                and gap <= 0.0
                and objective is not None
                and math.isfinite(float(objective))
            ):
                stages_ok = False
        finite = True
        for name in ("selected_mask", "covered_mask"):
            mask = getattr(result, name, None)
            if mask is not None and not bool(np.all(np.isfinite(np.asarray(mask, dtype=float)))):
                finite = False
        proven = bool(stages_ok and finite)
    return {"optimality": optimality, "proven_optimal": proven, "stage_gaps": gaps}


def solution_proof(solution: Any) -> dict[str, Any]:
    """D6 统一证明状态判定（decisions/API/导出共用）。

    返回 ``{"optimality": str, "proven_optimal": bool, "stage_gaps": {"stage1": float|None, "stage2": float|None}}``。
    ``proven_optimal=True`` 仅当：optimality == "lexicographic_optimal" 且两阶段
    status == 0 (optimal)、两阶段 mip_gap 有限且 <= 0、两阶段 verified == True、
    solution.status == 0 且解的全部数值字段有限；容差最优、限时可行、启发式、
    无解、退化目标一律 False。
    """

    stage_status = _solution_stage_status(solution)
    if not stage_status and hasattr(solution, "stage1"):
        return _proof_from_two_stage(solution)
    raw_optimality = stage_status.get("optimality")
    raw_token = None if raw_optimality is None else str(raw_optimality)
    status_value = _solution_field(solution, "status")
    try:
        status_int = int(status_value) if status_value is not None else None
    except (TypeError, ValueError):
        status_int = None

    if raw_token in PROOF_OPTIMALITY_VALUES:
        optimality = raw_token
    elif raw_token == "infeasible":
        optimality = "no_solution"
    elif raw_token in (None, "degenerate_objective"):
        optimality = "no_solution" if status_int == 2 else "not_proven"
    else:
        optimality = "not_proven"

    stage_gaps: dict[str, Optional[float]] = {
        stage: _parse_gap_token(stage_status.get(f"{stage}.mip_gap"))
        for stage in ("stage1", "stage2")
    }

    proven = False
    if optimality == "lexicographic_optimal":
        stages_ok = True
        for stage in ("stage1", "stage2"):
            gap = stage_gaps[stage]
            if not (
                _stage_code(stage_status, stage) == 0
                and gap is not None
                and math.isfinite(gap)
                and gap <= 0.0
                and _stage_verified(stage_status, stage)
            ):
                stages_ok = False
        solution_gap_raw = _solution_field(solution, "mip_gap")
        solution_gap_ok = True
        if solution_gap_raw is not None:
            solution_gap = _parse_gap_token(solution_gap_raw)
            solution_gap_ok = solution_gap is not None and solution_gap <= 0.0
        if (
            stages_ok
            and solution_gap_ok
            and status_int == 0
            and _solution_values_finite(solution)
        ):
            proven = True

    return {
        "optimality": optimality,
        "proven_optimal": proven,
        "stage_gaps": {"stage1": stage_gaps["stage1"], "stage2": stage_gaps["stage2"]},
    }


def _extract(
    matrix: ServiceMatrix,
    raw_x: np.ndarray,
    z_index: dict[int, int],
    pairs: np.ndarray,
    y_offset: Optional[int],
) -> tuple[np.ndarray, np.ndarray, Optional[dict[tuple[int, int], float]]]:
    m = matrix.m
    x = np.asarray(raw_x[:m], dtype=float) if m else np.zeros(0, dtype=float)
    z = np.zeros(matrix.n, dtype=float)
    for j, col in z_index.items():
        z[j] = float(raw_x[col])
    y: Optional[dict[tuple[int, int], float]] = None
    if y_offset is not None:
        y = {
            (int(i), int(j)): float(raw_x[y_offset + idx])
            for idx, (i, j) in enumerate(pairs)
        }
    return x, z, y


def _finite_or_none(value) -> Optional[float]:
    """求解器可能返回 ±inf（例如尚无对偶界）；契约对象不允许非有限值。"""

    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):  # pragma: no cover
        return None
    if not math.isfinite(number):
        return None
    return number


def _run_stage(
    matrix: ServiceMatrix,
    conditions: SitingConditions,
    *,
    name: str,
    stage: int,
    floor_scaled: Optional[float],
) -> StageReport:
    if stage == 1:
        model, z_index, pairs, y_offset = _build_model(
            matrix, conditions, stage=1, floor_scaled=None
        )
    else:
        assert floor_scaled is not None
        model, z_index, pairs, y_offset = _build_model(
            matrix, conditions, stage=2, floor_scaled=floor_scaled
        )

    started = time.perf_counter()
    result = model.solve(conditions.time_limit_s, conditions.mip_rel_gap)
    runtime_ms = (time.perf_counter() - started) * 1000.0

    status = _status(getattr(result, "status", None))
    message = str(getattr(result, "message", ""))
    raw_x = getattr(result, "x", None)
    raw_gap = getattr(result, "mip_gap", None)
    raw_dual = getattr(result, "mip_dual_bound", None)
    nodes = getattr(result, "mip_node_count", None)
    raw_objective = getattr(result, "fun", None)
    gap = _finite_or_none(raw_gap)
    dual = _finite_or_none(raw_dual)
    objective = _finite_or_none(raw_objective)
    objective_check: Optional[float]
    if raw_objective is None:
        objective_check = None
    else:
        try:
            objective_check = float(raw_objective)
        except (TypeError, ValueError):
            objective_check = float("nan")
        if not math.isfinite(objective_check):
            message += "（求解器目标值非有限，按复核失败处理）"
    if raw_gap is not None and gap is None:
        message += "（求解器未给出有限的 mip_gap，按未报告处理）"
    if raw_dual is not None and dual is None:
        message += "（求解器未给出有限的对偶界，按未报告处理）"

    if raw_x is None:
        return StageReport(
            name=name,
            status=status,
            message=message,
            has_solution=False,
            verified=False,
            max_violation=None,
            worst_constraint=None,
            mip_gap=None if gap is None else float(gap),
            dual_bound=None if dual is None else float(dual),
            node_count=None if nodes is None else int(nodes),
            objective=None if objective is None else float(objective),
            runtime_ms=runtime_ms,
            time_limit_s=float(conditions.time_limit_s),
            mip_rel_gap=float(conditions.mip_rel_gap),
        )

    x, z, y = _extract(matrix, np.asarray(raw_x, dtype=float), z_index, pairs, y_offset)
    verification = verify_solution(
        matrix,
        conditions,
        x=x,
        z=z,
        y=y,
        floor_scaled=floor_scaled if stage == 2 else None,
        objective=objective_check,
    )
    return StageReport(
        name=name,
        status=status,
        message=message,
        has_solution=True,
        verified=verification.ok,
        max_violation=verification.max_violation,
        worst_constraint=verification.worst_constraint,
        mip_gap=None if gap is None else float(gap),
        dual_bound=None if dual is None else float(dual),
        node_count=None if nodes is None else int(nodes),
        objective=None if objective is None else float(objective),
        runtime_ms=runtime_ms,
        time_limit_s=float(conditions.time_limit_s),
        mip_rel_gap=float(conditions.mip_rel_gap),
        x=x,
        z=z,
        y=y,
    )


def _coverage_scaled(matrix: ServiceMatrix, z: np.ndarray) -> float:
    return float((matrix.scaled_weights * (z > 0.5)).sum())


def solve_two_stage(
    matrix: ServiceMatrix, conditions: SitingConditions
) -> TwoStageResult:
    """先最大覆盖，再在不低于该覆盖水平下最小化服务代价。"""

    stage1 = _run_stage(matrix, conditions, name="stage1", stage=1, floor_scaled=None)

    empty_mask = np.zeros(matrix.m, dtype=bool)
    empty_covered = np.zeros(matrix.n, dtype=bool)

    if not stage1.has_solution:
        return TwoStageResult(
            stage1=stage1,
            stage2=None,
            selected_mask=empty_mask,
            covered_mask=empty_covered,
            assignment={},
            assignment_source="none",
            coverage_scaled=0.0,
            cost_scaled=0.0,
            overall_status=stage1.status,
            optimality="no_solution",
            message=f"阶段1未得到可用解（status={int(stage1.status)}）：{stage1.message}",
        )
    if not stage1.verified:
        return TwoStageResult(
            stage1=stage1,
            stage2=None,
            selected_mask=empty_mask,
            covered_mask=empty_covered,
            assignment={},
            assignment_source="none",
            coverage_scaled=0.0,
            cost_scaled=0.0,
            overall_status=SolverStatus.ERROR,
            optimality="no_solution",
            message=(
                "阶段1解未通过约束复核，不能作为可行解报告："
                f"最大违反={stage1.max_violation}（{stage1.worst_constraint}）"
            ),
        )

    assert stage1.x is not None and stage1.z is not None
    floor = _coverage_scaled(matrix, stage1.z)
    stage2 = _run_stage(
        matrix, conditions, name="stage2", stage=2, floor_scaled=floor
    )

    if stage2.has_solution and stage2.verified and stage2.x is not None and stage2.z is not None:
        x = stage2.x
        z = stage2.z
        assignment: dict[int, int] = {}
        if stage2.y:
            for (i, j), value in sorted(stage2.y.items()):
                if value > 0.5:
                    assignment[int(j)] = int(i)
        source = "milp_stage2_y"
        coverage = _coverage_scaled(matrix, z)
        cost = float(
            sum(
                matrix.scaled_weights[j] * matrix.time_s[i, j]
                for j, i in assignment.items()
            )
        )
        covered = z > 0.5
        def _exact(report: StageReport) -> bool:
            return (
                report.status == SolverStatus.OPTIMAL
                and report.verified
                and report.mip_gap is not None
                and math.isfinite(float(report.mip_gap))
                and float(report.mip_gap) <= 0.0
                and report.objective is not None
                and math.isfinite(float(report.objective))
            )

        if stage1.status == SolverStatus.OPTIMAL and stage2.status == SolverStatus.OPTIMAL:
            if _exact(stage1) and _exact(stage2):
                overall = SolverStatus.OPTIMAL
                optimality = "lexicographic_optimal"
                message = (
                    "两阶段字典序最优（在整数化权重目标上：weight_scale="
                    f"{matrix.weight_scale}，weight_scale_rounding_error="
                    f"{matrix.weight_rounding_error}；scaled 界不是未加舍入误差的"
                    "原始权重上界）：阶段1覆盖已证最优，阶段2服务代价在不低于该覆盖"
                    "水平下已证最优。"
                )
            else:
                overall = SolverStatus.OPTIMAL
                optimality = "tolerance_optimal"
                message = (
                    "两阶段均在给定容差内报告最优，但 mip_gap>0 或未报告 gap，"
                    "未证明精确最优，不得宣称精确最优。"
                )
        elif stage1.status == SolverStatus.OPTIMAL:
            overall = SolverStatus.LIMIT_REACHED
            optimality = "time_limited_feasible"
            message = (
                "覆盖已证最优，但阶段2服务代价未在限时内证明最优；"
                "当前为受限时长的可行改善方案。"
            )
        else:
            overall = SolverStatus.LIMIT_REACHED
            optimality = "time_limited_feasible"
            message = (
                "阶段1覆盖未在限时内证明最优；当前覆盖值来自限时可行解，"
                "阶段2只在该覆盖水平下改善服务代价，不作最优性证明。"
            )
        return TwoStageResult(
            stage1=stage1,
            stage2=stage2,
            selected_mask=x > 0.5,
            covered_mask=covered,
            assignment=assignment,
            assignment_source=source,
            coverage_scaled=coverage,
            cost_scaled=cost,
            overall_status=overall,
            optimality=optimality,
            message=message,
        )

    # 阶段 2 没有可用解。
    reason = (
        "阶段2未得到通过复核的解"
        if stage2.has_solution
        else "阶段2未得到任何解"
    )
    overall = (
        SolverStatus.LIMIT_REACHED
        if stage2.status == SolverStatus.LIMIT_REACHED
        else SolverStatus.ERROR
    )

    if matrix.capacity_enabled:
        # 容量版：禁止事后最短时效/就近重分配。退回阶段 1 的可行解，
        # 分配仍直接来自求解器 y_ij（阶段 1 已含容量行并通过复核）。
        assert stage1.x is not None and stage1.z is not None
        x = stage1.x
        covered = stage1.z > 0.5
        assignment: dict[int, int] = {}
        if stage1.y:
            for (i, j), value in sorted(stage1.y.items()):
                if value > 0.5:
                    assignment[int(j)] = int(i)
        coverage = float((matrix.scaled_weights * covered).sum())
        cost = float(
            sum(
                matrix.scaled_weights[j] * matrix.time_s[i, j]
                for j, i in assignment.items()
            )
        )
        return TwoStageResult(
            stage1=stage1,
            stage2=stage2,
            selected_mask=x > 0.5,
            covered_mask=covered,
            assignment=assignment,
            assignment_source="milp_stage1_y_fallback",
            coverage_scaled=coverage,
            cost_scaled=cost,
            overall_status=overall,
            optimality=(
                "time_limited_feasible"
                if overall == SolverStatus.LIMIT_REACHED
                else "not_proven"
            ),
            message=(
                f"{reason}（status={int(stage2.status)}）；容量版不做事后重分配，"
                "已退回阶段1的可行站点与求解器 y_ij 分配，不称最优。"
            ),
        )

    # 无容量版：退回阶段 1 的站点集合，做确定性最短时效分配（仅限无容量模型）。
    x = stage1.x
    evaluation = evaluate_site_set(matrix, x > 0.5)
    assignment = {
        int(j): int(evaluation.best_site[j])
        for j in np.flatnonzero(evaluation.covered)
    }
    return TwoStageResult(
        stage1=stage1,
        stage2=stage2,
        selected_mask=x > 0.5,
        covered_mask=evaluation.covered,
        assignment=assignment,
        assignment_source="deterministic_min_time_on_stage1_sites",
        coverage_scaled=evaluation.scaled_coverage,
        cost_scaled=evaluation.scaled_cost,
        overall_status=overall,
        optimality=(
            "time_limited_feasible"
            if overall == SolverStatus.LIMIT_REACHED
            else "not_proven"
        ),
        message=(
            f"{reason}（status={int(stage2.status)}）；"
            "已退回阶段1站点集合上的确定性最短时效分配，不称最优。"
        ),
    )
