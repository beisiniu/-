"""案例包测试：不可变性、确定性、断网读取、发现、partial 报错。"""

from __future__ import annotations

import json
import shutil
import socket
from pathlib import Path

import pytest

from lowair.case_bundles import service
from lowair.case_bundles.builder import DELFT_500M, build_bundle
from lowair.schemas.api import PrepareRunRequest
from lowair.schemas.common import Capability, CaseType, ErrorCode, LowairError

from .conftest import CITYJSON_FILES


def _request(case_id: str = "delft_500m", refresh: bool = False) -> PrepareRunRequest:
    return PrepareRunRequest(client_request_id="test", case_id=case_id, refresh=refresh)


def test_bundle_layout_and_manifest(built_bundle):
    root, case_id = built_bundle
    directory = root / case_id

    assert (directory / "manifest.json").is_file()
    assert (directory / "quality.json").is_file()
    assert (directory / "licenses").is_dir()
    assert (directory / "raw").is_dir()
    assert (directory / "normalized" / "buildings.geojson").is_file()
    assert (directory / "normalized" / "demand_cells.geojson").is_file()
    assert (directory / "normalized" / "weather.json").is_file()
    assert (directory / "computational").is_dir()
    assert list((directory / "computational").iterdir()) == []

    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    for key in (
        "schema_version",
        "case_id",
        "sources",
        "raw_files",
        "layers",
        "processing",
        "counts",
        "licenses",
        "data_identity",
        "derived_dependencies",
        "bundle_hash",
    ):
        assert key in manifest
    assert manifest["data_identity"] == "真实公开城市数据 + 明确合成的配送需求"
    assert manifest["bbox_rd"] == [84000.0, 446750.0, 84500.0, 447250.0]
    assert manifest["product_year"] == 2024
    assert manifest["counts"]["city_objects"] == 1625
    assert manifest["counts"]["buildings_in_bundle"] == 812
    assert manifest["counts"]["buildings_inside_bbox"] == 812
    assert manifest["counts"]["buildings_margin_only"] == 0
    assert manifest["counts"]["cells_in_bundle"] == 30
    assert manifest["counts"]["cells_no_data"] == 1
    assert manifest["processing"]["margin_m"] == 30.0
    assert "格内人口均匀分布" in manifest["processing"]["cell_uniform_assumption"]

    request_record = json.loads((directory / "raw" / "requests.json").read_text(encoding="utf-8"))
    assert len(request_record["requests"]) == 19
    for entry in request_record["requests"]:
        assert entry["url"]
        assert entry["retrieved_utc"]
        assert entry["bytes"] > 0
        assert len(entry["sha256"]) == 64
        assert "http_status" in entry


def test_raw_copies_are_byte_identical(built_bundle, evidence_dir: Path):
    root, case_id = built_bundle
    for name in CITYJSON_FILES:
        assert (root / case_id / "raw" / name).read_bytes() == (evidence_dir / name).read_bytes()
    assert (root / case_id / "raw" / "delft_500m_population.json").read_bytes() == (
        evidence_dir / "delft_500m_population.json"
    ).read_bytes()


def test_bundle_hash_verifies(built_bundle):
    root, case_id = built_bundle
    assert service.verify_bundle(case_id, root=root) is True


def test_second_prepare_without_refresh_returns_the_same_bundle(built_bundle, evidence_dir: Path):
    root, case_id = built_bundle
    again = service.prepare_case(_request(), root=root, cache_dir=evidence_dir)
    assert again.case_id == case_id
    assert again.bundle_hash == service.load_bundle(case_id, root=root).bundle_hash
    assert [entry.name for entry in root.iterdir() if entry.is_dir()] == [case_id]


def test_rebuild_from_cache_is_deterministic(tmp_path: Path, evidence_dir: Path):
    first = build_bundle(
        DELFT_500M, case_id="delft_500m_v1", version=1, cache_dir=evidence_dir, bundle_root=tmp_path / "a"
    )
    second = build_bundle(
        DELFT_500M, case_id="delft_500m_v1", version=1, cache_dir=evidence_dir, bundle_root=tmp_path / "b"
    )
    manifest_a = json.loads((first / "manifest.json").read_text(encoding="utf-8"))
    manifest_b = json.loads((second / "manifest.json").read_text(encoding="utf-8"))
    assert manifest_a["bundle_hash"] == manifest_b["bundle_hash"]
    assert manifest_a["content_hash"] == manifest_b["content_hash"]
    assert (first / "normalized" / "buildings.geojson").read_bytes() == (
        second / "normalized" / "buildings.geojson"
    ).read_bytes()


