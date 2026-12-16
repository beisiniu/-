"""Delft 1 km² 案例定义测试：bbox 常量、case id/family 解析、小缓存构建确定性、PARTIAL_DATA 守卫。

全部使用合成小缓存与假 opener，不触网、不读取 1km 真实下载缓存。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from lowair.case_bundles import service
from lowair.case_bundles import paths as bundle_paths
from lowair.case_bundles.builder import (
    CASE_SPECS,
    DELFT_1KM,
    DELFT_500M,
    _delft_1km_cityjson_files,
)
from lowair.schemas.api import PrepareRunRequest
from lowair.schemas.common import ErrorCode, LowairError
from lowair.schemas.objects import QualitySummary
from lowair.sources import cbs as cbs_source

from .conftest import make_cbs_feature, make_feature, make_page_data, square_building

BBOX_1KM = (84000.0, 446750.0, 85000.0, 447750.0)
START_1KM = "https://api.3dbag.nl/collections/pand/items?bbox=84000,446750,85000,447750&limit=1000"
# 获取 bbox = 研究 bbox 外扩 margin_m=30（CityJSON 首页请求使用）
FETCH_START_1KM = (
    "https://api.3dbag.nl/collections/pand/items?bbox=83970,446720,85030,447780&limit=1000"
)
NEXT_1KM = (
    "https://api.3dbag.nl/collections/pand/items"
    "?bbox=84000.0,446750.0,85000.0,447750.0&offset=101&limit=100"
)
SQUARE_VERTICES = [[0, 0, 0], [30000, 0, 0], [30000, 30000, 0], [0, 30000, 0]]
PAGE_NAMES_2 = ("delft_1km_buildings.json", "delft_1km_page_01.json")


def _tiny_spec():
    """把 1km 规格收缩成 2 页合成缓存；bbox/来源/年份/许可与真实 1km 规格完全一致。"""

    return replace(DELFT_1KM, cityjson_files=_delft_1km_cityjson_files(2))


def _page_payload(*, self_href: str, next_href: str | None, features: list[dict], number_matched: int) -> dict:
    payload = make_page_data(
        scale=[0.001, 0.001, 0.001],
        translate=[84000.0, 446800.0, 0.0],
        features=features,
        links=[{"rel": "self", "href": self_href}],
    )
    if next_href is not None:
        payload["links"].append({"rel": "next", "href": next_href})
    payload["numberMatched"] = number_matched
    return payload


def _tiny_pages() -> list[dict]:
    page1 = _page_payload(
        self_href=START_1KM,
        next_href=NEXT_1KM,
        number_matched=3,
        features=[
            make_feature(
                "T17-F1",
                vertices=SQUARE_VERTICES,
                buildings={
                    "NL.IMBAG.Pand.T17-0001": square_building(
                        attributes={"b3_h_dak_max": 12.5, "b3_h_maaiveld": 1.0, "b3_pw_datum": 2023},
                        children=["NL.IMBAG.Pand.T17-0001-0"],
                    )
                },
                parts={
                    "NL.IMBAG.Pand.T17-0001-0": {
                        "geometry": [{"lod": "2.2", "type": "Solid", "boundaries": []}],
                        "parents": ["NL.IMBAG.Pand.T17-0001"],
                    }
                },
            )
        ],
    )
    page2 = _page_payload(
        self_href=NEXT_1KM,
        next_href=None,
        number_matched=3,
        features=[
            make_feature(
                "T17-F2",
                vertices=SQUARE_VERTICES,
                buildings={
                    "NL.IMBAG.Pand.T17-0002": square_building(
                        attributes={"b3_h_dak_max": None, "b3_h_maaiveld": 1.0, "b3_pw_datum": 2023}
                    )
                },
            )
        ],
    )
    return [page1, page2]


def _tiny_population() -> dict:
    features = [
        make_cbs_feature("E0840N4468", population=110, housing=50),
        make_cbs_feature("E0841N4468", population=-99997, housing=10),
    ]
    return {
        "type": "FeatureCollection",
        "timeStamp": "2026-12-14T15:00:00Z",
        "features": features,
        "numberReturned": len(features),
    }


def _write_probe(cache: Path, entries: list[tuple[str, str]]) -> None:
    records = []
    for name, url in entries:
        body = (cache / name).read_bytes()
        records.append(
            {
                "file": name,
                "url": url,
                "retrieved_utc": "2026-12-14T15:00:00Z",
                "status": 200,
                "bytes": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        )
    (cache / "online_source_probe.json").write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")


def _write_tiny_cache(cache: Path, evidence_dir: Path, *, extra_page: bool = False) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    pages = _tiny_pages()
    for name, payload in zip(PAGE_NAMES_2, pages):
        (cache / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if extra_page:
        (cache / "delft_1km_page_02.json").write_text(json.dumps(pages[1], ensure_ascii=False), encoding="utf-8")
    (cache / "delft_1km_population.json").write_text(json.dumps(_tiny_population(), ensure_ascii=False), encoding="utf-8")
    (cache / DELFT_1KM.weather_file).write_bytes((evidence_dir / DELFT_1KM.weather_file).read_bytes())
    return cache


class _TinyOpener:
    """假 opener：URL → 原始字节；记录请求顺序，不触网。"""

    def __init__(self, routes: dict[str, bytes]) -> None:
        self.routes = routes
        self.requested: list[str] = []

    def open(self, url: str, timeout: float | None = None):
        self.requested.append(url)
        if url not in self.routes:
            raise OSError(f"unexpected url: {url}")
        body = self.routes[url]

        class _Response:
            status = 200
            headers = {"Content-Type": "application/json"}

            def read(self, amount: int | None = None) -> bytes:
                return body

            def __enter__(self):
                return self

            def __exit__(self, *exc_info) -> bool:
                return False

        return _Response()


# --- 案例定义与解析 --------------------------------------------------------


def test_delft_1km_case_definition_constants():
    assert DELFT_1KM.case_family == "delft_1km"
    assert DELFT_1KM.bbox_rd == BBOX_1KM
    minx, miny, maxx, maxy = DELFT_1KM.bbox_rd
    assert (maxx - minx) * (maxy - miny) == 1_000_000.0  # 1 km²
    # 包含 500 m 样区，且 500 m 案例定义未被改动
    assert minx <= DELFT_500M.bbox_rd[0] and DELFT_500M.bbox_rd[2] <= maxx
    assert miny <= DELFT_500M.bbox_rd[1] and DELFT_500M.bbox_rd[3] <= maxy
    assert DELFT_500M.bbox_rd == (84000.0, 446750.0, 84500.0, 447250.0)
    assert len(DELFT_500M.cityjson_files) == 17
    assert DELFT_1KM.product_year == 2024
    assert DELFT_1KM.research_bbox_rd == BBOX_1KM
    assert DELFT_1KM.fetch_bbox_rd == (83970.0, 446720.0, 85030.0, 447780.0)
    assert DELFT_1KM.cityjson_start_url == FETCH_START_1KM
    assert DELFT_1KM.weather_request_url == DELFT_500M.weather_request_url
    assert DELFT_1KM.population_file == "delft_1km_population.json"
    assert [role for role, _ in DELFT_1KM.licenses] == ["cityjson", "population", "weather"]
    assert CASE_SPECS["delft_1km"] is DELFT_1KM
    assert CASE_SPECS["delft_500m"] is DELFT_500M
    assert DELFT_1KM.cityjson_files[0] == "delft_1km_buildings.json"


def test_delft_1km_case_id_parsing_and_family_resolution():
    assert bundle_paths.split_case_id("delft_1km_v1") == ("delft_1km", 1)
    assert bundle_paths.split_case_id("delft_1km") == ("delft_1km", None)
    assert "delft_1km" in CASE_SPECS
    assert "delft_500m" in CASE_SPECS
    assert cbs_source.build_items_url(DELFT_1KM.bbox_rd, year=2024).count("bbox=4.35297,52.00458,4.36773,52.01369") == 1


def test_real_spec_rejects_truncated_tiny_cache_with_partial_data(tmp_path: Path, evidence_dir: Path):
    cache = _write_tiny_cache(tmp_path / "tiny_cache", evidence_dir)
    root = tmp_path / "bundles"
    with pytest.raises(LowairError) as error:
        service.prepare_case(
            PrepareRunRequest(client_request_id="t", case_id="delft_1km"), root=root, cache_dir=cache
        )
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert not (root / "delft_1km_v1").exists()


def test_undeclared_extra_cityjson_pages_are_rejected(tmp_path: Path, evidence_dir: Path):
    tiny = _tiny_spec()
    cache = _write_tiny_cache(tmp_path / "tiny_cache", evidence_dir, extra_page=True)
    with pytest.raises(LowairError) as error:
        from lowair.case_bundles.builder import build_bundle

        build_bundle(tiny, case_id="delft_1km_v1", version=1, cache_dir=cache, bundle_root=tmp_path / "bundles")
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert error.value.details["extra_pages"] == ["delft_1km_page_02.json"]


# --- 小缓存 prepare 确定性 -------------------------------------------------


def test_prepare_delft_1km_on_tiny_fake_cache_is_deterministic(tmp_path: Path, evidence_dir: Path, monkeypatch):
    tiny = _tiny_spec()
    monkeypatch.setitem(CASE_SPECS, "delft_1km", tiny)
    cache = _write_tiny_cache(tmp_path / "tiny_cache", evidence_dir)
    _write_probe(
        cache,
        [
            (PAGE_NAMES_2[0], START_1KM),
            (PAGE_NAMES_2[1], NEXT_1KM),
            ("delft_1km_population.json", cbs_source.build_items_url(DELFT_1KM.bbox_rd, year=2024)),
            (DELFT_1KM.weather_file, DELFT_1KM.weather_request_url),
        ],
    )
    request = PrepareRunRequest(client_request_id="t", case_id="delft_1km")

    first = service.prepare_case(request, root=tmp_path / "a", cache_dir=cache)
    second = service.prepare_case(request, root=tmp_path / "b", cache_dir=cache)

    assert first.case_id == second.case_id == "delft_1km_v1"
    assert first.bundle_hash == second.bundle_hash
    for layer in ("buildings.geojson", "demand_cells.geojson", "weather.json"):
        assert (tmp_path / "a" / "delft_1km_v1" / "normalized" / layer).read_bytes() == (
            tmp_path / "b" / "delft_1km_v1" / "normalized" / layer
        ).read_bytes()

    # 同根目录再次 prepare 直接复用冻结包，不产生新版本
    again = service.prepare_case(request, root=tmp_path / "a", cache_dir=cache)
    assert again.bundle_hash == first.bundle_hash
    assert sorted(entry.name for entry in (tmp_path / "a").iterdir() if entry.is_dir()) == ["delft_1km_v1"]
    assert service.verify_bundle("delft_1km_v1", root=tmp_path / "a") is True

    manifest = json.loads((tmp_path / "a" / "delft_1km_v1" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["case_family"] == "delft_1km"
    assert manifest["case_version"] == 1
    assert manifest["bbox_rd"] == list(BBOX_1KM)
    assert manifest["counts"]["city_objects"] == 3
    assert manifest["counts"]["building_city_objects"] == 2
    assert manifest["counts"]["building_part_city_objects"] == 1
    assert manifest["counts"]["buildings_in_bundle"] == 2
    assert manifest["counts"]["missing_height_buildings"] == 1
    assert manifest["counts"]["cells_in_bundle"] == 110  # x: 10 列 × y: 11 行 100 m 网格（bbox 下边 446750 未对齐 100 m）
    assert manifest["counts"]["cbs_cells_used"] == 2
    assert manifest["counts"]["cells_no_data"] == 108
    assert manifest["counts"]["cells_unknown_population"] == 109
    assert manifest["counts"]["total_demand_weight"] == pytest.approx(110.0)
    for entry in manifest["raw_files"]:
        assert entry["url"]
        assert entry["http_status"] == 200
        assert len(entry["sha256"]) == 64
        if entry["role"] == "cityjson_page":
            assert entry["retrieved_utc"] == "2026-12-14T15:00:00Z"
            assert entry["retrieved_utc_precision"] == "second"
            assert entry["http_status_source"] == "online_source_probe.json"
    cityjson_urls = [entry["url"] for entry in manifest["raw_files"] if entry["role"] == "cityjson_page"]
    assert cityjson_urls == [START_1KM, NEXT_1KM]
    assert manifest["provenance_files"] and manifest["provenance_files"][0]["raw_path"] == (
        "raw/provenance/online_source_probe.json"
    )

    # 缺高度建筑保留 MISSING_HEIGHT，unknown 网格保留 unknown_fields，不人工补
    buildings = service.load_buildings("delft_1km_v1", root=tmp_path / "a")
    missing = [b for b in buildings if b.building_id == "NL.IMBAG.Pand.T17-0002"][0]
    assert "MISSING_HEIGHT" in missing.quality_flags and missing.roof_max_nap_m is None
    cells = service.load_cells("delft_1km_v1", root=tmp_path / "a")
    unknown = [c for c in cells if c.cell_id == "E0841N4468"][0]
    assert unknown.unknown_fields == ["aantal_inwoners=-99997"] and unknown.demand_weight == 0.0
    no_data = [c for c in cells if c.cell_id == "E0840N4477"][0]
    assert no_data.unknown_fields == ["no_data"] and no_data.population_count is None

    summaries = service.list_cases(root=tmp_path / "a")
    assert [summary.case_id for summary in summaries] == ["delft_1km_v1"]
    assert summaries[0].quality_summary.building_count == 2
    assert isinstance(summaries[0].quality_summary, QualitySummary)


# --- 在线刷新流程（假 opener） ---------------------------------------------


def test_refresh_sources_for_delft_1km_follows_next_and_records_metadata(tmp_path: Path, evidence_dir: Path):
    pages = _tiny_pages()
    cache = _write_tiny_cache(tmp_path / "seed", evidence_dir)
    routes = {
        FETCH_START_1KM: json.dumps(pages[0], ensure_ascii=False).encode("utf-8"),
        NEXT_1KM: json.dumps(pages[1], ensure_ascii=False).encode("utf-8"),
        cbs_source.build_items_url(DELFT_1KM.bbox_rd, year=2024): (cache / "delft_1km_population.json").read_bytes(),
        DELFT_1KM.weather_request_url: (cache / DELFT_1KM.weather_file).read_bytes(),
    }
    opener = _TinyOpener(routes)
    destination = tmp_path / "online_cache"
    request = PrepareRunRequest(client_request_id="t", case_id="delft_1km", refresh=True, online=True)
    service.refresh_sources(request, destination=destination, opener=opener, time_budget_s=60.0)

    assert opener.requested == [
        FETCH_START_1KM,
        NEXT_1KM,
        cbs_source.build_items_url(DELFT_1KM.bbox_rd, year=2024),
        DELFT_1KM.weather_request_url,
    ]
    assert sorted(path.name for path in destination.iterdir()) == sorted(
        [*PAGE_NAMES_2, "delft_1km_population.json", DELFT_1KM.weather_file, "online_source_probe.json"]
    )
    probe = json.loads((destination / "online_source_probe.json").read_text(encoding="utf-8"))
    assert [record["file"] for record in probe] == [
        *PAGE_NAMES_2,
        "delft_1km_population.json",
        DELFT_1KM.weather_file,
    ]
    for record in probe:
        assert record["status"] == 200
        assert record["retrieved_utc"].endswith("Z")
        assert record["bytes"] == len((destination / record["file"]).read_bytes())
        assert len(record["sha256"]) == 64

    from lowair.case_bundles.builder import build_bundle

    bundle_dir = build_bundle(
        _tiny_spec(), case_id="delft_1km_v1", version=1, cache_dir=destination, bundle_root=tmp_path / "bundles"
    )
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    page_entries = [entry for entry in manifest["raw_files"] if entry["role"] == "cityjson_page"]
    assert page_entries[0]["url"] == START_1KM and page_entries[1]["url"] == NEXT_1KM
    assert page_entries[1]["url_source"] == "response.links[rel=self]"
    assert page_entries[0]["retrieved_utc_precision"] == "second"
    population_entry = next(entry for entry in manifest["raw_files"] if entry["role"] == "population")
    assert population_entry["url"] == cbs_source.build_items_url(DELFT_1KM.bbox_rd, year=2024)
    assert population_entry["http_status"] == 200


def test_refresh_sources_detects_repeated_pagination_url(tmp_path: Path, evidence_dir: Path):
    pages = _tiny_pages()
    pages[0]["links"] = [
        {"rel": "self", "href": FETCH_START_1KM},
        {"rel": "next", "href": FETCH_START_1KM},  # 分页环：next 指回首页
    ]
    cache = _write_tiny_cache(tmp_path / "seed", evidence_dir)
    routes = {
        FETCH_START_1KM: json.dumps(pages[0], ensure_ascii=False).encode("utf-8"),
        cbs_source.build_items_url(DELFT_1KM.bbox_rd, year=2024): (cache / "delft_1km_population.json").read_bytes(),
        DELFT_1KM.weather_request_url: (cache / DELFT_1KM.weather_file).read_bytes(),
    }
    opener = _TinyOpener(routes)
    request = PrepareRunRequest(client_request_id="t", case_id="delft_1km", refresh=True, online=True)
    with pytest.raises(LowairError) as error:
        service.refresh_sources(request, destination=tmp_path / "bad_cache", opener=opener)
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert any("repeated pagination URL" in reason for reason in error.value.details["reasons"])
    assert opener.requested == [FETCH_START_1KM]
    assert not (tmp_path / "bad_cache" / "online_source_probe.json").exists()
