"""benchmark 测试共用夹具：真实案例包定位与合成缺陷案例包构造。

合成案例只用于负例（结构缺陷必须被逐条记录），不进入任何 Delft 数据层。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import pytest

from lowair.benchmark import BenchmarkService
from lowair.hashing import file_sha256, stable_hash

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLES_ROOT = REPO_ROOT / "data" / "case_bundles"
EVIDENCE_DIR = REPO_ROOT / "evidence"
REAL_CASE_ID = "amazon_almrrc13_v1"

LICENSE_ID = "CC-BY-NC-4.0"
LICENSE_URL = "https://creativecommons.org/licenses/by-nc/4.0/"

ROUTE_FILE = "new_route_data.json"
PACKAGE_FILE = "new_package_data.json"
TRAVEL_FILE = "new_travel_times.json"
SEQUENCE_FILE = "new_actual_sequences.json"


# --------------------------------------------------------------------- 合成数据
def make_route_payload(
    stop_ids: tuple[str, ...],
    station_stop: str,
    *,
    station_code: str = "DSE4",
    date: str = "2018-08-11",
    capacity_cm3: float = 1_000_000.0,
) -> dict[str, Any]:
    stops: dict[str, Any] = {}
    for index, stop_id in enumerate(stop_ids):
        stops[stop_id] = {
            "lat": 42.0 + 0.001 * index,
            "lng": -88.0 - 0.001 * index,
            "type": "Station" if stop_id == station_stop else "Dropoff",
            "zone_id": float("nan") if stop_id == station_stop else "Z-1",
        }
    return {
        "station_code": station_code,
        "date_YYYY_MM_DD": date,
        "departure_time_utc": "15:00:00",
        "executor_capacity_cm3": capacity_cm3,
        "stops": stops,
    }


def make_package_payload(
    stop_ids: tuple[str, ...],
    station_stop: str,
    *,
    packages_per_stop: int = 1,
    with_time_window: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for stop_id in stop_ids:
        if stop_id == station_stop:
            payload[stop_id] = {}
            continue
        packages: dict[str, Any] = {}
        for index in range(packages_per_stop):
            packages[f"PackageID_{stop_id}_{index}"] = {
                "time_window": {
                    "start_time_utc": (
                        "2018-08-11 14:00:00" if with_time_window else float("nan")
                    ),
                    "end_time_utc": ("2018-08-11 22:00:00" if with_time_window else float("nan")),
                },
                "planned_service_time_seconds": 60.0 + index,
                "dimensions": {"depth_cm": 30.0, "height_cm": 10.0, "width_cm": 20.0},
            }
        payload[stop_id] = packages
    return payload


def make_matrix_payload(stop_ids: tuple[str, ...]) -> dict[str, Any]:
    """故意构造非对称矩阵：t[a][b] 与 t[b][a] 不相等。"""

    matrix: dict[str, Any] = {}
    for i, origin in enumerate(stop_ids):
        row: dict[str, Any] = {}
        for j, destination in enumerate(stop_ids):
            row[destination] = 0.0 if origin == destination else 100.0 + 10.0 * i + 3.0 * j
        matrix[origin] = row
    return matrix


def make_sequence_payload(stop_ids: tuple[str, ...], station_stop: str) -> dict[str, Any]:
    order = [station_stop] + [stop_id for stop_id in stop_ids if stop_id != station_stop]
    return {"actual": {stop_id: index for index, stop_id in enumerate(order)}}


def write_synthetic_bundle(
    root: Path,
    case_id: str,
    *,
    route_data: dict[str, Any],
    package_data: dict[str, Any],
    travel_data: dict[str, Any],
    sequence_data: dict[str, Any],
    case_type: str = "amazon_validation",
    capabilities: tuple[str, ...] = ("business_validation",),
    license_id: str = LICENSE_ID,
    manifest_overrides: dict[str, Any] | None = None,
    omit_files: tuple[str, ...] = (),
    wrong_digest_for: tuple[str, ...] = (),
) -> Path:
    """写出一个只含 raw/ + manifest.json + quality.json + licenses/ 的合成案例包。"""

    bundle_dir = Path(root) / case_id
    raw_dir = bundle_dir / "raw"
    licenses_dir = bundle_dir / "licenses"
    raw_dir.mkdir(parents=True, exist_ok=True)
    licenses_dir.mkdir(parents=True, exist_ok=True)

    tables = {
        ROUTE_FILE: route_data,
        PACKAGE_FILE: package_data,
        TRAVEL_FILE: travel_data,
        SEQUENCE_FILE: sequence_data,
    }
    source_manifests: list[dict[str, Any]] = []
    for name, table in tables.items():
        if name in omit_files:
            continue
        path = raw_dir / name
        path.write_text(json.dumps(table, allow_nan=True), encoding="utf-8")
        digest = file_sha256(path)
        if name in wrong_digest_for:
            digest = "0" * 64
        source_manifests.append(
            {
                "source_id": name,
                "url": f"https://example.invalid/{name}",
                "license_id": license_id,
                "license_url": LICENSE_URL,
                "attribution": "synthetic test fixture",
                "retrieved_utc": "2026-12-14",
                "product_year": 2018,
                "crs": "EPSG:4326",
                "vertical_datum": None,
                "sha256": digest,
                "bytes": path.stat().st_size,
                "notes": "synthetic fixture, not real Amazon data",
            }
        )

    (licenses_dir / "license.txt").write_text("synthetic non-commercial licence\n", encoding="utf-8")

    quality_summary = {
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
        "warnings": ["synthetic fixture"],
    }

    manifest: dict[str, Any] = {
        "schema_version": "1.0.0",
        "case_id": case_id,
        "case_type": case_type,
        "bbox_rd": None,
        "capabilities": list(capabilities),
        "data_identity": "synthetic benchmark fixture; not Delft demand",
        "source_manifests": source_manifests,
        "quality_summary": quality_summary,
        "bundle_hash": "",
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    manifest["bundle_hash"] = stable_hash(
        {key: value for key, value in manifest.items() if key != "bundle_hash"}
    )

    (bundle_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (bundle_dir / "quality.json").write_text(
        json.dumps(quality_summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return bundle_dir


def default_tables(
    route_id: str = "RouteID_synthetic",
    stop_ids: tuple[str, ...] = ("ST", "D0", "D1"),
    station_stop: str = "ST",
) -> dict[str, dict[str, Any]]:
    return {
        "route": {route_id: make_route_payload(stop_ids, station_stop)},
        "package": {route_id: make_package_payload(stop_ids, station_stop)},
        "travel": {route_id: make_matrix_payload(stop_ids)},
        "sequence": {route_id: make_sequence_payload(stop_ids, station_stop)},
    }


# ----------------------------------------------------------------------- 夹具
@pytest.fixture(scope="session")
def bundles_root() -> Path:
    return BUNDLES_ROOT


@pytest.fixture(scope="session")
def real_bundle_dir() -> Path:
    return BUNDLES_ROOT / REAL_CASE_ID


@pytest.fixture(scope="session")
def real_service() -> BenchmarkService:
    return BenchmarkService(bundles_root=BUNDLES_ROOT)


@pytest.fixture(scope="session")
def real_result(real_service: BenchmarkService):
    return real_service.run_amazon_integrity(REAL_CASE_ID)


@pytest.fixture
def bundle_factory(tmp_path: Path) -> Callable[..., Path]:
    def factory(case_id: str = "synthetic_v1", **kwargs: Any) -> Path:
        tables = kwargs.pop("tables", None) or default_tables()
        return write_synthetic_bundle(
            tmp_path,
            case_id,
            route_data=tables["route"],
            package_data=tables["package"],
            travel_data=tables["travel"],
            sequence_data=tables["sequence"],
            **kwargs,
        )

    return factory


@pytest.fixture
def service_factory(tmp_path: Path) -> Callable[[], BenchmarkService]:
    def factory() -> BenchmarkService:
        return BenchmarkService(bundles_root=tmp_path)

    return factory
