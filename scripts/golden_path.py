"""黄金路径验收脚本：按 04 任务书的顺序把一条链真实算完并落盘。

用法（在仓库根目录）：
    ./.venv/Scripts/python.exe -X utf8 scripts/golden_path.py

它只调用冻结契约里的模块入口，因此也是各模块实现是否对齐接口的验收器。
任何一步缺失都会以明确错误退出，不允许用假数据填充。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from lowair.presets import (  # noqa: E402
    AIRCRAFT_TEMPLATES,
    DEFAULT_ROUTE_CONFIG,
    DEFAULT_SIMULATION_CONFIG,
    DEFAULT_SITING_CONFIG,
    GOODS_TEMPLATES,
    ORDERS_PER_100_RESIDENTS_PER_DAY,
    RECEIVER_MAX_DISTANCE_M,
    SLA_S,
)
from lowair.schemas import SitingAlgorithm  # noqa: E402

CASE_ID = "delft_500m_v1"
OUT = ROOT / "data" / "runs" / "golden_path"


def step(name: str):
    print(f"\n=== {name} ===", flush=True)
    return time.perf_counter()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    summary: dict[str, object] = {}

    from lowair.case_bundles.service import (
        load_buildings,
        load_bundle,
        load_cells,
        load_weather,
        raw_cityjson_paths,
    )

    t0 = step("T02 案例包")
    bundle = load_bundle(CASE_ID)
    buildings = load_buildings(CASE_ID)
    cells = load_cells(CASE_ID)
    weather = load_weather(CASE_ID)
    pages = raw_cityjson_paths(CASE_ID)
    summary["case"] = {
        "case_id": bundle.case_id,
        "bundle_hash": bundle.bundle_hash,
        "buildings": len(buildings),
        "cells": len(cells),
        "raw_pages": len(pages),
        "quality": bundle.quality_summary.model_dump(),
    }
    print(json.dumps(summary["case"], ensure_ascii=False, indent=2))

    t0 = step("T04 屋顶候选与接收点")
    from lowair.receivers.service import match_receivers
    from lowair.roofs.service import extract_roof_faces, screen_sites, stratify_candidates

    roof_faces = extract_roof_faces(pages, buildings)
    sites = screen_sites(roof_faces, buildings, DEFAULT_ROUTE_CONFIG)
    passed = [s for s in sites if s.geometry_screen_status.value == "passed"]
    candidates = stratify_candidates(passed, DEFAULT_SITING_CONFIG.candidate_cap, [])
    receivers, cells = match_receivers(
        cells,
        roof_faces,
        RECEIVER_MAX_DISTANCE_M,
        buildings=buildings,
        route_config=DEFAULT_ROUTE_CONFIG,
    )
    summary["roofs"] = {
        "roof_faces": len(roof_faces),
        "sites_passed": len(passed),
        "candidates": len(candidates),
        "receivers": len(receivers),
        "cells_without_receiver": sum(1 for c in cells if c.receiver_id is None),
    }
    print(json.dumps(summary["roofs"], ensure_ascii=False, indent=2))

    t0 = step("T05/T06 路径与服务矩阵")
    from lowair.routing.service import build_network

    aircraft = AIRCRAFT_TEMPLATES["teaching_quad_2kg"]
    goods = GOODS_TEMPLATES["parcel_small"]
    network = build_network(
        scenario_id="golden_path",
        case_id=CASE_ID,
        bbox_rd=list(bundle.bbox_rd or []),
        buildings=buildings,
        cells=cells,
        candidates=candidates,
        receivers=receivers,
        route_config=DEFAULT_ROUTE_CONFIG,
        aircraft_config=aircraft,
        weather=weather,
        goods_mass_kg=goods.mass_kg_assumed,
        sla_s=SLA_S,
    )
    eligible = [e for e in network.edges if e.eligible]
    summary["network"] = {
        "routes": len(network.routes),
        "edges": len(network.edges),
        "eligible_edges": len(eligible),
        "runtime_ms": network.runtime_ms,
        "warnings": network.warnings,
    }
    print(json.dumps(summary["network"], ensure_ascii=False, indent=2))

    t0 = step("T07 两阶段选址")
    from lowair.siting.service import SitingService

    siting = SitingService()
    solutions = {}
    for algorithm in (SitingAlgorithm.MILP, SitingAlgorithm.GREEDY, SitingAlgorithm.RANDOM):
        solution = siting.solve(network, algorithm, 2, DEFAULT_SITING_CONFIG, seed=0)
        solutions[algorithm.value] = solution
        print(
            f"{algorithm.value}: sites={solution.selected_sites} "
            f"coverage={solution.coverage_metrics.coverage_ratio:.4f} "
            f"status={int(solution.status)} gap={solution.mip_gap}"
        )
    summary["siting"] = {
        name: {
            "selected_sites": s.selected_sites,
            "coverage_ratio": s.coverage_metrics.coverage_ratio,
            "objective": s.objective,
            "status": int(s.status),
            "mip_gap": s.mip_gap,
        }
        for name, s in solutions.items()
    }
    milp = solutions[SitingAlgorithm.MILP.value]

    t0 = step("T10 三个决策动作")
    decisions = {
        "add_one": siting.decide_add_one(network, milp, DEFAULT_SITING_CONFIG),
        "force_site": siting.decide_force_site(
            network, milp, candidates[0].site_id if candidates else "", DEFAULT_SITING_CONFIG
        ),
        "outage": siting.decide_outage(
            network, milp, milp.selected_sites[0] if milp.selected_sites else "", DEFAULT_SITING_CONFIG
        ),
    }
    summary["decisions"] = {
        name: {"kind": d.kind.value, "deltas": d.deltas, "notes": d.notes}
        for name, d in decisions.items()
    }
    print(json.dumps(summary["decisions"], ensure_ascii=False, indent=2))

    t0 = step("T08 一天任务仿真")
    from lowair.simulation.service import SimulationService

    simulation_service = SimulationService()
    task_set = simulation_service.generate_task_set(
        scenario_id="golden_path",
        case_id=CASE_ID,
        cells=cells,
        orders_per_100_residents_per_day=ORDERS_PER_100_RESIDENTS_PER_DAY,
        seed=0,
        goods_mass_kg=goods.mass_kg_assumed,
        goods_volume_cm3=goods.volume_cm3_assumed,
        release_window_s=DEFAULT_SIMULATION_CONFIG.release_window_s,
        sla_s=SLA_S,
    )
    simulation = simulation_service.simulate(
        scenario_id="golden_path",
        solution=milp,
        network=network,
        task_set=task_set,
        config=DEFAULT_SIMULATION_CONFIG,
        aircraft_config=aircraft,
    )
    summary["simulation"] = {
        "tasks": len(task_set.tasks),
        "events": len(simulation.events),
        "metrics": simulation.metrics.model_dump(),
    }
    print(json.dumps(summary["simulation"], ensure_ascii=False, indent=2))

    t0 = step("T12 Amazon 独立业务校验")
    from lowair.benchmark import BenchmarkService

    benchmark = BenchmarkService().run_amazon_integrity("amazon_almrrc13_v1")
    summary["benchmark"] = {
        "route_count": benchmark.route_count,
        "all_passed": benchmark.all_passed,
        "total_packages": benchmark.total_packages,
    }
    print(json.dumps(summary["benchmark"], ensure_ascii=False, indent=2))

    (OUT / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
    )
    print(f"\n黄金路径完成，摘要写入 {OUT / 'summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
