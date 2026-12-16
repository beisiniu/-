"""方案差异：用于强制点/停站/增一站的受益与受损统计（非契约对象）。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict

from ..schemas import Solution

TIME_TOLERANCE = 1e-9


class CellChange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cell_id: str
    kind: str  # newly_covered | lost | improved | worsened | unchanged
    weight: float
    before_site_id: Optional[str] = None
    after_site_id: Optional[str] = None
    before_delivery_s: Optional[float] = None
    after_delivery_s: Optional[float] = None


class SolutionDiff(BaseModel):
    """父方案与子方案的逐格差异汇总。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    changes: tuple[CellChange, ...]
    newly_covered: tuple[str, ...]
    lost: tuple[str, ...]
    improved: tuple[str, ...]
    worsened: tuple[str, ...]
    unchanged: tuple[str, ...]
    reassigned: tuple[str, ...]
    benefited_weight: float
    harmed_weight: float
    newly_covered_weight: float
    lost_weight: float


def diff_solutions(parent: Solution, child: Solution) -> SolutionDiff:
    before = {a.cell_id: a for a in parent.assignments}
    after = {a.cell_id: a for a in child.assignments}

    changes: list[CellChange] = []
    newly: list[str] = []
    lost: list[str] = []
    improved: list[str] = []
    worsened: list[str] = []
    unchanged: list[str] = []
    reassigned: list[str] = []
    benefited_weight = 0.0
    harmed_weight = 0.0
    newly_weight = 0.0
    lost_weight = 0.0

    for cell_id in sorted(set(before) | set(after)):
        b = before.get(cell_id)
        a = after.get(cell_id)
        if b is None and a is not None:
            kind = "newly_covered"
            newly.append(cell_id)
            newly_weight += a.weight
            benefited_weight += a.weight
            weight = a.weight
        elif a is None and b is not None:
            kind = "lost"
            lost.append(cell_id)
            lost_weight += b.weight
            harmed_weight += b.weight
            weight = b.weight
        else:
            assert b is not None and a is not None
            weight = a.weight
            delta = a.delivery_s_without_queue - b.delivery_s_without_queue
            if delta < -TIME_TOLERANCE:
                kind = "improved"
                improved.append(cell_id)
                benefited_weight += weight
            elif delta > TIME_TOLERANCE:
                kind = "worsened"
                worsened.append(cell_id)
                harmed_weight += weight
            else:
                kind = "unchanged"
                unchanged.append(cell_id)
            if a.site_id != b.site_id:
                reassigned.append(cell_id)
        changes.append(
            CellChange(
                cell_id=cell_id,
                kind=kind,
                weight=float(weight),
                before_site_id=None if b is None else b.site_id,
                after_site_id=None if a is None else a.site_id,
                before_delivery_s=None if b is None else b.delivery_s_without_queue,
                after_delivery_s=None if a is None else a.delivery_s_without_queue,
            )
        )

    return SolutionDiff(
        changes=tuple(changes),
        newly_covered=tuple(newly),
        lost=tuple(lost),
        improved=tuple(improved),
        worsened=tuple(worsened),
        unchanged=tuple(unchanged),
        reassigned=tuple(reassigned),
        benefited_weight=float(benefited_weight),
        harmed_weight=float(harmed_weight),
        newly_covered_weight=float(newly_weight),
        lost_weight=float(lost_weight),
    )
