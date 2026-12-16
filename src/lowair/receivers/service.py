"""需求格到接收屋顶的自动匹配（角色 B，T04）。

实现 ``lowair.interfaces.RoofService.match_receivers``。

硬约束（docs/规划规范/03 §3.3）：
- 接收点从**完整合格屋顶池**匹配，不从已选中站点匹配，否则覆盖结果会随选址自我修改；
- 先找本格内部的合格屋顶，再找距离格内代表点不超过 ``max_distance_m`` 的合格屋顶；
- 按（距离、面积、ID）确定性选择；多个格可共用一个接收点；
- 无候选的格保留 ``receiver_id=None``，由调用方派生 ``NO_RECEIVER``，
  **绝不删除难服务需求**；
- ``last_leg_distance_m_proxy`` 只是几何代理，不是步行导航。

资格规则（D2）：接收屋顶与发运站候选共用 ``lowair.roofs.service.face_qualification_reasons``：
父楼存在且高度有效、非 ``QUALITY_INDICATOR_FALSE`` 硬拒绝、几何通过（倾角/退面积/有效多边形）、
``roof_nap >= roof_max - NEAR_MAX_TOLERANCE_M``、``roof_nap + clearance < cruise``。
``buildings`` / ``route_config`` 缺失时无法核验资格：接收池为空并在报告中说明原因，
绝不静默跳过资格检查。软警告不拒绝，随报告披露。
"""

from __future__ import annotations

import math
from typing import Any, Sequence

from shapely.geometry import Point

from ..roofs.geometry import (
    inset_polygon,
    max_nap_m,
    polygon_from_rd,
    usable_position_xy,
)
from ..roofs.service import (
    GEOMETRIC_REASONS,
    face_geometry_reasons,
    face_qualification_reasons,
)
from ..schemas import (
    Building,
    DemandCell,
    ErrorCode,
    EvidenceStatus,
    LowairError,
    Receiver,
    RoofFace,
    RouteConfig,
)

RECEIVER_ID_PREFIX = "R-"

# 接收屋顶是 P0 的预设假设设施（03 §3.3），几何来自真实屋面，设施本身是模型假设。
RECEIVER_EVIDENCE_STATUS = EvidenceStatus.ASSUMED


