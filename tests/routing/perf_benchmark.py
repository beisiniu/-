"""性能样本脚本（不属于 pytest 收集范围）。

用法：
    ./.venv/Scripts/python.exe tests/routing/perf_benchmark.py

生成一个固定种子的合成 1 km² 场景（建筑、100 m 源网格、候选站点、接收点），
测量网格构建、图构建、多源 Dijkstra、路径平滑与暴露指标的实际耗时。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "routing" / "fixtures"))

from lowair.routing.graph import build_graph, multi_source_dijkstra  # noqa: E402
from lowair.routing.grid import build_spatial_model  # noqa: E402
from lowair.routing.service import RoutingService  # noqa: E402
from lowair.schemas import RoutePolicy  # noqa: E402
from synthetic_world import (  # noqa: E402
    aircraft,
    building,
    demand_cell,
    receiver,
    route_config,
    site,
    weather,
)

BBOX = [0.0, 0.0, 1000.0, 1000.0]


def make_case(seed: int = 7, building_count: int = 3000, candidate_count: int = 60, cell_count: int = 100):
    rng = np.random.default_rng(seed)
    buildings = []
    # 用抖动格网放置建筑，保证互不重叠（真实 3DBAG 建筑不会互相重叠）。
    side = int(np.ceil(np.sqrt(building_count)))
    lot = 960.0 / side
    for index in range(building_count):
        row, col = divmod(index, side)
        width = float(rng.uniform(6.0, min(14.0, lot - 4.0)))
        depth = float(rng.uniform(6.0, min(14.0, lot - 4.0)))
        x = col * lot + float(rng.uniform(0.0, max(0.0, lot - width)))
        y = row * lot + float(rng.uniform(0.0, max(0.0, lot - depth)))
        roof = float(rng.choice([8.0, 12.0, 15.0, 20.0, 45.0, 60.0], p=[0.24, 0.26, 0.23, 0.23, 0.03, 0.01]))
        buildings.append(
            building(f"b{index:05d}", x, y, x + width, y + depth, roof_max=roof)
        )

    low = [item for item in buildings if item.roof_max_nap_m is not None and item.roof_max_nap_m <= 20.0]
    low_centres = np.array(
        [
            (
                (min(point[0] for point in item.footprint_rd.coordinates[0]) + max(point[0] for point in item.footprint_rd.coordinates[0])) / 2.0,
                (min(point[1] for point in item.footprint_rd.coordinates[0]) + max(point[1] for point in item.footprint_rd.coordinates[0])) / 2.0,
            )
            for item in low
        ]
    )

    cells = []
    receivers = []
    grid = int(np.ceil(np.sqrt(cell_count)))
    step = 1000.0 / grid
    for row in range(grid):
        for col in range(grid):
            index = row * grid + col
            x0 = col * step
            y0 = row * step
            population = None if rng.random() < 0.03 else float(rng.integers(0, 400))
            receiver_id = f"R{index:03d}"
            cells.append(
                demand_cell(
                    f"c{index:03d}", x0, y0, x0 + step, y0 + step, population=population, receiver_id=receiver_id
                )
            )
            centre = np.array([x0 + step / 2.0, y0 + step / 2.0])
            nearest = int(np.argmin(np.hypot(low_centres[:, 0] - centre[0], low_centres[:, 1] - centre[1])))
            support = low[nearest]
            receivers.append(
                receiver(
                    receiver_id,
                    f"roof{index:03d}",
                    float(low_centres[nearest][0]),
                    float(low_centres[nearest][1]),
                    float(support.roof_max_nap_m),
                    matched_cells=[f"c{index:03d}"],
                    last_leg_distance_m_proxy=40.0,
                )
            )

    # 候选站点放在低层建筑上（保证起飞平面低于巡航平面）。
    candidates = []
    for index, item in enumerate(low[:candidate_count]):
        bounds = item.footprint_rd.coordinates[0]
        xs = [point[0] for point in bounds]
        ys = [point[1] for point in bounds]
        candidates.append(
            site(
                f"S{index:03d}",
                f"roof_s{index:03d}",
                item.building_id,
                (min(xs) + max(xs)) / 2.0,
                (min(ys) + max(ys)) / 2.0,
                float(item.roof_max_nap_m),
            )
        )
    return buildings, cells, candidates, receivers


def main() -> int:
    buildings, cells, candidates, receivers = make_case()
    config = route_config()
    print(f"buildings={len(buildings)} cells={len(cells)} candidates={len(candidates)} receivers={len(receivers)}")

    start = time.perf_counter()
    model = build_spatial_model(buildings, cells, BBOX, config)
    grid_seconds = time.perf_counter() - start
    print(
        f"grid: {model.spec.nx}x{model.spec.ny}={model.spec.size} cells, "
        f"blocked={model.stats['blocked_cell_count']}, unknown={model.stats['unknown_cell_count']}, "
        f"{grid_seconds * 1000:.0f} ms"
    )

    start = time.perf_counter()
    graph = build_graph(model, config.policy, float(config.risk_lambda))
    graph_seconds = time.perf_counter() - start
    print(f"graph: nodes={graph.node_count} edges={graph.edge_count} {graph_seconds * 1000:.0f} ms")

    sources = list(range(min(60, graph.node_count)))
    start = time.perf_counter()
    distance, predecessor = multi_source_dijkstra(graph, sources)
    dijkstra_seconds = time.perf_counter() - start
    print(f"dijkstra: {len(sources)} sources {dijkstra_seconds * 1000:.0f} ms")

    service = RoutingService()
    start = time.perf_counter()
    network = service.build_network(
        scenario_id="perf",
        case_id="perf_fixture",
        bbox_rd=BBOX,
        buildings=buildings,
        cells=cells,
        candidates=candidates,
        receivers=receivers,
        route_config=config,
        aircraft_config=aircraft(),
        weather=weather(),
        goods_mass_kg=0.8,
        sla_s=3600.0,
    )
    total_seconds = time.perf_counter() - start
    eligible = sum(1 for edge in network.edges if edge.eligible)
    print(
        f"build_network: routes={len(network.routes)} edges={len(network.edges)} eligible={eligible} "
        f"{total_seconds:.2f} s (runtime_ms={network.runtime_ms:.0f})"
    )
    print(f"cache: {service.cache.stats()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
