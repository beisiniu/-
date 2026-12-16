"""回归：通过 API/作业路径构造网络时，返回的 cells 必须带上场景冻结的接收映射。

背景：路由旧实现只把 matched_cells 当兜底、却原样返回 receiver_id=None 的 cells，
导致下游选址把未覆盖原因误报为 NO_RECEIVER（见协调审计 2026-12-14）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CASE_ID = "delft_500m_v1"


def test_routing_backfills_receiver_id_from_receivers():
    bundle_dir = ROOT / "data" / "case_bundles" / CASE_ID
    if not (bundle_dir / "manifest.json").is_file():
        pytest.skip("delft_500m_v1 bundle not prepared")

    from lowair.case_bundles import service as cb
    from lowair.presets import (
        AIRCRAFT_TEMPLATES,
        DEFAULT_ROUTE_CONFIG,
        GOODS_TEMPLATES,
        RECEIVER_MAX_DISTANCE_M,
        SLA_S,
    )
    from lowair.receivers.service import match_receivers
    from lowair.roofs.service import extract_roof_faces, screen_sites, stratify_candidates
    from lowair.routing.service import build_network

    bundle = cb.load_bundle(CASE_ID)
    buildings = cb.load_buildings(CASE_ID)
    raw_cells = cb.load_cells(CASE_ID)
    assert all(cell.receiver_id is None for cell in raw_cells)

    faces = extract_roof_faces(cb.raw_cityjson_paths(CASE_ID), buildings)
    sites = screen_sites(faces, buildings, DEFAULT_ROUTE_CONFIG)
    passed = [s for s in sites if s.geometry_screen_status.value == "passed"]
    candidates = stratify_candidates(passed, 12, [])
    receivers, matched_cells = match_receivers(
        raw_cells,
        faces,
        RECEIVER_MAX_DISTANCE_M,
        buildings=buildings,
        route_config=DEFAULT_ROUTE_CONFIG,
    )
    assert receivers and matched_cells

    # 模拟 API 作业层修复前的输入：原始 cells 不带 receiver_id
    network = build_network(
        scenario_id="contract-receiver-backfill",
        case_id=CASE_ID,
        bbox_rd=list(bundle.bbox_rd or []),
        buildings=buildings,
        cells=raw_cells,
        candidates=candidates,
        receivers=receivers,
        route_config=DEFAULT_ROUTE_CONFIG,
        aircraft_config=AIRCRAFT_TEMPLATES["teaching_quad_2kg"],
        weather=cb.load_weather(CASE_ID),
        goods_mass_kg=GOODS_TEMPLATES["parcel_small"].mass_kg_assumed,
        sla_s=SLA_S,
    )

    expected = {cell_id: r.receiver_id for r in receivers for cell_id in r.matched_cells}
    by_cell = {cell.cell_id: cell for cell in network.cells}
    for cell_id, receiver_id in expected.items():
        assert by_cell[cell_id].receiver_id == receiver_id
    assert sum(1 for cell in network.cells if cell.receiver_id is None) == 0
