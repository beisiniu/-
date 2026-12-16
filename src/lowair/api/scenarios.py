"""场景冻结：候选与接收映射在场景冻结前完成，并写入不可变场景目录。

场景本身不是作业（03 契约第8节：POST /scenarios 直接返回 scenario_id/config_hash），
但它依赖其他模块的服务；模块缺失时返回 UNSUPPORTED_CAPABILITY，不伪造空候选。
"""

from __future__ import annotations

from typing import Any

from lowair.jobs import services
from lowair.jobs.handlers import require_capability, resolve_case
from lowair.schemas import Capability, ErrorCode, LowairError, Scenario
from lowair.schemas.api import ScenarioCreateRequest
from lowair.storage import jsonio
from lowair.storage.hashing_bridge import stable_hash
from lowair.storage.ids import new_id, utc_now
from lowair.storage.paths import DataPaths
from lowair.storage.repository import Repository

try:  # 与其他角色共享的教学默认参数
    from lowair.presets import RECEIVER_FACILITY_ASSUMPTION, RECEIVER_MAX_DISTANCE_M
except Exception:  # noqa: BLE001
    RECEIVER_MAX_DISTANCE_M = 100.0
    RECEIVER_FACILITY_ASSUMPTION = None


def _model_list(items: Any, what: str) -> list[dict[str, Any]]:
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, f"{what} must be a list", {"type": type(items).__name__}
        )
    result: list[dict[str, Any]] = []
    for item in items:
        if hasattr(item, "model_dump"):
            result.append(item.model_dump(mode="json"))
        elif isinstance(item, dict):
            result.append(item)
        else:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"{what} items must be contract objects",
                {"type": type(item).__name__},
            )
    return result


def create_scenario(paths: DataPaths, repo: Repository, request: ScenarioCreateRequest) -> dict[str, Any]:
    bundle = resolve_case(request.case_id)
    require_capability(bundle, Capability.URBAN_ROUTING)

    buildings = services.invoke("load_buildings", request.case_id)
    cells = services.invoke("load_cells", request.case_id)
    raw_paths = services.invoke("raw_cityjson_paths", request.case_id)

    roof_faces = services.invoke("extract_roof_faces", raw_paths, buildings)
    sites = services.invoke("screen_sites", roof_faces, buildings, request.route_config)
    candidates = services.invoke(
        "stratify_candidates",
        sites,
        request.siting_config.candidate_cap,
        request.siting_config.forced_sites,
    )
    receivers, matched_cells = services.invoke(
        "match_receivers",
        cells,
        roof_faces,
        RECEIVER_MAX_DISTANCE_M,
        buildings=buildings,
        route_config=request.route_config,
    )

    # D2：筛选报告（漏斗、逐楼/逐面拒绝理由、软警告计数）写入场景目录 screening.json。
    from lowair.roofs.service import build_screening_report

    screening = build_screening_report(
        roof_faces,
        buildings,
        request.route_config,
        sites=sites,
        candidates=candidates,
    )
    funnel = dict(screening.get("funnel") or {})
    screening_summary = {
        "funnel": funnel,
        "rejected_face_count": len(screening.get("rejected_faces") or []),
        "rejected_building_count": len(screening.get("rejected_buildings") or []),
        "reason_counts": dict(screening.get("reason_counts") or {}),
        "soft_warning_counts": dict(screening.get("soft_warning_counts") or {}),
    }

    candidate_rows = _model_list(candidates, "candidates")
    receiver_rows = _model_list(receivers, "receivers")
    cell_rows = _model_list(matched_cells, "matched_cells")

    candidate_set_hash = stable_hash(candidate_rows)
    receiver_map_hash = stable_hash(receiver_rows, [row.get("cell_id") for row in cell_rows])
    config_hash = stable_hash(
        bundle.bundle_hash,
        candidate_set_hash,
        receiver_map_hash,
        request.route_config,
        request.aircraft_config,
        request.goods_config,
        request.weather_snapshot,
        request.siting_config,
        request.simulation_config,
        request.seed,
        request.sla_s,
    )

    scenario_id = new_id("scn")
    created_at = utc_now()
    scenario = Scenario(
        scenario_id=scenario_id,
        case_hash=bundle.bundle_hash,
        candidate_set_hash=candidate_set_hash,
        receiver_map_hash=receiver_map_hash,
        route_config=request.route_config,
        aircraft_config=request.aircraft_config,
        goods_config=request.goods_config,
        weather_snapshot=request.weather_snapshot,
        siting_config=request.siting_config,
        simulation_config=request.simulation_config,
        seed=request.seed,
        config_hash=config_hash,
        planning_sla_s=request.sla_s,
        receiver_facility_assumption=RECEIVER_FACILITY_ASSUMPTION,
    )

    directory = paths.scenario_dir(scenario_id, create=True)
    jsonio.write_json_exclusive(directory / "scenario.json", scenario)
    jsonio.write_json_exclusive(directory / "candidates.json", candidate_rows)
    jsonio.write_json_exclusive(directory / "receivers.json", receiver_rows)
    jsonio.write_json_exclusive(directory / "cells.json", cell_rows)
    jsonio.write_json_exclusive(directory / "screening.json", screening)
    jsonio.write_json_exclusive(
        directory / "extras.json",
        {
            "case_id": request.case_id,
            "created_at": created_at,
            "candidate_count": len(candidate_rows),
            "receiver_count": len(receiver_rows),
            "matched_cell_count": len(cell_rows),
            "screen_site_count": len(_model_list(sites, "sites")),
            "roof_face_count": len(_model_list(roof_faces, "roof_faces")),
            "planning_sla_s": request.sla_s,
            "receiver_facility_assumption": RECEIVER_FACILITY_ASSUMPTION,
            "screening_summary": screening_summary,
            "screening_file": "screening.json",
        },
    )
    extras = jsonio.read_json(directory / "extras.json")
    repo.create_scenario(
        scenario_id=scenario_id,
        case_id=request.case_id,
        config_hash=config_hash,
        snapshot=scenario,
        extras=extras,
        created_at=created_at,
    )
    return {
        "scenario_id": scenario_id,
        "case_id": request.case_id,
        "config_hash": config_hash,
        "created_at": created_at,
        "candidate_count": len(candidate_rows),
        "receiver_count": len(receiver_rows),
    }


__all__ = ["create_scenario"]
