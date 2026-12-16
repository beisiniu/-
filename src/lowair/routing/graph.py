"""稀疏栅格图与一次性多源 Dijkstra。

- 8 邻域，**禁止对角穿角**：斜向移动要求两个正交邻格同时可通行。
- 代价 = 长度 × (w_a + w_b) / 2，w 为节点权重（最短策略恒为 1）。
  代价对方向对称，因此无向图一次 Dijkstra 即可覆盖去程与返程几何。
- 每个源点跑一次 Dijkstra 得到到所有目标的距离与前驱；不在 MILP 循环里调用 A*。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.sparse import coo_matrix, csr_matrix
from scipy.sparse.csgraph import dijkstra

from ..risk.policy import CostModel, build_cost_model
from ..schemas import RoutePolicy
from .grid import SpatialModel

#: 8 邻域方向 (drow, dcol)。
DIRECTIONS: tuple[tuple[int, int], ...] = (
    (0, 1),
    (0, -1),
    (1, 0),
    (-1, 0),
    (1, 1),
    (1, -1),
    (-1, 1),
    (-1, -1),
)


@dataclass
class GridGraph:
    """可通行细网格构成的稀疏图。"""

    spec: object
    node_index: np.ndarray  # 展平细网格索引 -> 紧凑节点号（不可通行为 -1）
    node_cells: np.ndarray  # 紧凑节点号 -> 展平细网格索引
    matrix: csr_matrix
    cost_model: CostModel
    edge_count: int

    @property
    def node_count(self) -> int:
        return int(self.node_cells.size)

    def node_xy(self, node: int) -> tuple[float, float]:
        return self.spec.cell_center(int(self.node_cells[int(node)]))

    def node_cell(self, node: int) -> int:
        return int(self.node_cells[int(node)])


def build_graph(model: SpatialModel, policy: RoutePolicy, risk_lambda: float) -> GridGraph:
    """按策略构造代价图。"""
    spec = model.spec
    passable = model.passable()
    cells_2d = np.arange(spec.size, dtype=np.int64).reshape(spec.ny, spec.nx)
    ids = np.full(spec.size, -1, dtype=np.int64)
    node_cells = np.flatnonzero(passable)
    ids[node_cells] = np.arange(node_cells.size, dtype=np.int64)
    ids_2d = ids.reshape(spec.ny, spec.nx)

    cost_model = build_cost_model(
        model.grid.density_cost,
        model.population_reference,
        policy,
        float(risk_lambda),
    )
    weights = np.asarray(cost_model.weights, dtype=float)

    rows: list[np.ndarray] = []
    cols: list[np.ndarray] = []
    data: list[np.ndarray] = []
    for drow, dcol in DIRECTIONS:
        r0 = max(0, -drow)
        r1 = min(spec.ny, spec.ny - drow)
        c0 = max(0, -dcol)
        c1 = min(spec.nx, spec.nx - dcol)
        if r1 <= r0 or c1 <= c0:
            continue
        src_ids = ids_2d[r0:r1, c0:c1]
        dst_ids = ids_2d[r0 + drow : r1 + drow, c0 + dcol : c1 + dcol]
        src_cells = cells_2d[r0:r1, c0:c1]
        dst_cells = cells_2d[r0 + drow : r1 + drow, c0 + dcol : c1 + dcol]
        valid = (src_ids >= 0) & (dst_ids >= 0)
        if drow != 0 and dcol != 0:
            # 禁止对角穿角：两个正交邻格必须同时可通行。
            side_a = ids_2d[r0:r1, c0 + dcol : c1 + dcol]
            side_b = ids_2d[r0 + drow : r1 + drow, c0:c1]
            valid &= (side_a >= 0) & (side_b >= 0)
        if not valid.any():
            continue
        length = spec.step * (float(np.hypot(drow, dcol)))
        source_ids = src_ids[valid]
        target_ids = dst_ids[valid]
        cost = length * (weights[src_cells[valid]] + weights[dst_cells[valid]]) / 2.0
        rows.append(source_ids)
        cols.append(target_ids)
        data.append(cost)

    node_count = int(node_cells.size)
    if rows:
        matrix = coo_matrix(
            (np.concatenate(data), (np.concatenate(rows), np.concatenate(cols))),
            shape=(node_count, node_count),
        ).tocsr()
        edge_count = int(matrix.nnz)
    else:
        matrix = csr_matrix((node_count, node_count), dtype=float)
        edge_count = 0

    return GridGraph(
        spec=spec,
        node_index=ids,
        node_cells=node_cells,
        matrix=matrix,
        cost_model=cost_model,
        edge_count=edge_count,
    )


@dataclass(frozen=True)
class SourceSearch:
    """单个源点的 Dijkstra 结果。"""

    node: int
    distance: np.ndarray
    predecessor: np.ndarray

    def reachable(self, node: int) -> bool:
        return bool(np.isfinite(self.distance[int(node)]))

    def path(self, target: int) -> list[int] | None:
        """回溯前驱数组，返回源→目标的节点序列。"""
        target = int(target)
        if not self.reachable(target):
            return None
        nodes = [target]
        current = target
        guard = 0
        limit = int(self.distance.size) + 1
        while current != self.node:
            previous = int(self.predecessor[current])
            if previous < 0:
                return None
            nodes.append(previous)
            current = previous
            guard += 1
            if guard > limit:
                return None
        nodes.reverse()
        return nodes


def multi_source_dijkstra(graph: GridGraph, sources: list[int]) -> tuple[np.ndarray, np.ndarray]:
    """对给定源点批量跑 Dijkstra，返回 (距离矩阵, 前驱矩阵)。"""
    if not sources:
        empty = np.zeros((0, graph.node_count), dtype=float)
        return empty, np.zeros((0, graph.node_count), dtype=np.int64)
    if graph.node_count == 0:
        return (
            np.full((len(sources), 0), np.inf),
            np.full((len(sources), 0), -9999, dtype=np.int64),
        )
    distance, predecessor = dijkstra(
        graph.matrix,
        directed=False,
        indices=np.asarray(sources, dtype=np.int64),
        return_predecessors=True,
    )
    return np.asarray(distance, dtype=float), np.asarray(predecessor)


def search_from(graph: GridGraph, source: int) -> SourceSearch:
    """单源 Dijkstra（供 plan_route 独立复用）。"""
    distance, predecessor = multi_source_dijkstra(graph, [int(source)])
    return SourceSearch(node=int(source), distance=distance[0], predecessor=predecessor[0])
