"""研究 bbox / 获取 bbox 区分、障碍资料覆盖校验与案例包路径归属回归。"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from lowair.case_bundles import service
from lowair.case_bundles.builder import DELFT_500M, build_bundle
from lowair.schemas.common import ErrorCode, LowairError

from .conftest import make_cbs_feature

FETCH_500M_URL = "https://api.3dbag.nl/collections/pand/items?bbox=83970,446720,84530,447280&limit=1000"
RESEARCH_500M_URL = "https://api.3dbag.nl/collections/pand/items?bbox=84000,446750,84500,447250&limit=1000"


def _coverage_spec():
    return replace(DELFT_500M, cityjson_files=("delft_500m_buildings.json",))


def _write_coverage_cache(
    cache: Path,
    evidence_dir: Path,
    *,
    footprint: list[list[float]],
    self_url: str,
) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    page = {
        "type": "FeatureCollection",
        "metadata": {"transform": {"scale": [1.0, 1.0, 1.0], "translate": [0.0, 0.0, 0.0]}},
        "features": [
            {
                "id": "COV-F1",
                "type": "Feature",
                "vertices": [[x, y, 0.0] for x, y in footprint],
                "CityObjects": {
                    "NL.IMBAG.Pand.COVER-1": {
                        "type": "Building",
                        "attributes": {"b3_h_dak_max": 10.0, "b3_h_maaiveld": 0.5, "b3_pw_datum": 2024},
                        "geometry": [{"lod": "0", "type": "MultiSurface", "boundaries": [[[0, 1, 2, 3]]]}],
                    }
                },
            }
        ],
        "links": [{"rel": "self", "href": self_url}],
        "numberMatched": 1,
        "numberReturned": 1,
    }
    (cache / "delft_500m_buildings.json").write_text(json.dumps(page, ensure_ascii=False), encoding="utf-8")
    population = {
        "type": "FeatureCollection",
        "timeStamp": "2026-12-14T08:23:39Z",
        "features": [make_cbs_feature("E0840N4467", population=10, housing=5)],
        "numberReturned": 1,
    }
    (cache / DELFT_500M.population_file).write_text(json.dumps(population, ensure_ascii=False), encoding="utf-8")
    shutil.copyfile(evidence_dir / DELFT_500M.weather_file, cache / DELFT_500M.weather_file)
    return cache


def test_spec_distinguishes_research_and_fetch_bbox():
    assert DELFT_500M.research_bbox_rd == (84000.0, 446750.0, 84500.0, 447250.0)
    assert DELFT_500M.fetch_bbox_rd == (83970.0, 446720.0, 84530.0, 447280.0)
    assert DELFT_500M.margin_m == 30.0
    assert DELFT_500M.cityjson_start_url == FETCH_500M_URL
    assert "bbox=84000,446750,84500,447250" not in DELFT_500M.cityjson_start_url


def test_obstacle_coverage_complete_is_recorded_without_margin_warning(tmp_path: Path, evidence_dir: Path):
    cache = _write_coverage_cache(
        tmp_path / "cache_full",
        evidence_dir,
        footprint=[[83970.0, 446720.0], [84530.0, 446720.0], [84530.0, 447280.0], [83970.0, 447280.0]],
        self_url=FETCH_500M_URL,
    )
    bundle_dir = build_bundle(
        _coverage_spec(), case_id="delft_500m_v1", version=1, cache_dir=cache, bundle_root=tmp_path / "out_full"
    )
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    quality = json.loads((bundle_dir / "quality.json").read_text(encoding="utf-8"))
    assert manifest["bbox_rd"] == [84000.0, 446750.0, 84500.0, 447250.0]
    assert manifest["research_bbox_rd"] == manifest["bbox_rd"]
    assert manifest["fetch_bbox_rd"] == [83970.0, 446720.0, 84530.0, 447280.0]
    assert manifest["processing"]["fetch_bbox_rd"] == [83970.0, 446720.0, 84530.0, 447280.0]
    coverage = manifest["bbox_coverage"]
    assert coverage["status"] == "complete"
    assert coverage["research_bbox_covered"] is True
    assert coverage["fetch_bbox_covered"] is True
    assert coverage["declared_fetch_bbox_rd"] == [83970.0, 446720.0, 84530.0, 447280.0]
    assert coverage["warnings"] == []
    assert quality["bbox_coverage"]["status"] == "complete"
    assert not any("未覆盖" in warning for warning in quality["warnings"])


def test_obstacle_coverage_insufficient_is_recorded_in_quality_and_warnings(tmp_path: Path, evidence_dir: Path):
    cache = _write_coverage_cache(
        tmp_path / "cache_partial",
        evidence_dir,
        footprint=[[84000.0, 446750.0], [84400.0, 446750.0], [84400.0, 447000.0], [84000.0, 447000.0]],
        self_url=RESEARCH_500M_URL,
    )
    bundle_dir = build_bundle(
        _coverage_spec(), case_id="delft_500m_v1", version=1, cache_dir=cache, bundle_root=tmp_path / "out_partial"
    )
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    quality = json.loads((bundle_dir / "quality.json").read_text(encoding="utf-8"))
    coverage = manifest["bbox_coverage"]
    assert coverage["status"] == "incomplete"
    assert coverage["research_bbox_covered"] is False
    assert coverage["fetch_bbox_covered"] is False
    assert any("未覆盖研究 bbox" in warning for warning in coverage["warnings"])
    assert any("获取 bbox" in warning and "margin" in warning for warning in coverage["warnings"])
    assert quality["bbox_coverage"]["status"] == "incomplete"
    assert any("未覆盖研究 bbox" in warning for warning in quality["warnings"])
    assert any("未覆盖研究 bbox" in warning for warning in quality["summary"]["warnings"])


def test_real_cached_500m_bundle_reports_margin_coverage_status(built_bundle):
    root, case_id = built_bundle
    quality = json.loads((root / case_id / "quality.json").read_text(encoding="utf-8"))
    coverage = quality["bbox_coverage"]
    assert coverage["research_bbox_rd"] == [84000.0, 446750.0, 84500.0, 447250.0]
    assert coverage["fetch_bbox_rd"] == [83970.0, 446720.0, 84530.0, 447280.0]
    assert coverage["status"] in {"complete", "margin_incomplete"}
    assert any("margin" in warning for warning in quality["warnings"])


def test_case_id_and_manifest_paths_are_contained(tmp_path: Path):
    root = tmp_path / "bundles"
    good = root / "delft_500m_v1"
    (good / "normalized").mkdir(parents=True)
    (good / "raw").mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    manifest = {
        "case_type": "delft_urban",
        "bundle_hash": "a" * 64,
        "capabilities": ["urban_routing"],
        "layers": {
            "buildings": {"path": "../outside.json"},
            "demand_cells": {"path": str(outside)},
            "weather": {"path": "normalized/weather.json"},
        },
        "raw_files": [{"role": "cityjson_page", "page_index": 0, "raw_path": "../../outside.json"}],
    }
    (good / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    for bad_case_id in ("../outside", "C:\\Windows", "/etc/passwd", "a/b", "..", "a..b", "bad id"):
        with pytest.raises(LowairError) as error:
            service.load_bundle(bad_case_id, root=root)
        assert error.value.code in {ErrorCode.VALIDATION_ERROR, ErrorCode.NOT_FOUND}
        assert str(tmp_path) not in json.dumps(error.value.details, ensure_ascii=False)

    for loader in (service.load_buildings, service.load_cells):
        with pytest.raises(LowairError) as error:
            loader("delft_500m_v1", root=root)
        assert error.value.code == ErrorCode.VALIDATION_ERROR
        assert str(tmp_path) not in json.dumps(error.value.details, ensure_ascii=False)

    with pytest.raises(LowairError) as error:
        service.raw_cityjson_paths("delft_500m_v1", root=root)
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    assert str(tmp_path) not in json.dumps(error.value.details, ensure_ascii=False)


def test_symlinked_case_bundle_outside_root_is_rejected(tmp_path: Path):
    root = tmp_path / "bundles"
    root.mkdir()
    outside = tmp_path / "outside_bundle"
    outside.mkdir()
    (outside / "manifest.json").write_text(
        json.dumps({"case_type": "delft_urban", "bundle_hash": "a" * 64}), encoding="utf-8"
    )
    link = root / "delft_500m_v1"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink not available on this platform")
    with pytest.raises(LowairError) as error:
        service.load_bundle("delft_500m_v1", root=root)
    assert error.value.code == ErrorCode.NOT_FOUND
    assert str(tmp_path) not in json.dumps(error.value.details, ensure_ascii=False)