def test_refresh_creates_a_new_version_and_never_overwrites(tmp_path: Path, evidence_dir: Path):
    root = tmp_path / "bundles"
    first = service.prepare_case(_request(), root=root, cache_dir=evidence_dir)
    first_manifest = (root / first.case_id / "manifest.json").read_bytes()
    first_buildings = (root / first.case_id / "normalized" / "buildings.geojson").read_bytes()

    second = service.prepare_case(_request(refresh=True), root=root, cache_dir=evidence_dir)
    assert second.case_id == "delft_500m_v2"
    assert (root / first.case_id / "manifest.json").read_bytes() == first_manifest
    assert (root / first.case_id / "normalized" / "buildings.geojson").read_bytes() == first_buildings
    assert service.load_bundle(first.case_id, root=root).bundle_hash == first.bundle_hash

    versions = sorted(entry.name for entry in root.iterdir() if entry.is_dir())
    assert versions == ["delft_500m_v1", "delft_500m_v2"]


def test_existing_version_directory_is_never_overwritten(tmp_path: Path, evidence_dir: Path):
    root = tmp_path / "bundles"
    build_bundle(DELFT_500M, case_id="delft_500m_v1", version=1, cache_dir=evidence_dir, bundle_root=root)
    with pytest.raises(LowairError) as error:
        build_bundle(DELFT_500M, case_id="delft_500m_v1", version=1, cache_dir=evidence_dir, bundle_root=root)
    assert error.value.code == ErrorCode.CONFLICT


def test_loading_works_with_sockets_disabled(built_bundle, monkeypatch):
    root, case_id = built_bundle

    def _blocked(*args, **kwargs):  # pragma: no cover - 只在被调用时触发
        raise AssertionError("网络访问被禁止")

    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)

    bundle = service.load_bundle(case_id, root=root)
    buildings = service.load_buildings(case_id, root=root)
    cells = service.load_cells(case_id, root=root)
    weather = service.load_weather(case_id, root=root)
    raw_paths = service.raw_cityjson_paths(case_id, root=root)

    assert bundle.case_id == case_id
    assert len(buildings) == 812
    assert len(cells) == 30
    assert weather.evidence_status.value == "observed"
    assert len(raw_paths) == 17
    assert all(path.is_file() for path in raw_paths)


