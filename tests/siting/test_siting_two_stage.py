"""两阶段字典序 MILP 的性质：覆盖不下降、不锁死 z、解后复核、逐阶段报告。"""

from __future__ import annotations

import numpy as np
import pytest
import siting_bruteforce as bf
import siting_synthetic_networks as fx
from lowair.schemas import SitingAlgorithm, SolverStatus
from lowair.siting.matrix import build_service_matrix
from lowair.siting.milp import SitingConditions, solve_two_stage, verify_solution
from lowair.siting.service import SitingService


def _fixed_z_optimum(network, config, k, z_cells):
    """独立参考：固定 z 集合后最小化 Σ W_j t_ij y_ij（刻意“锁死 z”的错误做法）。"""

    import scipy.sparse as sp
    from scipy.optimize import Bounds, LinearConstraint, milp

    candidates = sorted(site.site_id for site in network.candidates)
    weights = {cell.cell_id: float(cell.demand_weight) for cell in network.cells}
    times: dict[tuple[str, str], float] = {}
    for edge in network.edges:
        if not edge.eligible or edge.delivery_s_without_queue is None:
            continue
        key = (edge.candidate_id, edge.cell_id)
        value = float(edge.delivery_s_without_queue)
        if key not in times or value < times[key]:
            times[key] = value

    pairs = [
        (site, cell)
        for site in candidates
        for cell in sorted(z_cells)
        if (site, cell) in times
    ]
    m = len(candidates)
    n_vars = m + len(pairs)
    rows, cols, vals, lower, upper = [], [], [], [], []
    row = 0
    for idx in range(m):
        rows.append(row)
        cols.append(idx)
        vals.append(1.0)
    lower.append(-np.inf)
    upper.append(float(k))
    row += 1
    for idx, (site, cell) in enumerate(pairs):
        rows.extend([row, row])
        cols.extend([m + idx, candidates.index(site)])
        vals.extend([1.0, -1.0])
        lower.append(-np.inf)
        upper.append(0.0)
        row += 1
    for cell in sorted(z_cells):
        members = [idx for idx, (_, c) in enumerate(pairs) if c == cell]
        if not members:
            return None
        for idx in members:
            rows.append(row)
            cols.append(m + idx)
            vals.append(1.0)
        lower.append(1.0)
        upper.append(1.0)
        row += 1

    c = np.zeros(n_vars)
    scale = int(config.weight_scale)
    for idx, (site, cell) in enumerate(pairs):
        c[m + idx] = round(weights[cell] * scale) * times[(site, cell)]

    matrix = sp.coo_matrix(
        (vals, (rows, cols)), shape=(row, n_vars)
    ).tocsc()
    result = milp(
        c,
        integrality=np.ones(n_vars),
        bounds=Bounds(np.zeros(n_vars), np.ones(n_vars)),
        constraints=LinearConstraint(matrix, np.array(lower), np.array(upper)),
        options={"time_limit": 20.0, "mip_rel_gap": 0.0},
    )
    assert result.status == 0, result.message
    return float(result.fun)


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("k", (1, 2, 3))
def test_stage2_never_reduces_stage1_coverage(seed, k):
    network = fx.random_instance(seed, n_candidates=5, n_cells=6, density=0.5)
    config = fx.siting_config()
    matrix = build_service_matrix(network, config)
    result = solve_two_stage(
        matrix,
        SitingConditions(k=k, budget=None, time_limit_s=20.0, mip_rel_gap=0.0),
    )
    assert result.stage1.status == SolverStatus.OPTIMAL
    assert result.stage2 is not None
    assert result.stage2.status == SolverStatus.OPTIMAL
    stage1_coverage = float(
        matrix.scaled_weights[result.stage1.z > 0.5].sum()
    )
    assert result.coverage_scaled >= stage1_coverage - 1e-9
    assert result.coverage_scaled == stage1_coverage
    assert result.assignment_source == "milp_stage2_y"
    assert result.optimality == "lexicographic_optimal"


