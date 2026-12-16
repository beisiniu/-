#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 evidence/ 下的真实研究中间产物转换成 frontend/src/mocks/fixtures/ 的小体积显示夹具。

重要约定：
- 本脚本只读 evidence/，只写 frontend/src/mocks/fixtures/。
- 建筑轮廓做 Douglas-Peucker 简化，仅用于渲染显示，**不得用于安全/障碍检查**。
- 人口网格几何用 evidence/_probe_deps 里的 PyProj 从 WGS84 转 RD New (EPSG:28992)，
  与研究探针口径一致；网格本身与 RD 100 m 网格对齐。
- 不生成任何“结果”：选址/路径/仿真结果不在这里生成，见 src/mocks/*.ts。

用法（仓库根目录）：
    python frontend/scripts/generate_fixtures.py
依赖：系统 python3 + evidence/_probe_deps/pyproj（研究探针已验证的 3.8.0）。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "evidence"
OUT = ROOT / "frontend" / "src" / "mocks" / "fixtures"

sys.path.insert(0, str(EVIDENCE / "_probe_deps"))
from pyproj import Transformer  # noqa: E402

BBOX = [84000.0, 446750.0, 84500.0, 447250.0]  # delft_chain_result.json bbox_rd_m
SIMPLIFY_TOLERANCE_M = 0.30
ROUND_M = 2  # RD 米保留 2 位小数（1 cm），仅显示


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- 建筑


def dp_simplify(points: list[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """Douglas-Peucker；points 不含闭合重复点。"""
    if len(points) < 3:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        ax, ay = points[a]
        bx, by = points[b]
        dx, dy = bx - ax, by - ay
        norm = (dx * dx + dy * dy) ** 0.5
        best_d, best_i = -1.0, -1
        for i in range(a + 1, b):
            px, py = points[i]
            if norm == 0:
                d = ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
            else:
                d = abs(dy * px - dx * py + bx * ay - by * ax) / norm
            if d > best_d:
                best_d, best_i = d, i
        if best_d > tol and best_i > 0:
            keep[best_i] = True
            stack.append((a, best_i))
            stack.append((best_i, b))
    return [p for p, k in zip(points, keep) if k]


def build_buildings() -> dict:
    src = EVIDENCE / "delft_buildings_rd.geojson"
    data = json.loads(src.read_text(encoding="utf-8"))
    ids, ground, roof, year, rings = [], [], [], [], []
    dropped_points = 0
    for feat in data["features"]:
        props = feat["properties"]
        ring = feat["geometry"]["coordinates"][0]
        pts = [(float(x), float(y)) for x, y in ring]
        if pts[0] == pts[-1]:
            pts = pts[:-1]
        simplified = dp_simplify(pts, SIMPLIFY_TOLERANCE_M)
        if len(simplified) < 3:
            simplified = pts
        dropped_points += len(pts) - len(simplified)
        closed = simplified + [simplified[0]]
        ids.append(props["id"])
        ground.append(round(float(props["ground_nap_m"]), 3))
        roof.append(round(float(props["roof_nap_m"]), 3))
        year.append(int(props["source_year"]))
        rings.append([[round(x, ROUND_M), round(y, ROUND_M)] for x, y in closed])
    return {
        "_note": (
            "DISPLAY-ONLY 简化轮廓：来自 evidence/delft_buildings_rd.geojson（研究中间产物，RD 米）。"
            "仅用于前端渲染，禁止用于障碍/安全检查；正式几何由后端案例包提供。"
        ),
        "source_file": "evidence/delft_buildings_rd.geojson",
        "source_sha256": sha256_of(src),
        "crs": "EPSG:28992",
        "simplify_tolerance_m": SIMPLIFY_TOLERANCE_M,
        "coordinate_round_m": ROUND_M,
        "building_count": len(ids),
        "removed_vertices": dropped_points,
        "ids": ids,
        "ground_nap_m": ground,
        "roof_max_nap_m": roof,
        "source_year": year,
        "rings": rings,
    }


# --------------------------------------------------------------------------- 人口网格


def ring_area(ring: list[tuple[float, float]]) -> float:
    s = 0.0
    for i in range(len(ring) - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def build_cells() -> dict:
    src = EVIDENCE / "delft_500m_population.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:28992", always_xy=True)
    cells = []
    seen: set[str] = set()
    per_cell_missing: list[set[str]] = []
    for feat in data["features"]:
        geom = feat["geometry"]
        polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
        ring = polys[0][0]
        pts = [transformer.transform(float(x), float(y)) for x, y in ring]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        cx = (min(xs) + max(xs)) / 2.0
        cy = (min(ys) + max(ys)) / 2.0
        # 代表点（格中心）落在 bbox 半开区间 [min, max) 内 —— 与研究探针得到的 24 格一致
        if not (BBOX[0] <= cx < BBOX[2] and BBOX[1] <= cy < BBOX[3]):
            continue
        minx = round(min(xs) / 100.0) * 100.0
        miny = round(min(ys) / 100.0) * 100.0
        cell_id = f"cell-rd-{int(minx)}-{int(miny)}"
        if cell_id in seen:
            continue
        seen.add(cell_id)
        props = feat["properties"]
        population = props.get("aantal_inwoners")
        housing = props.get("aantal_woningen")
        unknown_fields = []
        if population is None or population < 0:
            unknown_fields.append("population_count")
        if housing is None or housing < 0:
            unknown_fields.append("housing_count")
        cbs_unknown = sorted(
            k for k, v in props.items() if isinstance(v, (int, float)) and v in (-99997, -99995, -99996, -99990)
        )
        per_cell_missing.append(set(cbs_unknown))
        polygon = [
            [minx, miny],
            [minx + 100.0, miny],
            [minx + 100.0, miny + 100.0],
            [minx, miny + 100.0],
            [minx, miny],
        ]
        inter_w = max(0.0, min(minx + 100.0, BBOX[2]) - max(minx, BBOX[0]))
        inter_h = max(0.0, min(miny + 100.0, BBOX[3]) - max(miny, BBOX[1]))
        clip_fraction = round((inter_w * inter_h) / 10000.0, 4)
        cells.append(
            {
                "cell_id": cell_id,
                "polygon_rd": {"type": "Polygon", "coordinates": [polygon]},
                "year": 2024,
                "population_count": None if "population_count" in unknown_fields else float(population),
                "housing_count": None if "housing_count" in unknown_fields else float(housing),
                "unknown_fields": unknown_fields,
                "clip_fraction": clip_fraction,
                # 权重口径见 src/mocks/index.ts 与 src/mocks/derive.ts：mock 沿用研究探针的“人口代理”权重（未按裁剪面积修正），
                # 以便与 evidence/delft_chain_result.json 的 3245/3515 保持同口径；后端正式口径以 DemandCell.demand_weight 为准。
                "demand_weight": 0.0 if "population_count" in unknown_fields else float(population),
                "receiver_id": None,
                "_aux": {"cbs_missing_code_field_count": len(cbs_unknown)},
            }
        )
    # 源数据缺格：按研究探针口径（格代表点落在 bbox 内）枚举 RD 100 m 网格，
    # bbox 内应有 5x5=25 格，源文件缺 1 格 -> 按 unknown 处理（不补 0、不删格）
    missing = []
    gx_min = int(round(BBOX[0] / 100.0)) * 100
    gy_min = int(round(BBOX[1] / 100.0)) * 100
    for gx in range(gx_min, int(BBOX[2]), 100):
        for gy in range(gy_min, int(BBOX[3]), 100):
            cx = gx + 50.0
            cy = gy + 50.0
            if not (BBOX[0] <= cx < BBOX[2] and BBOX[1] <= cy < BBOX[3]):
                continue
            cell_id = f"cell-rd-{int(gx)}-{int(gy)}"
            if cell_id in seen:
                continue
            missing.append(cell_id)
            minx, miny = float(gx), float(gy)
            polygon = [
                [minx, miny],
                [minx + 100.0, miny],
                [minx + 100.0, miny + 100.0],
                [minx, miny + 100.0],
                [minx, miny],
            ]
            inter_w = max(0.0, min(minx + 100.0, BBOX[2]) - max(minx, BBOX[0]))
            inter_h = max(0.0, min(miny + 100.0, BBOX[3]) - max(miny, BBOX[1]))
            cells.append(
                {
                    "cell_id": cell_id,
                    "polygon_rd": {"type": "Polygon", "coordinates": [polygon]},
                    "year": 2024,
                    "population_count": None,
                    "housing_count": None,
                    "unknown_fields": ["population_count", "housing_count"],
                    "clip_fraction": round((inter_w * inter_h) / 10000.0, 4),
                    "demand_weight": 0.0,
                    "receiver_id": None,
                    "_aux": {
                        "cbs_missing_code_field_count": 0,
                        "source_gap": "本次取回的 CBS 文件中没有这一格（源数据缺口），未补 0、未删除",
                    },
                }
            )
    cells.sort(key=lambda c: c["cell_id"])
    always_missing = sorted(set.intersection(*per_cell_missing)) if per_cell_missing else []
    ever_missing = sorted(set.union(*per_cell_missing)) if per_cell_missing else []
    return {
        "_note": (
            "CBS vierkant100 (2024) 100 m 人口网格，几何由 WGS84 经 PyProj 转 RD New；"
            "人口为源网格计数（人/源网格），不是订单。unknown 格保留为 null，不填 0。"
        ),
        "source_file": "evidence/delft_500m_population.json",
        "source_sha256": sha256_of(src),
        "crs": "EPSG:28992",
        "population_year": 2024,
        "bbox_rd": BBOX,
        "cell_count": len(cells),
        "source_gap_cell_ids": missing,
        "cbs_fields_always_coded_missing": always_missing,
        "cbs_fields_ever_coded_missing": ever_missing,
        "cells": cells,
    }


# --------------------------------------------------------------------------- 探针结果


def build_probe() -> dict:
    src = EVIDENCE / "delft_chain_result.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    return {
        "_note": "研究可行性探针实测结果（不是生产结果，也不是放飞许可）。原样裁剪自 evidence/delft_chain_result.json。",
        "source_file": "evidence/delft_chain_result.json",
        "source_sha256": sha256_of(src),
        "checked_on": data["checked_on"],
        "scope": data["scope"],
        "bbox_rd_m": data["bbox_rd_m"],
        "area_km2": data["area_km2"],
        "pages_downloaded": data["pages_downloaded"],
        "api_initial_numberMatched": data["api_initial_numberMatched"],
        "city_objects_in_pages": data["city_objects_in_pages"],
        "unique_buildings": data["unique_buildings"],
        "flat_roof_geometry_candidates": data["flat_roof_geometry_candidates"],
        "population_cells": data["population_cells"],
        "population_missing_cells": data["population_missing_cells"],
        "algorithm_probe": data["algorithm_probe"],
        "runtime_seconds_including_network": data["runtime_seconds_including_network"],
        "limitations": data["limitations"],
    }


def build_path_check() -> dict:
    src = EVIDENCE / "displayed_path_geometry_check.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    data["_note"] = "仅两条已显示水平路径做过独立复核；不含竖直起终段。"
    data["source_file"] = "evidence/displayed_path_geometry_check.json"
    data["source_sha256"] = sha256_of(src)
    return data


def build_secondary_objective() -> dict:
    src = EVIDENCE / "full_coverage_secondary_objective.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    data["_note"] = "全覆盖条件下的第二阶段（服务代价）结果，条件与主探针不同，不可与 K=2 覆盖结果混排。"
    data["source_file"] = "evidence/full_coverage_secondary_objective.json"
    data["source_sha256"] = sha256_of(src)
    return data


# --------------------------------------------------------------------------- 天气


def build_weather() -> dict:
    src = EVIDENCE / "delft_weather_sample.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    return {
        "_note": "Open-Meteo 历史再分析（archive）小时值，网格点 52.00N/4.25E；不是楼顶实时风。",
        "source_file": "evidence/delft_weather_sample.json",
        "source_sha256": sha256_of(src),
        "latitude": data["latitude"],
        "longitude": data["longitude"],
        "elevation_m": data.get("elevation"),
        "hourly_units": data["hourly_units"],
        "hourly": data["hourly"],
    }


# --------------------------------------------------------------------------- Amazon


def build_amazon() -> dict:
    src = EVIDENCE / "amazon_integrity_result.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    probe = json.loads((EVIDENCE / "amazon_source_probe.json").read_text(encoding="utf-8"))
    return {
        "_note": (
            "Amazon Last Mile Routing Research Challenge 13 条真实配送路线的结构校验结果。"
            "这是独立业务验证集：不是 Delft 订单，不移植坐标，不验证 Delft 三维安全。"
        ),
        "source_file": "evidence/amazon_integrity_result.json",
        "source_sha256": sha256_of(src),
        "license_id": "CC BY-NC 4.0",
        "checked_on": data["checked_on"],
        "route_count": data["route_count"],
        "id_sets_equal": data["id_sets_equal"],
        "all_matrices_complete": data["all_matrices_complete"],
        "all_sequences_complete": data["all_sequences_complete"],
        "summary": data["summary"],
        "source_files": probe["results"],
    }


# --------------------------------------------------------------------------- 来源清单


def build_sources() -> dict:
    def entry(source_id, path, url, license_id, license_url, attribution, retrieved, product_year, crs, datum, notes):
        p = EVIDENCE / path
        return {
            "source_id": source_id,
            "url": url,
            "license_id": license_id,
            "license_url": license_url,
            "attribution": attribution,
            "retrieved_utc": retrieved,
            "product_year": product_year,
            "crs": crs,
            "vertical_datum": datum,
            "sha256": sha256_of(p),
            "bytes": p.stat().st_size,
            "notes": notes,
        }

    return {
        "_note": "sha256/bytes 覆盖的是本仓库 evidence/ 下实际存在的文件（研究取回产物），不是上游全量下载。",
        "manifests": [
            entry(
                "3dbag-pand-delft-500m",
                "delft_buildings_rd.geojson",
                "https://api.3dbag.nl/collections/pand/items?bbox=84000,446750,84500,447250",
                "CC BY 4.0",
                "https://creativecommons.org/licenses/by/4.0/",
                "© 3DBAG by tudelft3d and 3DGI",
                "2026-12-14",
                2023,
                "EPSG:28992 (源 EPSG:7415, RD New + NAP)",
                "NAP",
                "17 页分页取回后逐页 transform 还原的 RD 中间产物；sha256 覆盖该中间文件。",
            ),
            entry(
                "cbs-vierkant100-2024",
                "delft_500m_population.json",
                "https://api.pdok.nl/cbs/vierkantstatistieken100m/ogc/v1/collections/vierkant100/items",
                "CC BY 4.0",
                "https://creativecommons.org/licenses/by/4.0/",
                "© CBS (Centraal Bureau voor de Statistiek) · vierkant100 · PDOK",
                "2026-12-14",
                2024,
                "EPSG:28992 (storageCrs) / CRS84 交换",
                None,
                "100 m 人口网格；负值缺失码保留原语义，未改写为 0。",
            ),
            entry(
                "open-meteo-archive-delft",
                "delft_weather_sample.json",
                "https://archive-api.open-meteo.com/v1/archive",
                "CC BY 4.0",
                "https://creativecommons.org/licenses/by/4.0/",
                "Open-Meteo.com (historical weather API)",
                "2026-12-14",
                2024,
                "EPSG:4326",
                None,
                "历史再分析网格点小时值；不是楼顶实时风，也不是微尺度气象。",
            ),
        ],
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    payloads = {
        "delft_buildings_display.json": build_buildings(),
        "delft_demand_cells.json": build_cells(),
        "delft_probe_result.json": build_probe(),
        "delft_path_check.json": build_path_check(),
        "delft_secondary_objective.json": build_secondary_objective(),
        "delft_weather.json": build_weather(),
        "amazon_integrity.json": build_amazon(),
        "delft_sources.json": build_sources(),
    }
    for name, payload in payloads.items():
        target = OUT / name
        target.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"{name}: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
