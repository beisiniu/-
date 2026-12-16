"""合成任务集生成。

需求是**明确合成**的模型输入：按人口与显式强度参数生成，不是需求预测，也不使用机器学习。
生成结果必须作为冻结任务文件复用——同一 seed 之下任何算法、任何情景都必须读到同一批任务。

确定性来源：
- 每个需求格使用独立随机流，种子由 (生成器标识, seed, cell_id) 稳定哈希派生，
  因此任务集与 cells 的传入顺序无关，也不依赖 dict 顺序。
- 伪随机数用纯 Python SplitMix64 实现，不依赖 numpy 版本，冻结文件可跨环境复算。
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from ..hashing import stable_hash
from ..schemas import DemandCell, Task, TaskSet, TaskStatus
from ..schemas.common import ErrorCode, LowairError

GENERATOR_ID = "lowair.simulation.tasks/1"

#: 每单件数（包裹数）的假设分布：quantity -> 概率。合成假设，不是观测值。
#: 上限取 2：教学机型 max_payload_kg=2.0、参考物资 0.8 kg/件，2 件=1.6 kg 仍可承运；
#: 若改为 3 件（2.4 kg）会在仿真中触发 PAYLOAD_LIMIT 拒单。
QUANTITY_DISTRIBUTION_ASSUMED: tuple[tuple[int, float], ...] = (
    (1, 0.85),
    (2, 0.15),
)

#: 服务等级（优先级）假设分布：priority -> 概率。数值越大越紧急。
PRIORITY_DISTRIBUTION_ASSUMED: tuple[tuple[int, float], ...] = (
    (1, 0.70),
    (2, 0.25),
    (3, 0.05),
)

_MASK64 = (1 << 64) - 1


def expected_orders_for_basis(
    population_basis: float, orders_per_100_residents_per_day: float
) -> float:
    """统一需求期望公式（D1，容量侧与任务生成侧共用）。

    ``q = population_basis / 100 × orders_per_100_residents_per_day``。
    ``population_basis`` 是人口基数（population_count × clip_fraction，人）；
    ``orders_per_100_residents_per_day`` 是每 100 居民**整个释放窗口（当天）**的假设订单数。
    当天全部订单集中在释放窗口内释放，窗口长度不是强度缩放系数（不再乘 window/86400）。
    """

    return float(population_basis) / 100.0 * float(orders_per_100_residents_per_day)


class _SplitMix64:
    """纯 Python 的确定性伪随机数发生器（SplitMix64）。

    只实现本模块需要的两个操作：均匀浮点数与按权重取整数。
    不使用 numpy，避免其随机流随版本变化导致冻结任务文件不可复算。
    """

    __slots__ = ("_state",)

    def __init__(self, seed: int) -> None:
        self._state = seed & _MASK64

    def next_u64(self) -> int:
        self._state = (self._state + 0x9E3779B97F4A7C15) & _MASK64
        z = self._state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
        return z ^ (z >> 31)

    def random(self) -> float:
        """[0, 1) 上的均匀浮点数（53 位有效位）。"""
        return (self.next_u64() >> 11) * (1.0 / 9007199254740992.0)

    def choice(self, distribution: Sequence[tuple[int, float]]) -> int:
        total = math.fsum(weight for _, weight in distribution)
        if total <= 0.0:
            raise ValueError("distribution weights must be positive")
        target = self.random() * total
        cumulative = 0.0
        for value, weight in distribution:
            cumulative += weight
            if target < cumulative:
                return value
        return distribution[-1][0]


def _cell_stream(seed: int, cell_id: str) -> _SplitMix64:
    digest = stable_hash(GENERATOR_ID, int(seed), cell_id)
    return _SplitMix64(int(digest[:16], 16))


def compute_task_set_hash(tasks: Sequence[Task]) -> str:
    """冻结任务文件的哈希：只覆盖任务本身，不含生成时间。

    因此同一批任务在不同情景（例如不同天气）下重新生成时，文件身份不变，
    可以被不同算法、不同情景安全复用。
    """
    return stable_hash(GENERATOR_ID, [task.model_dump(mode="json") for task in tasks])


def _validate(
    cells: Iterable[DemandCell],
    orders_per_100_residents_per_day: float,
    goods_mass_kg: float,
    goods_volume_cm3: float,
    release_window_s: float,
    sla_s: float,
) -> None:
    numbers = {
        "orders_per_100_residents_per_day": orders_per_100_residents_per_day,
        "goods_mass_kg": goods_mass_kg,
        "goods_volume_cm3": goods_volume_cm3,
        "release_window_s": release_window_s,
        "sla_s": sla_s,
    }
    for name, value in numbers.items():
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
            raise LowairError(ErrorCode.VALIDATION_ERROR, f"{name} must be a finite number")
    if orders_per_100_residents_per_day < 0:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "orders_per_100_residents_per_day must be >= 0")
    if goods_mass_kg < 0 or goods_volume_cm3 < 0:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "goods mass/volume must be >= 0")
    if release_window_s <= 0:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "release_window_s must be > 0")
    if sla_s < 0:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "sla_s must be >= 0")
    seen: set[str] = set()
    for cell in cells:
        if cell.cell_id in seen:
            raise LowairError(ErrorCode.VALIDATION_ERROR, f"duplicate cell_id: {cell.cell_id}")
        seen.add(cell.cell_id)


def _population_basis(cell: DemandCell) -> float | None:
    """返回可用于生成订单的人口基数；不可用时返回 None（不填 0，不猜测）。"""
    if "population_count" in cell.unknown_fields:
        return None
    population = cell.population_count
    if population is None:
        return None
    value = float(population)
    if not math.isfinite(value) or value < 0.0:
        # CBS 的 -99995/-99997 等特殊负值不是负人口，也不是 0，按未知处理。
        return None
    clip = float(cell.clip_fraction)
    if not math.isfinite(clip) or clip < 0.0:
        return None
    return value * clip


def generate_task_set(
    scenario_id: str,
    case_id: str,
    cells: list[DemandCell],
    orders_per_100_residents_per_day: float,
    seed: int,
    goods_mass_kg: float,
    goods_volume_cm3: float,
    release_window_s: float,
    sla_s: float,
) -> TaskSet:
    """生成冻结的合成任务集。

    订单数 = expected_orders_for_basis(人口基数, orders_per_100_residents_per_day)
    = 人口基数(人) / 100 × orders_per_100_residents_per_day（D1 统一公式），
    人口基数 = population_count × clip_fraction（边界格按相交面积比例修正，格内均匀假设）。
    期望订单数用无偏随机取整落成整数：floor(λ) + Bernoulli(λ - floor(λ))。
    """
    _validate(
        cells,
        orders_per_100_residents_per_day,
        goods_mass_kg,
        goods_volume_cm3,
        release_window_s,
        sla_s,
    )
    intensity = float(orders_per_100_residents_per_day)
    window = float(release_window_s)
    sla = float(sla_s)

    tasks: list[Task] = []
    cell_expectations: list[dict[str, Any]] = []
    unknown_population_cell_ids: list[str] = []
    expected_orders_total = 0.0

    for cell in sorted(cells, key=lambda item: item.cell_id):
        basis = _population_basis(cell)
        if basis is None:
            unknown_population_cell_ids.append(cell.cell_id)
            cell_expectations.append(
                {
                    "cell_id": cell.cell_id,
                    "population_basis": None,
                    "expected_orders": None,
                    "orders": 0,
                    "reason": "UNKNOWN_POPULATION",
                }
            )
            continue
        expected = expected_orders_for_basis(basis, intensity)
        expected_orders_total += expected
        stream = _cell_stream(seed, cell.cell_id)
        whole = math.floor(expected)
        orders = whole + (1 if stream.random() < (expected - whole) else 0)
        for index in range(orders):
            release_s = float(math.floor(stream.random() * window))
            quantity = stream.choice(QUANTITY_DISTRIBUTION_ASSUMED)
            priority = stream.choice(PRIORITY_DISTRIBUTION_ASSUMED)
            tasks.append(
                Task(
                    task_id=f"{cell.cell_id}-T{index:03d}",
                    cell_id=cell.cell_id,
                    quantity=quantity,
                    volume_cm3=float(goods_volume_cm3) * quantity,
                    mass_kg_assumed=float(goods_mass_kg) * quantity,
                    release_s=release_s,
                    due_s=release_s + sla,
                    priority=priority,
                    status=TaskStatus.RELEASED,
                )
            )
        cell_expectations.append(
            {
                "cell_id": cell.cell_id,
                "population_basis": basis,
                "expected_orders": expected,
                "orders": orders,
                "reason": None,
            }
        )

    tasks.sort(key=lambda task: (task.release_s, task.task_id))
    digest = compute_task_set_hash(tasks)

    params: dict[str, Any] = {
        "generator": GENERATOR_ID,
        "synthetic": True,
        "evidence_status": "assumed",
        "demand_model": "population_times_intensity_no_ml",
        "demand_window_model": "full_day_orders_released_in_window",
        "population_basis_rule": "population_count * clip_fraction / 100 * orders_per_100_residents_per_day",
        "population_basis_formula": "expected_orders_for_basis(population_basis, orders_per_100_residents_per_day)",
        "rounding_rule": "floor(expected) + Bernoulli(expected - floor(expected))",
        "release_rule": "floor(u * release_window_s)",
        "orders_per_100_residents_per_day": intensity,
        "orders_per_100_residents_per_day_assumed": True,
        "goods_mass_kg": float(goods_mass_kg),
        "goods_volume_cm3": float(goods_volume_cm3),
        "release_window_s": window,
        "sla_s": sla,
        "seed": int(seed),
        "cell_count": len(cells),
        "unknown_population_cell_count": len(unknown_population_cell_ids),
        "unknown_population_cell_ids": unknown_population_cell_ids,
        "expected_orders_total": expected_orders_total,
        "orders_total": len(tasks),
        "quantity_distribution_assumed": {str(k): v for k, v in QUANTITY_DISTRIBUTION_ASSUMED},
        "priority_distribution_assumed": {str(k): v for k, v in PRIORITY_DISTRIBUTION_ASSUMED},
        "cell_expectations": cell_expectations,
        "notes": [
            "订单为明确合成的模型输入，不是真实需求，也不来自需求预测机器学习。",
            "当天全部订单集中在 release_window_s 内释放；orders_per_100_residents_per_day "
            "是每 100 居民整个释放窗口（当天）的假设订单数，窗口长度不是强度缩放系数。",
            "人口未知的网格不生成订单，也不以 0 代替；其 cell_id 列在 unknown_population_cell_ids。",
            "件数与优先级分布是显式假设，不是观测值。",
            "件数上限按教学机型载重与参考物资质量设定；质量=单件质量×件数，仿真会按任务质量复核载重。",
        ],
    }

    return TaskSet(
        task_set_id=f"TS-{digest[:16]}",
        scenario_id=scenario_id,
        case_id=case_id,
        tasks=tasks,
        params=params,
        hash=digest,
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
