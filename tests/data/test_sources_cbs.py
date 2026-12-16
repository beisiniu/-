"""CBS 来源适配器测试：投影、编号解析、特殊代码、主机白名单。"""

from __future__ import annotations

import pytest

from lowair.schemas.common import ErrorCode, LowairError
from lowair.sources import cbs as cbs_source

from .conftest import BBOX_RD, make_cbs_collection, make_cbs_feature, rd_cell_lonlat


def test_cached_collection_is_projected_to_rd(cached_collection):
    assert len(cached_collection.cells) == 31
    assert cached_collection.timestamp_utc == "2026-12-14T08:23:39Z"
    for cell in cached_collection.cells:
        minx, miny, maxx, maxy = cell.geometry_rd.bounds
        origin_x, origin_y = cell.grid_origin_rd
        assert minx == pytest.approx(origin_x, abs=0.05)
        assert miny == pytest.approx(origin_y, abs=0.05)
        assert maxx == pytest.approx(origin_x + 100.0, abs=0.05)
        assert maxy == pytest.approx(origin_y + 100.0, abs=0.05)
        assert cell.area_m2 == pytest.approx(10000.0, rel=1e-6)


def test_cell_ids_match_the_projected_origin(cached_collection):
    for cell in cached_collection.cells:
        assert cbs_source.grid_cell_id(*cell.grid_origin_rd) == cell.cell_id


def test_special_code_detection():
    assert cbs_source.is_special_code(-99995)
    assert cbs_source.is_special_code(-99997)
    assert cbs_source.is_special_code("-99997")
    assert not cbs_source.is_special_code(0)
    assert not cbs_source.is_special_code(120)
    assert not cbs_source.is_special_code(None)
    assert not cbs_source.is_special_code(True)


def test_projection_rejects_coordinates_that_are_not_lonlat():
    with pytest.raises(LowairError) as error:
        cbs_source.project_geometry({"type": "Point", "coordinates": [84000.0, 446800.0]})
    assert error.value.code == ErrorCode.CRS_MISMATCH


def test_collection_rejects_unknown_cell_id():
    feature = make_cbs_feature("E0840N4468")
    feature["properties"]["crs28992res100m"] = "X123"
    with pytest.raises(LowairError) as error:
        make_cbs_collection([feature])
    assert error.value.code == ErrorCode.VALIDATION_ERROR


def test_collection_rejects_cell_id_that_disagrees_with_geometry():
    feature = make_cbs_feature("E0840N4468", geometry=rd_cell_lonlat(84100.0, 446800.0))
    with pytest.raises(LowairError) as error:
        make_cbs_collection([feature])
    assert error.value.code == ErrorCode.CRS_MISMATCH


def test_collection_requires_features():
    with pytest.raises(LowairError) as error:
        cbs_source.collection_from_data({"type": "FeatureCollection"})
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_host_allowlist():
    cbs_source.assert_allowed_host("https://api.pdok.nl/cbs/vierkantstatistieken100m/ogc/v1")
    with pytest.raises(LowairError) as error:
        cbs_source.assert_allowed_host("https://evil.example.com/collections/vierkant100/items")
    assert error.value.code == ErrorCode.VALIDATION_ERROR


def test_lonlat_bbox_covers_the_rd_bbox_corners():
    min_lon, min_lat, max_lon, max_lat = cbs_source.lonlat_bbox(BBOX_RD)
    from pyproj import Transformer

    transformer = Transformer.from_crs("EPSG:28992", "EPSG:4326", always_xy=True)
    for x, y in ((84000.0, 446750.0), (84500.0, 447250.0), (84000.0, 447250.0), (84500.0, 446750.0)):
        lon, lat = transformer.transform(x, y)
        assert min_lon - 1e-9 <= lon <= max_lon + 1e-9
        assert min_lat - 1e-9 <= lat <= max_lat + 1e-9


def test_items_url_contains_year_interval_and_no_credentials():
    url = cbs_source.build_items_url(BBOX_RD, year=2024)
    assert url.startswith("https://api.pdok.nl/cbs/vierkantstatistieken100m/ogc/v1/collections/vierkant100/items?f=json")
    assert "datetime=2024-01-01T00:00:00Z/2024-12-31T23:59:59Z" in url
    assert "key=" not in url and "token" not in url