def _pool_unavailable(
    roof_faces: Sequence[RoofFace], missing: list[str]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    funnel = {
        "semantic_roof_faces": len(roof_faces),
        "geometric_passed": sum(1 for face in roof_faces if not face_geometry_reasons(face)),
        "building_qualified": 0,
    }
    rejected: dict[str, int] = {}
    for face in roof_faces:
        for reason in face_geometry_reasons(face):
            rejected[reason] = rejected.get(reason, 0) + 1
    reason = (
        "receiver roof qualification cannot be verified without "
        + " and ".join(missing)
        + "; receiver pool left empty instead of silently skipping qualification"
    )
    diagnostics = {
        "funnel": funnel,
        "rejected_by_reason": dict(sorted(rejected.items())),
        "soft_warning_counts": {},
        "eligible_roof_soft_warnings": {},
        "qualification_checked": False,
        "qualification_missing": missing,
        "pool_unavailable_reason": reason,
    }
    return [], diagnostics


def _eligible_roofs(
    roof_faces: Sequence[RoofFace],
    buildings: Sequence[Building],
    route_config: RouteConfig,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """完整合格屋顶池（与候选池共用 face_qualification_reasons）。"""
    lookup = {building.building_id: building for building in buildings}
    pool: list[dict[str, Any]] = []
    funnel = {
        "semantic_roof_faces": len(roof_faces),
        "geometric_passed": 0,
        "building_qualified": 0,
    }
    rejected: dict[str, int] = {}
    soft_counts: dict[str, int] = {}
    soft_by_roof: dict[str, list[str]] = {}
    for face in roof_faces:
        building = lookup.get(face.building_id)
        hard, soft = face_qualification_reasons(face, building, route_config)
        for warning in soft:
            soft_counts[warning] = soft_counts.get(warning, 0) + 1
        if soft:
            soft_by_roof[face.roof_id] = list(soft)
        if not any(reason in GEOMETRIC_REASONS for reason in hard):
            funnel["geometric_passed"] += 1
        if hard:
            for reason in hard:
                rejected[reason] = rejected.get(reason, 0) + 1
            continue
        polygon = polygon_from_rd(face.polygon_xy_rd)
        if polygon.is_empty:
            continue
        inset = inset_polygon(polygon)
        area = float(inset.area) if not inset.is_empty else 0.0
        roof_nap = max_nap_m(face.vertices_xyz_nap)
        if roof_nap is None:
            continue
        position = usable_position_xy(polygon, inset)
        if position is None:
            continue
        pool.append(
            {
                "roof_id": face.roof_id,
                "building_id": face.building_id,
                "position": position,
                "point": Point(position[0], position[1]),
                "area": area,
                "roof_nap": roof_nap,
            }
        )
    pool.sort(key=lambda item: item["roof_id"])
    funnel["building_qualified"] = len(pool)
    diagnostics = {
        "funnel": funnel,
        "rejected_by_reason": dict(sorted(rejected.items())),
        "soft_warning_counts": dict(sorted(soft_counts.items())),
        "eligible_roof_soft_warnings": {
            item["roof_id"]: soft_by_roof[item["roof_id"]]
            for item in pool
            if item["roof_id"] in soft_by_roof
        },
        "qualification_checked": True,
        "qualification_missing": [],
        "pool_unavailable_reason": None,
    }
    return pool, diagnostics


def match_receivers_with_report(
    cells: list[DemandCell],
    roof_faces: list[RoofFace],
    max_distance_m: float = 100.0,
    *,
    buildings: list[Building] | None = None,
    route_config: RouteConfig | None = None,
) -> tuple[list[Receiver], list[DemandCell], dict[str, Any]]:
    """匹配接收屋顶并返回逐格诊断（纯 dict，供质量报告使用）。"""
    if not isinstance(max_distance_m, (int, float)) or isinstance(max_distance_m, bool):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "max_distance_m must be a number",
            {"max_distance_m": max_distance_m},
        )
    limit = float(max_distance_m)
    if not math.isfinite(limit) or limit < 0.0:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "max_distance_m must be finite and non-negative",
            {"max_distance_m": max_distance_m},
        )

    missing: list[str] = []
    if buildings is None:
        missing.append("buildings")
    if route_config is None:
        missing.append("route_config")
    if missing:
        pool, diagnostics = _pool_unavailable(roof_faces, missing)
    else:
        pool, diagnostics = _eligible_roofs(roof_faces, buildings, route_config)

    matched: dict[str, dict[str, Any]] = {}
    updated_cells: list[DemandCell] = []
    per_cell: list[dict[str, Any]] = []

    for cell in cells:
        cell_polygon = polygon_from_rd(cell.polygon_rd)
        point = None
        if not cell_polygon.is_empty:
            representative = cell_polygon.representative_point()
            point = (float(representative.x), float(representative.y))
        chosen: dict[str, Any] | None = None
        distance: float | None = None
        tier = "none"
        if point is not None and pool:
            inside: list[tuple[float, dict[str, Any]]] = []
            nearby: list[tuple[float, dict[str, Any]]] = []
            for roof in pool:
                roof_x, roof_y = roof["position"]
                gap = math.hypot(roof_x - point[0], roof_y - point[1])
                if cell_polygon.covers(roof["point"]):
                    inside.append((gap, roof))
                elif gap <= limit:
                    nearby.append((gap, roof))
            candidates = inside or nearby
            tier = "inside_cell" if inside else ("within_distance" if nearby else "none")
            if candidates:
                gap, chosen = min(
                    candidates,
                    key=lambda item: (item[0], -item[1]["area"], item[1]["roof_id"]),
                )
                distance = float(gap)

        if chosen is None:
            updated_cells.append(cell.model_copy(update={"receiver_id": None}))
            per_cell.append(
                {
                    "cell_id": cell.cell_id,
                    "receiver_id": None,
                    "tier": "none",
                    "distance_m": None,
                    "population_count": cell.population_count,
                    "demand_weight": cell.demand_weight,
                }
            )
            continue

        receiver_id = f"{RECEIVER_ID_PREFIX}{chosen['roof_id']}"
        record = matched.setdefault(
            chosen["roof_id"],
            {
                "roof_id": chosen["roof_id"],
                "building_id": chosen["building_id"],
                "position": chosen["position"],
                "roof_nap": chosen["roof_nap"],
                "cells": [],
                "distances": [],
            },
        )
        record["cells"].append(cell.cell_id)
        record["distances"].append(float(distance or 0.0))
        updated_cells.append(cell.model_copy(update={"receiver_id": receiver_id}))
        per_cell.append(
            {
                "cell_id": cell.cell_id,
                "receiver_id": receiver_id,
                "tier": tier,
                "distance_m": distance,
                "population_count": cell.population_count,
                "demand_weight": cell.demand_weight,
            }
        )

    receivers = [
        Receiver(
            receiver_id=f"{RECEIVER_ID_PREFIX}{record['roof_id']}",
            roof_id=record["roof_id"],
            building_id=record.get("building_id"),
            position_rd=[float(record["position"][0]), float(record["position"][1])],
            roof_nap_m=float(record["roof_nap"]),
            matched_cells=sorted(record["cells"]),
            # 多个格共用一个接收点时取最大代理距离（保守上界）。
            last_leg_distance_m_proxy=float(max(record["distances"])),
            evidence_status=RECEIVER_EVIDENCE_STATUS,
        )
        for record in matched.values()
    ]
    receivers.sort(key=lambda receiver: receiver.receiver_id)

    report = {
        "eligible_roof_pool": len(pool),
        "funnel": diagnostics["funnel"],
        "rejected_by_reason": diagnostics["rejected_by_reason"],
        "soft_warning_counts": diagnostics["soft_warning_counts"],
        "eligible_roof_soft_warnings": diagnostics["eligible_roof_soft_warnings"],
        "qualification_checked": diagnostics["qualification_checked"],
        "qualification_missing": diagnostics["qualification_missing"],
        "pool_unavailable_reason": diagnostics["pool_unavailable_reason"],
        "cell_count": len(cells),
        "receiver_count": len(receivers),
        "cells_without_receiver": sum(1 for item in per_cell if item["receiver_id"] is None),
        "cells_inside_cell_match": sum(1 for item in per_cell if item["tier"] == "inside_cell"),
        "cells_within_distance_match": sum(1 for item in per_cell if item["tier"] == "within_distance"),
        "max_distance_m": limit,
        "cells": per_cell,
    }
    return receivers, updated_cells, report


def match_receivers(
    cells: list[DemandCell],
    roof_faces: list[RoofFace],
    max_distance_m: float = 100.0,
    *,
    buildings: list[Building] | None = None,
    route_config: RouteConfig | None = None,
) -> tuple[list[Receiver], list[DemandCell]]:
    """实现 ``RoofService.match_receivers``（新签名 D2）。

    ``buildings`` 与 ``route_config`` 在正式调用必须传入；缺失时接收池为空
    （报告说明原因），不静默跳过资格检查。
    """
    receivers, updated_cells, _ = match_receivers_with_report(
        cells,
        roof_faces,
        max_distance_m,
        buildings=buildings,
        route_config=route_config,
    )
    return receivers, updated_cells


__all__ = [
    "RECEIVER_EVIDENCE_STATUS",
    "RECEIVER_ID_PREFIX",
    "match_receivers",
    "match_receivers_with_report",
]