def test_missing_cached_page_raises_partial_data(tmp_path: Path, evidence_dir: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    for name in CITYJSON_FILES[:-1]:
        shutil.copyfile(evidence_dir / name, cache / name)
    shutil.copyfile(evidence_dir / "delft_500m_population.json", cache / "delft_500m_population.json")
    shutil.copyfile(evidence_dir / "delft_weather_sample.json", cache / "delft_weather_sample.json")

    with pytest.raises(LowairError) as error:
        build_bundle(DELFT_500M, case_id="delft_500m_v1", version=1, cache_dir=cache, bundle_root=tmp_path / "out")
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert CITYJSON_FILES[-1] in error.value.details["missing"]


def test_truncated_pagination_raises_partial_data(tmp_path: Path, evidence_dir: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    for name in CITYJSON_FILES:
        shutil.copyfile(evidence_dir / name, cache / name)
    shutil.copyfile(evidence_dir / "delft_500m_population.json", cache / "delft_500m_population.json")
    shutil.copyfile(evidence_dir / "delft_weather_sample.json", cache / "delft_weather_sample.json")

    last = cache / CITYJSON_FILES[-1]
    payload = json.loads(last.read_text(encoding="utf-8"))
    payload["links"].append({"rel": "next", "href": "https://api.3dbag.nl/collections/pand/items?offset=1701&limit=100"})
    last.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(LowairError) as error:
        build_bundle(DELFT_500M, case_id="delft_500m_v1", version=1, cache_dir=cache, bundle_root=tmp_path / "out")
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert "truncated" in error.value.message


def test_cached_file_with_wrong_sha256_raises_partial_data(tmp_path: Path, evidence_dir: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    for name in CITYJSON_FILES:
        shutil.copyfile(evidence_dir / name, cache / name)
    for name in DELFT_500M.provenance_files:
        shutil.copyfile(evidence_dir / name, cache / name)
    shutil.copyfile(evidence_dir / "delft_weather_sample.json", cache / "delft_weather_sample.json")
    population = cache / "delft_500m_population.json"
    shutil.copyfile(evidence_dir / "delft_500m_population.json", population)
    population.write_bytes(population.read_bytes() + b" ")

    with pytest.raises(LowairError) as error:
        build_bundle(DELFT_500M, case_id="delft_500m_v1", version=1, cache_dir=cache, bundle_root=tmp_path / "out")
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_list_cases_discovers_other_case_types(tmp_path: Path):
    root = tmp_path / "bundles"
    foreign = root / "amazon_almrrc13_v1"
    foreign.mkdir(parents=True)
    (foreign / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "case_id": "amazon_almrrc13_v1",
                "case_type": "amazon_validation",
                "capabilities": ["business_validation"],
                "bundle_hash": "f" * 64,
                "data_identity": "真实公开业务样本（Amazon ALMRRC 2021，CC BY-NC 4.0）",
                "source_manifests": [
                    {
                        "source_id": "new_route_data.json",
                        "url": "https://amazon-last-mile-challenges.s3.us-west-2.amazonaws.com/almrrc2021/almrrc2021-data-training/model_apply_inputs/new_route_data.json",
                        "license_id": "CC-BY-NC-4.0",
                        "license_url": "https://creativecommons.org/licenses/by-nc/4.0/",
                        "attribution": "Amazon Last Mile Routing Research Challenge (ALMRRC 2021)",
                        "retrieved_utc": "2026-12-14",
                        "product_year": 2018,
                        "crs": "EPSG:4326",
                        "vertical_datum": None,
                        "sha256": "5b6292cf03ed6abc1a8e37a61405c05e14751dc2820a0856f04fd14563f362a3",
                        "bytes": 178703,
                    }
                ],
                "quality_summary": {
                    "building_count": 0,
                    "rejected_building_count": 0,
                    "roof_face_count": 0,
                    "site_candidate_count": 0,
                    "demand_cell_count": 0,
                    "unknown_population_cell_count": 0,
                    "no_receiver_cell_count": 0,
                    "missing_height_count": 0,
                    "duplicate_feature_count": 0,
                    "partial": False,
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    summaries = service.list_cases(root=root)
    assert [summary.case_id for summary in summaries] == ["amazon_almrrc13_v1"]
    assert summaries[0].case_type == CaseType.AMAZON_VALIDATION.value
    assert summaries[0].capabilities == [Capability.BUSINESS_VALIDATION.value]

    bundle = service.load_bundle("amazon_almrrc13_v1", root=root)
    assert bundle.bbox_rd is None
    assert bundle.case_type == CaseType.AMAZON_VALIDATION
    # 其他案例包用契约字段名 source_manifests，同样可读
    assert [source.source_id for source in bundle.source_manifests] == ["new_route_data.json"]
    assert bundle.source_manifests[0].license_id == "CC-BY-NC-4.0"

    with pytest.raises(LowairError) as error:
        service.verify_bundle("amazon_almrrc13_v1", root=root)
    assert error.value.code == ErrorCode.VALIDATION_ERROR


def test_list_cases_keeps_bundles_with_incomplete_manifests(tmp_path: Path):
    root = tmp_path / "bundles"
    partial = root / "partial_case"
    partial.mkdir(parents=True)
    (partial / "manifest.json").write_text(
        json.dumps({"case_type": "delft_urban", "bundle_hash": "a" * 64}), encoding="utf-8"
    )
    summaries = service.list_cases(root=root)
    assert len(summaries) == 1
    assert any("quality_summary" in warning for warning in summaries[0].quality_summary.warnings)
    assert "未声明数据身份" in summaries[0].data_identity


def test_list_cases_skips_unreadable_manifests(tmp_path: Path):
    root = tmp_path / "bundles"
    broken = root / "broken"
    broken.mkdir(parents=True)
    (broken / "manifest.json").write_text("{not json", encoding="utf-8")
    assert service.list_cases(root=root) == []


def test_unknown_case_family_is_unsupported(tmp_path: Path):
    with pytest.raises(LowairError) as error:
        service.prepare_case(_request("rotterdam_1km"), root=tmp_path)
    assert error.value.code == ErrorCode.UNSUPPORTED_CAPABILITY


def test_missing_bundle_is_not_found(tmp_path: Path):
    with pytest.raises(LowairError) as error:
        service.load_bundle("delft_500m_v9", root=tmp_path)
    assert error.value.code == ErrorCode.NOT_FOUND


def test_quality_json_reports_derived_fields_as_zero_with_warning(built_bundle):
    root, case_id = built_bundle
    quality = json.loads((root / case_id / "quality.json").read_text(encoding="utf-8"))
    summary = quality["summary"]

    assert summary["building_count"] == 812
    assert summary["demand_cell_count"] == 30
    assert summary["unknown_population_cell_count"] == 1
    assert summary["roof_face_count"] == 0
    assert summary["partial"] is False
    assert any("roof_face_count" in warning for warning in summary["warnings"])
    assert quality["unknown_cells"]["E0842N4470"] == ["no_data"]
    assert quality["unknown_cells"]["E0842N4469"] == ["aantal_woningen=-99997"]


def test_load_buildings_round_trips_contract_objects(built_bundle):
    root, case_id = built_bundle
    buildings = service.load_buildings(case_id, root=root)
    sample = next(building for building in buildings if building.building_id == "NL.IMBAG.Pand.0503100000001735")

    assert sample.roof_max_nap_m == pytest.approx(8.467000007629395)
    assert sample.ground_nap_m == pytest.approx(-0.1550000011920929)
    assert sample.source_year == 2023
    assert sample.source_feature_id == "NL.IMBAG.Pand.0503100000001735"
    assert sample.footprint_rd.type in ("Polygon", "MultiPolygon")


class _CachedOpener:
    """用缓存响应充当服务器：URL → 原始字节；不触网。"""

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


def test_refresh_sources_downloads_into_a_new_cache_and_builds(tmp_path: Path, evidence_dir: Path):
    from lowair.sources import cbs as cbs_source

    routes: dict[str, bytes] = {}
    for name in CITYJSON_FILES:
        payload = json.loads((evidence_dir / name).read_text(encoding="utf-8"))
        self_href = next(link["href"] for link in payload["links"] if link["rel"] == "self")
        routes[self_href] = (evidence_dir / name).read_bytes()
    # 首页按获取 bbox（研究 bbox 外扩 margin）请求；响应内的 self 链接仍是旧缓存 URL。
    routes[DELFT_500M.cityjson_start_url] = (evidence_dir / CITYJSON_FILES[0]).read_bytes()
    assert DELFT_500M.cityjson_start_url in routes

    population_url = cbs_source.build_items_url(DELFT_500M.bbox_rd, year=DELFT_500M.product_year)
    routes[population_url] = (evidence_dir / DELFT_500M.population_file).read_bytes()
    routes[DELFT_500M.weather_request_url] = (evidence_dir / DELFT_500M.weather_file).read_bytes()

    opener = _CachedOpener(routes)
    destination = tmp_path / "online_cache"
    service.refresh_sources(_request(refresh=True), destination=destination, opener=opener)

    assert sorted(path.name for path in destination.iterdir()) == sorted(
        [*CITYJSON_FILES, DELFT_500M.population_file, DELFT_500M.weather_file, "online_source_probe.json"]
    )
    assert opener.requested[0] == DELFT_500M.cityjson_start_url
    assert len(opener.requested) == 19
    for name in CITYJSON_FILES:
        assert (destination / name).read_bytes() == (evidence_dir / name).read_bytes()

    bundle = build_bundle(
        DELFT_500M, case_id="delft_500m_v1", version=1, cache_dir=destination, bundle_root=tmp_path / "bundles"
    )
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["counts"]["buildings_in_bundle"] == 812
    assert manifest["counts"]["cells_in_bundle"] == 30
    population_entry = next(entry for entry in manifest["raw_files"] if entry["role"] == "population")
    assert population_entry["url"] == population_url
    assert population_entry["http_status"] == 200