def test_fixing_stage1_z_would_be_worse():
    """同覆盖水平下存在更差的 z 集合；正确建模不得被阶段 1 的 z 锁死。"""

    service = SitingService()
    network = fx.z_lock_example()
    config = fx.siting_config()

    solution = service.solve(network, SitingAlgorithm.MILP, 1, config)
    assert solution.status == SolverStatus.OPTIMAL
    assert solution.objective["stage1_objective_scaled"] == 10000.0
    assert set(solution.selected_sites) == {"A"}

    reference = bf.brute_force(network, config, 1)
    assert solution.objective["stage1_objective_scaled"] == reference.best_scaled_coverage
    assert abs(
        solution.objective["weighted_service_time_s"] - reference.best_weighted_time_s
    ) < 1e-9

    # 阶段 1 的另一组最优 z（只覆盖格 3）在固定 z 的错误建模下代价明显更差
    locked = _fixed_z_optimum(network, config, 1, {"3"})
    assert locked is not None
    assert locked > solution.objective["stage2_objective_scaled"] * 10
    assert solution.objective["stage2_objective_scaled"] == 10000.0


def test_stage_reports_are_recorded_per_stage():
    service = SitingService()
    network = fx.truth_example()
    config = fx.siting_config(time_limit_s=7.5, mip_rel_gap=0.0)
    solution = service.solve(network, SitingAlgorithm.MILP, 2, config)

    for stage in ("stage1", "stage2"):
        assert solution.stage_status[f"{stage}.status"] in {"optimal", "limit_reached"}
        assert solution.stage_status[f"{stage}.time_limit_s"] == "7.5"
        assert solution.stage_status[f"{stage}.mip_rel_gap"] == "0.0"
        assert solution.stage_status[f"{stage}.verified"] == "true"
        assert solution.stage_status[f"{stage}.mip_gap"] == "0.0"
        assert solution.stage_status[f"{stage}.dual_bound"] != "none"
        assert solution.stage_status[f"{stage}.runtime_ms"] != "none"
    assert solution.stage_status["verification_tolerance"] == "1e-06"
    assert solution.stage_status["weight_scale"] == "1000"
    assert solution.mip_gap == 0.0
    assert solution.dual_bound is not None


def test_verification_rejects_broken_solutions():
    network = fx.truth_example()
    config = fx.siting_config()
    matrix = build_service_matrix(network, config)
    conditions = SitingConditions(k=2, budget=None, time_limit_s=5.0, mip_rel_gap=0.0)

    x = np.zeros(matrix.m)
    z = np.zeros(matrix.n)
    z[0] = 1.0  # 声称覆盖了没有任何站点服务的格
    result = verify_solution(matrix, conditions, x=x, z=z)
    assert not result.ok
    assert result.worst_constraint == "coverage_link"
    assert result.violations["coverage_link"] == 1.0

    # y 落在未选中的站点上
    x = np.zeros(matrix.m)
    z = np.zeros(matrix.n)
    z[0] = 1.0
    x[0] = 1.0
    y = {(1, 0): 1.0}
    result = verify_solution(matrix, conditions, x=x, z=z, y=y)
    assert not result.ok
    assert result.violations["assignment_link"] == 1.0

    # 同一格分配给两个站点
    x = np.zeros(matrix.m)
    z = np.zeros(matrix.n)
    z[0] = 1.0
    x[0] = 1.0
    x[1] = 1.0
    y = {(0, 0): 1.0, (1, 0): 1.0}
    result = verify_solution(matrix, conditions, x=x, z=z, y=y)
    assert not result.ok
    assert result.violations["assignment_balance"] == 1.0

    # 覆盖下限被违反
    x = np.zeros(matrix.m)
    z = np.zeros(matrix.n)
    result = verify_solution(
        matrix, conditions, x=x, z=z, y={}, floor_scaled=1000.0
    )
    assert not result.ok
    assert result.violations["coverage_floor"] == 1000.0

    # 超过 K
    x = np.ones(matrix.m)
    z = np.zeros(matrix.n)
    result = verify_solution(matrix, conditions, x=x, z=z)
    assert not result.ok
    assert result.violations["k_limit"] == 1.0
