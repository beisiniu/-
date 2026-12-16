"""求解性能样本：契约默认规模（候选≤80、需求≤100）下的实际耗时与诚实报告。

只断言“能完成、报告自洽、不超宽松上限”，具体耗时以打印值为准（pytest -s 可见）。
"""

from __future__ import annotations

import time

import siting_synthetic_networks as fx
from lowair.schemas import SitingAlgorithm, SolverStatus
from lowair.siting.service import SitingService


def test_small_scale_instance_is_proven_optimal():
    """与本轮验证材料同规模（16 候选 × 24 需求）必须两阶段都证明最优。"""

    service = SitingService()
    network = fx.random_instance(101, n_candidates=16, n_cells=24, density=0.6)
    config = fx.siting_config(time_limit_s=30.0)

    for k in (1, 2, 3):
        started = time.perf_counter()
        solution = service.solve(network, SitingAlgorithm.MILP, k, config)
        elapsed = time.perf_counter() - started
        print(
            f"[perf] milp 16x24 K={k}: {elapsed * 1000:.1f} ms, "
            f"coverage={solution.coverage_metrics.coverage_ratio:.3f}"
        )
        assert solution.status == SolverStatus.OPTIMAL
        assert solution.stage_status["optimality"] == "lexicographic_optimal"
        assert elapsed < 30.0


def test_default_scale_instance_reports_honestly():
    """60 候选 × 100 需求：阶段 2 可能超时，此时必须如实标记为限时可行改善。"""

    service = SitingService()
    network = fx.random_instance(101, n_candidates=60, n_cells=100, density=0.3)
    config = fx.siting_config(time_limit_s=20.0)

    for k in (2, 5):
        started = time.perf_counter()
        solution = service.solve(network, SitingAlgorithm.MILP, k, config)
        elapsed = time.perf_counter() - started
        print(
            f"[perf] milp 60x100 K={k}: {elapsed * 1000:.1f} ms, "
            f"status={int(solution.status)}, "
            f"optimality={solution.stage_status['optimality']}, "
            f"coverage={solution.coverage_metrics.coverage_ratio:.3f}, "
            f"stage1={solution.stage_status['stage1.status']}/"
            f"{solution.stage_status['stage1.runtime_ms']} ms, "
            f"stage2={solution.stage_status.get('stage2.status')}/"
            f"{solution.stage_status.get('stage2.runtime_ms')} ms"
        )
        assert elapsed < 90.0
        if solution.status == SolverStatus.OPTIMAL:
            assert solution.stage_status["stage1.status"] == "optimal"
            assert solution.stage_status["stage2.status"] == "optimal"
            assert solution.stage_status["optimality"] == "lexicographic_optimal"
        else:
            assert solution.stage_status["optimality"] != "lexicographic_optimal"
            assert solution.status == SolverStatus.LIMIT_REACHED
        # 无论是否证明最优，报告的分配都必须自洽
        for assignment in solution.assignments:
            assert assignment.site_id in solution.selected_sites


def test_baselines_at_default_scale():
    service = SitingService()
    network = fx.random_instance(102, n_candidates=60, n_cells=100, density=0.3)
    config = fx.siting_config()

    for algorithm in (SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        started = time.perf_counter()
        solution = service.solve(network, algorithm, 5, config, None, 1)
        elapsed = time.perf_counter() - started
        print(
            f"[perf] {algorithm.value} 60x100 K=5: {elapsed * 1000:.1f} ms, "
            f"coverage={solution.coverage_metrics.coverage_ratio:.3f}"
        )
        assert elapsed < 60.0
        assert solution.selected_sites
