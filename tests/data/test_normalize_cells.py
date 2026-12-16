"""需求网格标准化测试：面积裁剪、特殊代码、缺格、年份核验、面积守恒。"""

from __future__ import annotations

import pytest

from lowair.normalize.cells import (
    UNKNOWN_NO_DATA,
    normalize_cells,
    normalize_cells_detailed,
)
from lowair.schemas.common import ErrorCode, LowairError
from lowair.sources import cbs as cbs_source

from .conftest import BBOX_RD, make_cbs_collection, make_cbs_feature

CELL = 100.0


def test_cached_sample_cell_counts(cached_collection):
    result = normalize_cells_detailed(cached_collection, BBOX_RD, expected_year=2024)

    assert result.returned_cell_count == 31
    assert result.grid_cell_count == 30
    assert len(result.cells) == 30
    assert result.no_data_cell_count == 1
    assert result.unknown_population_count == 1
    assert result.unknown_housing_count == 1
    assert result.special_code_cell_count == 1
    assert result.used_cell_count == 29


def test_missing_grid_cell_becomes_an_explicit_unknown_cell(cached_collection):
    result = normalize_cells_detailed(cached_collection, BBOX_RD, expected_year=2024)
    unknown = [cell for cell in result.cells if UNKNOWN_NO_DATA in cell.unknown_fields]

    assert len(unknown) == 1
    cell = unknown[0]
    assert cell.cell_id == "E0842N4470"
    assert cell.population_count is None
    assert cell.housing_count is None
    assert cell.demand_weight == 0.0
    assert cell.unknown_fields == ["no_data"]


def test_clip_fractions_conserve_area(cached_collection):
    result = normalize_cells_detailed(cached_collection, BBOX_RD, expected_year=2024)
    # 投影后的源网格与理想 100 m 网格有亚毫米级偏移，按相对容差校验守恒
    assert result.area_conservation_error_m2 < result.bbox_area_m2 * 1e-6
    assert result.bbox_area_m2 == pytest.approx(250000.0)


def test_boundary_cells_are_area_clipped_not_centre_filtered(cached_collection):
    result = normalize_cells_detailed(cached_collection, BBOX_RD, expected_year=2024)
    by_id = {cell.cell_id: cell for cell in result.cells}

    # 南侧半格（bbox 下边界 446750 落在 446700–446800 之间）
    assert by_id["E0840N4467"].clip_fraction == pytest.approx(0.5, abs=1e-3)
    # 北侧半格
    assert by_id["E0840N4472"].clip_fraction == pytest.approx(0.5, abs=1e-3)
    # 中间整格
    assert by_id["E0841N4470"].clip_fraction == pytest.approx(1.0, abs=1e-3)
    assert by_id["E0841N4470"].demand_weight == pytest.approx(225.0, abs=1e-3)


def test_total_demand_weight_uses_clip_fractions(cached_collection):
    result = normalize_cells_detailed(cached_collection, BBOX_RD, expected_year=2024)
    manual = sum(
        cell.population_count * cell.clip_fraction for cell in result.cells if cell.population_count is not None
    )
    assert result.total_demand_weight == pytest.approx(manual, rel=1e-9)


def test_negative_special_codes_stay_unknown():
    features = [
        make_cbs_feature("E0840N4468", population=-99995, housing=-99997),
        make_cbs_feature("E0841N4468", population=120, housing=60),
    ]
    collection = make_cbs_collection(features)
    result = normalize_cells_detailed(collection, [84000.0, 446800.0, 84200.0, 446900.0], expected_year=2024)
    by_id = {cell.cell_id: cell for cell in result.cells}

    special = by_id["E0840N4468"]
    assert special.population_count is None
    assert special.housing_count is None
    assert special.demand_weight == 0.0
    assert "aantal_inwoners=-99995" in special.unknown_fields
    assert "aantal_woningen=-99997" in special.unknown_fields
    assert result.unknown_population_count == 1
    assert result.special_code_cell_count == 1

    known = by_id["E0841N4468"]
    assert known.population_count == 120.0
    assert known.unknown_fields == []


def test_zero_population_is_not_unknown():
    features = [make_cbs_feature("E0840N4468", population=0, housing=0)]
    collection = make_cbs_collection(features)
    result = normalize_cells_detailed(collection, [84000.0, 446800.0, 84100.0, 446900.0], expected_year=2024)
    cell = result.cells[0]

    assert cell.population_count == 0.0
    assert cell.unknown_fields == []
    assert cell.demand_weight == 0.0


def test_grid_cells_without_data_are_created_for_a_sparse_response():
    features = [make_cbs_feature("E0840N4468", population=100, housing=50)]
    collection = make_cbs_collection(features)
    result = normalize_cells_detailed(collection, [84000.0, 446800.0, 84200.0, 447000.0], expected_year=2024)

    assert result.grid_cell_count == 4
    assert len(result.cells) == 4
    assert result.no_data_cell_count == 3
    unknown = [cell for cell in result.cells if cell.unknown_fields]
    assert len(unknown) == 3
    for cell in unknown:
        assert cell.unknown_fields == ["no_data"]
        assert cell.population_count is None
        assert cell.demand_weight == 0.0
    assert result.area_conservation_error_m2 < result.bbox_area_m2 * 1e-6


def test_wrong_year_is_rejected():
    features = [make_cbs_feature("E0840N4468", population=100, year=2023)]
    collection = make_cbs_collection(features)
    with pytest.raises(LowairError) as error:
        normalize_cells_detailed(collection, [84000.0, 446800.0, 84100.0, 446900.0], expected_year=2024)
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    assert error.value.details["year"] == 2023


def test_missing_year_is_partial_data():
    features = [make_cbs_feature("E0840N4468", population=100, year=None)]
    collection = make_cbs_collection(features)
    with pytest.raises(LowairError) as error:
        normalize_cells_detailed(collection, [84000.0, 446800.0, 84100.0, 446900.0], expected_year=2024)
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_duplicate_cells_are_reported():
    features = [
        make_cbs_feature("E0840N4468", population=100),
        make_cbs_feature("E0840N4468", population=999),
    ]
    collection = make_cbs_collection(features)
    result = normalize_cells_detailed(collection, [84000.0, 446800.0, 84100.0, 446900.0], expected_year=2024)

    assert result.duplicate_cell_count == 1
    assert len(result.cells) == 1
    assert any("返回 2 条要素" in warning for warning in result.warnings)


def test_cells_are_sorted_and_typed(cached_collection):
    cells = normalize_cells(cached_collection, BBOX_RD, expected_year=2024)
    ids = [cell.cell_id for cell in cells]
    assert ids == sorted(ids)
    for cell in cells:
        assert cell.year == 2024
        assert cell.polygon_rd.type in ("Polygon", "MultiPolygon")
        assert 0.0 < cell.clip_fraction <= 1.0
        assert cell.demand_weight >= 0.0


def test_cell_id_round_trip():
    assert cbs_source.parse_cell_id("E0840N4467") == (84000.0, 446700.0)
    assert cbs_source.grid_cell_id(84000.0, 446700.0) == "E0840N4467"
    assert cbs_source.grid_cell_id(84500.0, 447200.0) == "E0845N4472"


def test_non_numeric_population_is_unknown():
    features = [make_cbs_feature("E0840N4468", population="-99997")]
    collection = make_cbs_collection(features)
    result = normalize_cells_detailed(collection, [84000.0, 446800.0, 84100.0, 446900.0], expected_year=2024)
    cell = result.cells[0]
    assert cell.population_count is None
    assert "aantal_inwoners=-99997" in cell.unknown_fields
