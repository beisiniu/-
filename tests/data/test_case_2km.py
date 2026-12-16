"""Delft 2 km² 案例定义测试：bbox 常量、case id/family 解析、续传下载、小缓存构建确定性、PARTIAL_DATA 守卫。

全部使用合成小缓存与假 opener，不触网、不读取 2km 真实下载缓存。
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
    DELFT_2KM,
    DELFT_2KM_PAGE_COUNT,
    DELFT_500M,
    _delft_2km_cityjson_files,
)
from lowair.schemas.api import PrepareRunRequest
from lowair.schemas.common import ErrorCode, LowairError
from lowair.sources import cbs as cbs_source

from .conftest import make_cbs_feature, make_feature, make_page_data, square_building

BBOX_2KM = (84000.0, 446500.0, 86000.0, 448500.0)
START_2KM = "https://api.3dbag.nl/collections/pand/items?bbox=84000,446500,86000,448500&limit=1000"
# 获取 bbox = 研究 bbox 外扩 margin_m=30（CityJSON 首页请求使用）
FETCH_START_2KM = (
    "https://api.3dbag.nl/collections/pand/items?bbox=83970,446470,86030,448530&limit=1000"
)
NEXT_2KM = (
    "https://api.3dbag.nl/collections/pand/items"
    "?bbox=84000.0,446500.0,86000.0,448500.0&offset=101&limit=100"
)
SQUARE_VERTICES = [[0, 0, 0], [30000, 0, 0], [30000, 30000, 0], [0, 30000, 0]]
PAGE_NAMES_2 = ("delft_2km_buildings.json", "delft_2km_page_01.json")


def _tiny_spec():
    """把 2km 规格收缩成 2 页合成缓存；bbox/来源/年份/许可与真实 2km 规格完全一致。"""

    return replace(DELFT_2KM, cityjson_files=_delft_2km_cityjson_files(2))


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
        self_href=START_2KM,
        next_href=NEXT_2KM,
        number_matched=3,
        features=[
            make_feature(
                "T17-2KM-F1",
                vertices=SQUARE_VERTICES,
                buildings={
                    "NL.IMBAG.Pand.T17-2KM-0001": square_building(
                        attributes={"b3_h_dak_max": 12.5, "b3_h_maaiveld": 1.0, "b3_pw_datum": 2023},
                        children=["NL.IMBAG.Pand.T17-2KM-0001-0"],
                    )
                },
                parts={
                    "NL.IMBAG.Pand.T17-2KM-0001-0": {
                        "geometry": [{"lod": "2.2", "type": "Solid", "boundaries": []}],
                        "parents": ["NL.IMBAG.Pand.T17-2KM-0001"],
                    }
                },
            )
        ],
    )
    page2 = _page_payload(
        self_href=NEXT_2KM,
        next_href=None,
        number_matched=3,
        features=[
            make_feature(
                "T17-2KM-F2",
                vertices=SQUARE_VERTICES,
                buildings={
                    "NL.IMBAG.Pand.T17-2KM-0002": square_building(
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


def _write_tiny_cache(cache: Path, evidence_dir: Path, *, extra_page: bool = False) -> Path:
    cache.mkdir(parents=True, exist_ok=True)
    pages = _tiny_pages()
    for name, payload in zip(PAGE_NAMES_2, pages):
        (cache / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if extra_page:
        (cache / "delft_2km_page_02.json").write_text(json.dumps(pages[1], ensure_ascii=False), encoding="utf-8")
    (cache / "delft_2km_population.json").write_text(json.dumps(_tiny_population(), ensure_ascii=False), encoding="utf-8")
    (cache / DELFT_2KM.weather_file).write_bytes((evidence_dir / DELFT_2KM.weather_file).read_bytes())
    return cache


def _routes_from_seed(evidence_dir: Path) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """2 页合成 CityJSON 的 URL→字节，以及人口/天气的 URL→字节。"""

    pages = _tiny_pages()
    page_routes = {
        FETCH_START_2KM: json.dumps(pages[0], ensure_ascii=False).encode("utf-8"),
        NEXT_2KM: json.dumps(pages[1], ensure_ascii=False).encode("utf-8"),
    }
    cache = evidence_dir  # 人口/天气字节来自 500 m 样片，仅用于构造路由
    other_routes = {
        cbs_source.build_items_url(DELFT_2KM.bbox_rd, year=2024): json.dumps(_tiny_population(), ensure_ascii=False).encode("utf-8"),
        DELFT_2KM.weather_request_url: (cache / DELFT_2KM.weather_file).read_bytes(),
    }
    return page_routes, other_routes


class _TinyOpener:
    """假 opener：URL → 原始字节；记录请求顺序，不触网。"""

    def __init__(self, routes: dict[str, bytes], *, fail_urls: set[str] | None = None) -> None:
        self.routes = routes
        self.fail_urls = fail_urls or set()
        self.requested: list[str] = []

    def open(self, url: str, timeout: float | None = None):
        self.requested.append(url)
        if url in self.fail_urls:
            raise OSError(f"simulated network failure: {url}")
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


def test_delft_2km_case_definition_constants():
    assert DELFT_2KM.case_family == "delft_2km"
    assert DELFT_2KM.bbox_rd == BBOX_2KM
    minx, miny, maxx, maxy = DELFT_2KM.bbox_rd
    assert (maxx - minx) * (maxy - miny) == 4_000_000.0  # 2 km × 2 km
    assert (maxx - minx, maxy - miny) == (2000.0, 2000.0)
    # 2km 包含 1km² 与 500 m 样区，且两个既有案例定义未被改动
    for smaller in (DELFT_1KM, DELFT_500M):
        assert minx <= smaller.bbox_rd[0] and smaller.bbox_rd[2] <= maxx
        assert miny <= smaller.bbox_rd[1] and smaller.bbox_rd[3] <= maxy
    assert DELFT_1KM.bbox_rd == (84000.0, 446750.0, 85000.0, 447750.0)
    assert len(DELFT_1KM.cityjson_files) == 72
    assert DELFT_500M.bbox_rd == (84000.0, 446750.0, 84500.0, 447250.0)
    assert len(DELFT_500M.cityjson_files) == 17
    assert DELFT_2KM.product_year == 2024
    assert DELFT_2KM.margin_m == 30.0
    assert DELFT_2KM.research_bbox_rd == BBOX_2KM
    assert DELFT_2KM.fetch_bbox_rd == (83970.0, 446470.0, 86030.0, 448530.0)
    assert DELFT_2KM.cityjson_start_url == FETCH_START_2KM
    assert DELFT_2KM.weather_request_url == DELFT_500M.weather_request_url
    assert DELFT_2KM.population_file == "delft_2km_population.json"
    assert DELFT_2KM.weather_file == "delft_weather_sample.json"
    assert [role for role, _ in DELFT_2KM.licenses] == ["cityjson", "population", "weather"]
    assert CASE_SPECS["delft_2km"] is DELFT_2KM
    assert CASE_SPECS["delft_1km"] is DELFT_1KM
    assert CASE_SPECS["delft_500m"] is DELFT_500M
    assert len(CASE_SPECS) == 3
    # 页数常量与声明文件名一致：首页 + page_01..page_{N-1}，无重复
    assert DELFT_2KM_PAGE_COUNT == len(DELFT_2KM.cityjson_files)
    assert DELFT_2KM_PAGE_COUNT > 150  # 2km 页数超过默认 max_pages=200 的 1km 72 页规模
    assert DELFT_2KM.cityjson_files[0] == "delft_2km_buildings.json"
    assert DELFT_2KM.cityjson_files[1] == "delft_2km_page_01.json"
    assert DELFT_2KM.cityjson_files[-1] == f"delft_2km_page_{DELFT_2KM_PAGE_COUNT - 1:02d}.json"
    assert len(set(DELFT_2KM.cityjson_files)) == DELFT_2KM_PAGE_COUNT


def test_delft_2km_case_id_parsing_and_family_resolution():
    assert bundle_paths.split_case_id("delft_2km_v1") == ("delft_2km", 1)
    assert bundle_paths.split_case_id("delft_2km") == ("delft_2km", None)
    assert bundle_paths.split_case_id("delft_2km_v3") == ("delft_2km", 3)
    assert "delft_2km" in CASE_SPECS
    # bbox 对齐 100 m 网格：20 列 × 20 行 = 400 个 CBS 100 m 网格
    assert cbs_source.build_items_url(DELFT_2KM.bbox_rd, year=2024).count("bbox=4.35281,52.00233,4.38235,52.02055") == 1
    assert ((BBOX_2KM[2] - BBOX_2KM[0]) / 100.0) * ((BBOX_2KM[3] - BBOX_2KM[1]) / 100.0) == 400.0


def test_real_2km_spec_rejects_truncated_tiny_cache_with_partial_data(tmp_path: Path, evidence_dir: Path):
    cache = _write_tiny_cache(tmp_path / "tiny_cache", evidence_dir)
    root = tmp_path / "bundles"
    with pytest.raises(LowairError) as error:
        service.prepare_case(
            PrepareRunRequest(client_request_id="t", case_id="delft_2km"), root=root, cache_dir=cache
        )
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert not (root / "delft_2km_v1").exists()


def test_undeclared_extra_cityjson_pages_are_rejected(tmp_path: Path, evidence_dir: Path):
    from lowair.case_bundles.builder import build_bundle

    tiny = _tiny_spec()
    cache = _write_tiny_cache(tmp_path / "tiny_cache", evidence_dir, extra_page=True)
    with pytest.raises(LowairError) as error:
        build_bundle(tiny, case_id="delft_2km_v1", version=1, cache_dir=cache, bundle_root=tmp_path / "bundles")
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert error.value.details["extra_pages"] == ["delft_2km_page_02.json"]


# --- 小缓存 prepare 确定性 -------------------------------------------------


def test_prepare_delft_2km_on_tiny_fake_cache_is_deterministic(tmp_path: Path, evidence_dir: Path, monkeypatch):
    tiny = _tiny_spec()
    monkeypatch.setitem(CASE_SPECS, "delft_2km", tiny)
    cache = _write_tiny_cache(tmp_path / "tiny_cache", evidence_dir)
    probe_records = []
    for name, url in (
        (PAGE_NAMES_2[0], START_2KM),
        (PAGE_NAMES_2[1], NEXT_2KM),
        ("delft_2km_population.json", cbs_source.build_items_url(DELFT_2KM.bbox_rd, year=2024)),
        (DELFT_2KM.weather_file, DELFT_2KM.weather_request_url),
    ):
        body = (cache / name).read_bytes()
        probe_records.append(
            {
                "file": name,
                "url": url,
                "retrieved_utc": "2026-12-14T15:00:00Z",
                "status": 200,
                "bytes": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            }
        )
    (cache / "online_source_probe.json").write_text(json.dumps(probe_records, ensure_ascii=False), encoding="utf-8")

    request = PrepareRunRequest(client_request_id="t", case_id="delft_2km")
    first = service.prepare_case(request, root=tmp_path / "a", cache_dir=cache)
    second = service.prepare_case(request, root=tmp_path / "b", cache_dir=cache)

    assert first.case_id == second.case_id == "delft_2km_v1"
    assert first.bundle_hash == second.bundle_hash
    for layer in ("buildings.geojson", "demand_cells.geojson", "weather.json"):
        assert (tmp_path / "a" / "delft_2km_v1" / "normalized" / layer).read_bytes() == (
            tmp_path / "b" / "delft_2km_v1" / "normalized" / layer
        ).read_bytes()
    assert service.verify_bundle("delft_2km_v1", root=tmp_path / "a") is True

    manifest = json.loads((tmp_path / "a" / "delft_2km_v1" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["case_family"] == "delft_2km"
    assert manifest["bbox_rd"] == list(BBOX_2KM)
    counts = manifest["counts"]
    assert counts["city_objects"] == 3
    assert counts["building_city_objects"] == 2
    assert counts["building_part_city_objects"] == 1
    assert counts["buildings_in_bundle"] == 2
    assert counts["buildings_inside_bbox"] == 2
    assert counts["missing_height_buildings"] == 1
    # 2km bbox 与 100 m 网格对齐：20 × 20 = 400 格；缺单元格必须显式标 unknown（no_data）
    assert counts["grid_cells_enumerated"] == 400
    assert counts["cells_in_bundle"] == 400
    assert counts["cbs_cells_used"] == 2
    assert counts["cbs_cells_returned"] == 2
    assert counts["cells_no_data"] == 398
    assert counts["cells_unknown_population"] == 399  # 398 no_data + 1 特殊码
    assert counts["total_demand_weight"] == pytest.approx(110.0)
    assert counts["bbox_area_m2"] == pytest.approx(4_000_000.0)
    for entry in manifest["raw_files"]:
        assert entry["url"]
        assert entry["http_status"] == 200
        if entry["role"] == "cityjson_page":
            assert entry["retrieved_utc"] == "2026-12-14T15:00:00Z"
            assert entry["retrieved_utc_precision"] == "second"
            assert entry["http_status_source"] == "online_source_probe.json"
    cityjson_urls = [entry["url"] for entry in manifest["raw_files"] if entry["role"] == "cityjson_page"]
    assert cityjson_urls == [START_2KM, NEXT_2KM]

    # 缺高度保留 MISSING_HEIGHT；特殊码与缺单元格都保留显式 unknown，不人工补
    buildings = service.load_buildings("delft_2km_v1", root=tmp_path / "a")
    missing = [b for b in buildings if b.building_id == "NL.IMBAG.Pand.T17-2KM-0002"][0]
    assert "MISSING_HEIGHT" in missing.quality_flags and missing.roof_max_nap_m is None
    cells = service.load_cells("delft_2km_v1", root=tmp_path / "a")
    assert len(cells) == 400
    unknown = [c for c in cells if c.cell_id == "E0841N4468"][0]
    assert unknown.unknown_fields == ["aantal_inwoners=-99997"] and unknown.demand_weight == 0.0
    no_data = [c for c in cells if c.cell_id == "E0859N4484"][0]
    assert no_data.unknown_fields == ["no_data"] and no_data.population_count is None and no_data.demand_weight == 0.0
    assert min(c.cell_id for c in cells) == "E0840N4465"
    assert max(c.cell_id for c in cells) == "E0859N4484"

    summaries = service.list_cases(root=tmp_path / "a")
    assert [summary.case_id for summary in summaries] == ["delft_2km_v1"]
    assert summaries[0].quality_summary.building_count == 2
    assert summaries[0].quality_summary.demand_cell_count == 400


# --- 在线刷新流程（假 opener） ---------------------------------------------


def test_refresh_sources_for_delft_2km_follows_next_and_records_metadata(tmp_path: Path, evidence_dir: Path, monkeypatch):
    monkeypatch.setitem(CASE_SPECS, "delft_2km", _tiny_spec())
    page_routes, other_routes = _routes_from_seed(evidence_dir)
    routes = {**page_routes, **other_routes}
    opener = _TinyOpener(routes)
    destination = tmp_path / "online_cache"
    request = PrepareRunRequest(client_request_id="t", case_id="delft_2km", refresh=True, online=True)
    service.refresh_sources(request, destination=destination, opener=opener, time_budget_s=60.0)

    assert opener.requested == [
        FETCH_START_2KM,
        NEXT_2KM,
        cbs_source.build_items_url(DELFT_2KM.bbox_rd, year=2024),
        DELFT_2KM.weather_request_url,
    ]
    assert sorted(path.name for path in destination.iterdir()) == sorted(
        [*PAGE_NAMES_2, "delft_2km_population.json", DELFT_2KM.weather_file, "online_source_probe.json"]
    )
    assert not list(destination.glob("*.tmp"))
    assert not (destination / "download_progress.json").exists()
    probe = json.loads((destination / "online_source_probe.json").read_text(encoding="utf-8"))
    assert [record["file"] for record in probe] == [
        *PAGE_NAMES_2,
        "delft_2km_population.json",
        DELFT_2KM.weather_file,
    ]
    for record in probe:
        assert record["status"] == 200
        assert record["retrieved_utc"].endswith("Z")
        assert record["bytes"] == len((destination / record["file"]).read_bytes())
        assert len(record["sha256"]) == 64

    from lowair.case_bundles.builder import build_bundle

    bundle_dir = build_bundle(
        _tiny_spec(), case_id="delft_2km_v1", version=1, cache_dir=destination, bundle_root=tmp_path / "bundles"
    )
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["counts"]["cells_in_bundle"] == 400
    page_entries = [entry for entry in manifest["raw_files"] if entry["role"] == "cityjson_page"]
    assert [entry["url"] for entry in page_entries] == [START_2KM, NEXT_2KM]
    assert page_entries[1]["url_source"] == "response.links[rel=self]"


def test_refresh_sources_resume_continues_after_partial_page_budget(tmp_path: Path, evidence_dir: Path, monkeypatch):
    monkeypatch.setitem(CASE_SPECS, "delft_2km", _tiny_spec())
    page_routes, other_routes = _routes_from_seed(evidence_dir)
    destination = tmp_path / "resume_cache"

    # 第 1 次：页数预算 1 → 只取回首页即按 PARTIAL_DATA 报告，缓存与 probe 保留
    first_opener = _TinyOpener({**page_routes, **other_routes})
    request = PrepareRunRequest(client_request_id="t", case_id="delft_2km", refresh=True, online=True, max_pages=1)
    with pytest.raises(LowairError) as error:
        service.refresh_sources(request, destination=destination, opener=first_opener, time_budget_s=60.0)
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert error.value.details["pages"] == 1
    assert first_opener.requested == [FETCH_START_2KM]
    assert (destination / PAGE_NAMES_2[0]).is_file()
    assert not (destination / PAGE_NAMES_2[1]).exists()
    assert not (destination / "online_source_probe.json").exists()  # 未完成：不产出最终探针
    partial_progress = json.loads((destination / "download_progress.json").read_text(encoding="utf-8"))
    assert [record["file"] for record in partial_progress] == [PAGE_NAMES_2[0]]
    first_retrieved = partial_progress[0]["retrieved_utc"]

    # 默认（resume=False）仍拒绝写入非空目录
    with pytest.raises(LowairError) as conflict:
        service.refresh_sources(
            PrepareRunRequest(client_request_id="t", case_id="delft_2km", refresh=True, online=True),
            destination=destination,
            opener=_TinyOpener({**page_routes, **other_routes}),
        )
    assert conflict.value.code == ErrorCode.CONFLICT

    # 第 2 次：resume=True，已落盘首页不再请求；opener 没有首页 URL 的路由，若被请求会直接报错
    resume_opener = _TinyOpener({NEXT_2KM: page_routes[NEXT_2KM], **other_routes})
    request2 = PrepareRunRequest(client_request_id="t", case_id="delft_2km", refresh=True, online=True, max_pages=10)
    service.refresh_sources(request2, destination=destination, opener=resume_opener, time_budget_s=60.0, resume=True)

    assert resume_opener.requested == [
        NEXT_2KM,
        cbs_source.build_items_url(DELFT_2KM.bbox_rd, year=2024),
        DELFT_2KM.weather_request_url,
    ]
    probe = json.loads((destination / "online_source_probe.json").read_text(encoding="utf-8"))
    assert [record["file"] for record in probe] == [
        *PAGE_NAMES_2,
        "delft_2km_population.json",
        DELFT_2KM.weather_file,
    ]
    assert not (destination / "download_progress.json").exists()
    assert probe[0]["retrieved_utc"] == first_retrieved  # 复用页保留原始取回时间
    assert (destination / PAGE_NAMES_2[0]).read_bytes() == page_routes[FETCH_START_2KM]
    assert (destination / PAGE_NAMES_2[1]).read_bytes() == page_routes[NEXT_2KM]

    # 第 3 次：全部命中缓存时，即使时间预算为 0 也不再发请求，直接给出完整结果
    idle_opener = _TinyOpener({})
    service.refresh_sources(request2, destination=destination, opener=idle_opener, time_budget_s=0.0, resume=True)
    assert idle_opener.requested == []

    from lowair.case_bundles.builder import build_bundle

    bundle_dir = build_bundle(
        _tiny_spec(), case_id="delft_2km_v1", version=1, cache_dir=destination, bundle_root=tmp_path / "bundles"
    )
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    page_entries = [entry for entry in manifest["raw_files"] if entry["role"] == "cityjson_page"]
    assert [entry["url"] for entry in page_entries] == [START_2KM, NEXT_2KM]
    assert all(entry["retrieved_utc_precision"] == "second" for entry in page_entries)


def test_refresh_sources_resume_rejects_tampered_cached_population(tmp_path: Path, evidence_dir: Path, monkeypatch):
    monkeypatch.setitem(CASE_SPECS, "delft_2km", _tiny_spec())
    page_routes, other_routes = _routes_from_seed(evidence_dir)
    destination = tmp_path / "resume_cache"
    request = PrepareRunRequest(client_request_id="t", case_id="delft_2km", refresh=True, online=True)
    # 首次只让分页失败，确保缓存里已有第 1 页且没有人口/天气
    with pytest.raises(LowairError):
        service.refresh_sources(
            PrepareRunRequest(client_request_id="t", case_id="delft_2km", refresh=True, online=True, max_pages=1),
            destination=destination,
            opener=_TinyOpener({**page_routes, **other_routes}),
        )
    # 人为写入一个与 probe 不符的“人口”缓存文件：续传必须报 PARTIAL_DATA 而不是悄悄重下覆盖
    (destination / "delft_2km_population.json").write_text('{"features": []}', encoding="utf-8")
    fake_probe = json.loads((destination / "download_progress.json").read_text(encoding="utf-8"))
    fake_probe.append(
        {
            "file": "delft_2km_population.json",
            "url": cbs_source.build_items_url(DELFT_2KM.bbox_rd, year=2024),
            "retrieved_utc": "2026-12-14T15:00:00Z",
            "status": 200,
            "bytes": len((destination / "delft_2km_population.json").read_bytes()),
            "sha256": "0" * 64,
        }
    )
    (destination / "download_progress.json").write_text(json.dumps(fake_probe), encoding="utf-8")
    resume_opener = _TinyOpener({NEXT_2KM: page_routes[NEXT_2KM], **other_routes})
    with pytest.raises(LowairError) as error:
        service.refresh_sources(request, destination=destination, opener=resume_opener, resume=True)
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_refresh_sources_detects_repeated_pagination_url(tmp_path: Path, evidence_dir: Path):
    pages = _tiny_pages()
    pages[0]["links"] = [
        {"rel": "self", "href": FETCH_START_2KM},
        {"rel": "next", "href": FETCH_START_2KM},  # 分页环：next 指回首页
    ]
    page_routes, other_routes = _routes_from_seed(evidence_dir)
    page_routes[FETCH_START_2KM] = json.dumps(pages[0], ensure_ascii=False).encode("utf-8")
    routes = {**page_routes, **other_routes}
    opener = _TinyOpener(routes)
    request = PrepareRunRequest(client_request_id="t", case_id="delft_2km", refresh=True, online=True)
    with pytest.raises(LowairError) as error:
        service.refresh_sources(request, destination=tmp_path / "bad_cache", opener=opener)
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert any("repeated pagination URL" in reason for reason in error.value.details["reasons"])
    assert opener.requested == [FETCH_START_2KM]
    # 未完成的分页不会进入人口/天气阶段，也不会生成最终探针；只保留进行中的分页记录
    assert not (tmp_path / "bad_cache" / "online_source_probe.json").exists()
    progress = json.loads((tmp_path / "bad_cache" / "download_progress.json").read_text(encoding="utf-8"))
    assert [record["file"] for record in progress] == [PAGE_NAMES_2[0]]
