"""不可变案例包构建器：缓存原始响应 → 标准化 → manifest/quality/licenses/raw → 原子改名。

对应 02 规范第6节与 03 契约第9节，要点：

- 原始文件只读复制，不改写；每个原始文件都记录 URL、UTC 时间、HTTP 状态、字节数、SHA256。
- 任何缺失/截断（缺页、最后一页仍有 next、CityObject 少于 numberMatched、缓存校验不符）都抛
  ``LowairError(PARTIAL_DATA)``，绝不产出被静默截断的案例。
- 先写临时目录，再原子改名到 ``<case_family>_v<N>``；已存在的版本目录永不覆盖。
- ``bundle_hash`` = 稳定哈希(manifest 内容 + normalized 文件哈希)，不含任何构建时刻，保证可复现。
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..hashing import file_sha256, stable_hash
from ..normalize.buildings import BuildingNormalization, normalize_buildings_detailed
from ..normalize.cells import UNIFORM_ASSUMPTION, CellNormalization, normalize_cells_detailed
from ..normalize.weather import (
    PRECIPITATION_AGGREGATION,
    TEMPERATURE_AGGREGATION,
    WIND_AGGREGATION,
    WeatherNormalization,
    normalize_weather,
)
from ..schemas.common import SCHEMA_VERSION, Capability, CaseType, ErrorCode, LowairError
from ..schemas.objects import QualitySummary
from ..sources import cbs as cbs_source
from ..sources import cityjson
from ..sources import weather as weather_source

DATA_IDENTITY = "真实公开城市数据 + 明确合成的配送需求"
GENERATOR = {"package": "lowair", "builder": "lowair.case_bundles.builder"}

CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def validate_case_id(case_id: Any) -> str:
    """case_id 仅允许固定安全字符；禁止 ``..``、分隔符、盘符与绝对路径。"""

    if not isinstance(case_id, str) or ".." in case_id or not CASE_ID_RE.match(case_id):
        preview = str(case_id)[:64] if case_id is not None else ""
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "invalid case_id",
            {"case_id": preview},
            retryable=False,
        )
    return case_id


@dataclass(frozen=True)
class SourceLicense:
    license_id: str
    license_url: str
    attribution: str
    modification_note: str
    license_page: str


def _bbox_text(bbox: tuple[float, ...] | list[float]) -> str:
    parts: list[str] = []
    for value in bbox:
        number = float(value)
        parts.append(str(int(number)) if number.is_integer() else repr(number))
    return ",".join(parts)


def expand_bbox(bbox: tuple[float, ...] | list[float], margin_m: float) -> tuple[float, float, float, float]:
    """研究 bbox 外扩 margin 得到获取 bbox（障碍资料需要覆盖研究区外侧 margin）。"""

    if len(bbox) != 4:
        raise ValueError("bbox must have four values")
    minx, miny, maxx, maxy = (float(value) for value in bbox)
    margin = float(margin_m)
    return (minx - margin, miny - margin, maxx + margin, maxy + margin)


def _cityjson_items_url(bbox: tuple[float, ...] | list[float], *, limit: int = 1000) -> str:
    return f"https://api.3dbag.nl/collections/pand/items?bbox={_bbox_text(bbox)}&limit={limit}"


@dataclass(frozen=True)
class CaseSpec:
    case_family: str
    case_type: CaseType
    capabilities: tuple[Capability, ...]
    bbox_rd: tuple[float, float, float, float]
    margin_m: float
    product_year: int
    cityjson_files: tuple[str, ...]
    population_file: str
    weather_file: str
    provenance_files: tuple[str, ...]
    evidence_checked_on: str
    weather_request_url: str
    licenses: tuple[tuple[str, SourceLicense], ...]

    # 向后兼容别名：bbox_rd 是研究 bbox（契约/清单字段）。
    @property
    def research_bbox_rd(self) -> tuple[float, float, float, float]:
        return tuple(float(value) for value in self.bbox_rd)  # type: ignore[return-value]

    @property
    def fetch_bbox_rd(self) -> tuple[float, float, float, float]:
        """向来源请求障碍资料（CityJSON）时使用的获取 bbox：研究 bbox 外扩 margin_m。"""

        return expand_bbox(self.research_bbox_rd, self.margin_m)

    @property
    def cityjson_start_url(self) -> str:
        """CityJSON 首页请求 URL，始终由获取 bbox 推导，避免声明与请求不一致。"""

        return _cityjson_items_url(self.fetch_bbox_rd)

    def license_for(self, role: str) -> SourceLicense:
        for key, value in self.licenses:
            if key == role:
                return value
        raise LowairError(ErrorCode.VALIDATION_ERROR, f"no license configured for role {role}", {"role": role})


LICENSE_3DBAG = SourceLicense(
    license_id="CC-BY-4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    attribution="© 3DBAG by tudelft3d and 3DGI",
    modification_note="分页合并、逐页 transform 还原、LoD0 轮廓提取与字段筛选；原始响应原样保留在 raw/",
    license_page="https://docs.3dbag.nl/en/copyright/",
)

LICENSE_CBS = SourceLicense(
    license_id="CC-BY-4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    attribution="CBS Vierkant 100m (vierkant100) via PDOK (api.pdok.nl)",
    modification_note="CRS84→EPSG:28992 投影、bbox 面积裁剪、unknown 代码保留；原始响应原样保留在 raw/",
    license_page="https://api.pdok.nl/cbs/vierkantstatistieken100m/ogc/v1?f=json",
)

LICENSE_OPEN_METEO = SourceLicense(
    license_id="CC-BY-4.0",
    license_url="https://creativecommons.org/licenses/by/4.0/",
    attribution="Weather data by Open-Meteo.com (ERA5 historical archive)",
    modification_note="小时序列聚合为固定时段快照（风速取最大值）；原始响应原样保留在 raw/",
    license_page="https://open-meteo.com/en/terms",
)

DELFT_500M = CaseSpec(
    case_family="delft_500m",
    case_type=CaseType.DELFT_URBAN,
    capabilities=(Capability.URBAN_ROUTING, Capability.SITING, Capability.SIMULATION),
    bbox_rd=(84000.0, 446750.0, 84500.0, 447250.0),
    margin_m=30.0,
    product_year=2024,
    cityjson_files=(
        "delft_500m_buildings.json",
        *(f"delft_500m_page_{index:02d}.json" for index in range(1, 17)),
    ),
    population_file="delft_500m_population.json",
    weather_file="delft_weather_sample.json",
    provenance_files=(
        "delft_500m_source_probe.json",
        "supplementary_source_probe.json",
        "cbs_collection_metadata.json",
    ),
    evidence_checked_on="2026-12-14",
    weather_request_url=(
        "https://archive-api.open-meteo.com/v1/archive?latitude=52.01&longitude=4.36"
        "&start_date=2024-06-01&end_date=2024-06-01"
        "&hourly=temperature_2m,precipitation,wind_speed_10m&models=era5&wind_speed_unit=ms&timezone=UTC"
    ),
    licenses=(
        ("cityjson", LICENSE_3DBAG),
        ("population", LICENSE_CBS),
        ("weather", LICENSE_OPEN_METEO),
    ),
)

# 由 2026-12-14 真实下载确定：首页 delft_1km_buildings.json + delft_1km_page_01..71 共 72 页，
# numberMatched=7117 CityObjects；末页（offset=7101）无 rel=next。构建时 _load_pages 仍会核验缺页/多页/末页 next。
DELFT_1KM_PAGE_COUNT = 72


def _delft_1km_cityjson_files(page_count: int) -> tuple[str, ...]:
    """共 ``page_count`` 页：首页 ``delft_1km_buildings.json`` + ``delft_1km_page_01..``。"""

    return (
        "delft_1km_buildings.json",
        *(f"delft_1km_page_{index:02d}.json" for index in range(1, page_count)),
    )


DELFT_1KM = CaseSpec(
    case_family="delft_1km",
    case_type=CaseType.DELFT_URBAN,
    capabilities=(Capability.URBAN_ROUTING, Capability.SITING, Capability.SIMULATION),
    bbox_rd=(84000.0, 446750.0, 85000.0, 447750.0),
    margin_m=30.0,
    product_year=2024,
    cityjson_files=_delft_1km_cityjson_files(DELFT_1KM_PAGE_COUNT),
    population_file="delft_1km_population.json",
    weather_file="delft_weather_sample.json",
    provenance_files=("online_source_probe.json",),
    evidence_checked_on="2026-12-14",
    weather_request_url=(
        "https://archive-api.open-meteo.com/v1/archive?latitude=52.01&longitude=4.36"
        "&start_date=2024-06-01&end_date=2024-06-01"
        "&hourly=temperature_2m,precipitation,wind_speed_10m&models=era5&wind_speed_unit=ms&timezone=UTC"
    ),
    licenses=(
        ("cityjson", LICENSE_3DBAG),
        ("population", LICENSE_CBS),
        ("weather", LICENSE_OPEN_METEO),
    ),
)

# 由 2026-12-14/15 真实下载确定：首页 delft_2km_buildings.json + delft_2km_page_01..227 共 228 页，
# numberMatched=22789 CityObjects；末页（offset=22701，44 Feature）无 rel=next。构建时 _load_pages 仍会核验缺页/多页/末页 next。
DELFT_2KM_PAGE_COUNT = 228


def _delft_2km_cityjson_files(page_count: int) -> tuple[str, ...]:
    """共 ``page_count`` 页：首页 ``delft_2km_buildings.json`` + ``delft_2km_page_01..``。"""

    return (
        "delft_2km_buildings.json",
        *(f"delft_2km_page_{index:02d}.json" for index in range(1, page_count)),
    )


DELFT_2KM = CaseSpec(
    case_family="delft_2km",
    case_type=CaseType.DELFT_URBAN,
    capabilities=(Capability.URBAN_ROUTING, Capability.SITING, Capability.SIMULATION),
    bbox_rd=(84000.0, 446500.0, 86000.0, 448500.0),
    margin_m=30.0,
    product_year=2024,
    cityjson_files=_delft_2km_cityjson_files(DELFT_2KM_PAGE_COUNT),
    population_file="delft_2km_population.json",
    weather_file="delft_weather_sample.json",
    provenance_files=("online_source_probe.json",),
    evidence_checked_on="2026-12-14",
    weather_request_url=(
        "https://archive-api.open-meteo.com/v1/archive?latitude=52.01&longitude=4.36"
        "&start_date=2024-06-01&end_date=2024-06-01"
        "&hourly=temperature_2m,precipitation,wind_speed_10m&models=era5&wind_speed_unit=ms&timezone=UTC"
    ),
    licenses=(
        ("cityjson", LICENSE_3DBAG),
        ("population", LICENSE_CBS),
        ("weather", LICENSE_OPEN_METEO),
    ),
)

CASE_SPECS: dict[str, CaseSpec] = {
    DELFT_500M.case_family: DELFT_500M,
    DELFT_1KM.case_family: DELFT_1KM,
    DELFT_2KM.case_family: DELFT_2KM,
}


def _dump(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _atomic_rename(temp_dir: Path, final_dir: Path, *, attempts: int = 12, delay_s: float = 0.5) -> None:
    """临时目录 → 最终目录的原子改名。

    Windows 上刚写入的大目录可能被杀毒/索引等短暂占用，改名偶发 PermissionError（WinError 5/32）；
    做有限次退避重试；若目标已存在或重试耗尽则抛出原错误（绝不覆盖已有版本目录）。
    """

    for attempt in range(attempts):
        try:
            os.rename(temp_dir, final_dir)
            return
        except PermissionError:
            if final_dir.exists() or attempt + 1 >= attempts:
                raise
            time.sleep(delay_s)


def _probe_records(cache: Path, spec: CaseSpec) -> dict[str, dict[str, Any]]:
    """读取探针记录：规格内清单 + 缓存目录里所有 ``*_source_probe.json``（在线刷新会写新的）。"""

    names: list[str] = []
    for name in list(spec.provenance_files) + sorted(path.name for path in cache.glob("*_source_probe.json")):
        if name not in names:
            names.append(name)
    records: dict[str, dict[str, Any]] = {}
    for name in names:
        path = cache / name
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_bytes())
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else data.get("results", []) if isinstance(data, dict) else []
        for item in items:
            if isinstance(item, dict) and item.get("file"):
                records.setdefault(str(item["file"]), {**item, "_probe_file": name})
    return records


def _probe_name(record: dict[str, Any] | None, default: str = "not_recorded_in_cache") -> str:
    if record:
        return str(record.get("_probe_file") or "probe_record")
    return default


def _retrieved(record: dict[str, Any] | None, fallback_date: str) -> tuple[str, str, str]:
    """原始响应的取回时间：在线刷新记录含精确 UTC；离线缓存只有 02 规范核验日期。"""

    if record and record.get("retrieved_utc"):
        return str(record["retrieved_utc"]), "second", _probe_name(record)
    return (
        fallback_date,
        "date",
        "02 规范核验日期（缓存响应与探针记录均未保存精确 UTC 时刻）",
    )


def _self_link(page: cityjson.CityJsonPage) -> str | None:
    for link in page.data.get("links", []) or []:
        if isinstance(link, dict) and link.get("rel") == "self":
            href = link.get("href")
            return str(href) if href else None
    return None


def _load_pages(cache: Path, spec: CaseSpec) -> tuple[list[cityjson.CityJsonPage], list[str]]:
    missing = [name for name in spec.cityjson_files if not (cache / name).is_file()]
    if missing:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "cached CityJSON pages are missing",
            {"missing": missing, "cache_dir": str(cache)},
        )
    declared = set(spec.cityjson_files)
    extras = sorted(
        path.name
        for path in cache.glob(f"{spec.case_family}_page_*.json")
        if path.name not in declared
    )
    if extras:
        # 缓存里的分页比规格声明的多：宁可报 PARTIAL_DATA，也不静默忽略多出来的页面。
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "cache contains CityJSON pages that are not declared by the case spec",
            {"extra_pages": extras, "case_family": spec.case_family, "cache_dir": str(cache)},
        )
    pages = [cityjson.read_page(cache / name) for name in spec.cityjson_files]
    warnings: list[str] = []
    for index in range(len(pages) - 1):
        expected = cityjson.next_link(pages[index])
        actual = _self_link(pages[index + 1])
        if expected is not None and actual is not None and expected != actual:
            warnings.append(f"第 {index + 2} 页 self 链接与上一页 next 链接不一致：{actual} != {expected}")
    trailing_next = cityjson.next_link(pages[-1])
    if trailing_next:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "cached CityJSON pages are truncated: the last page still has rel=next",
            {"last_page": spec.cityjson_files[-1], "next": trailing_next},
        )
    return pages, warnings


def _verify_cached_file(path: Path, record: dict[str, Any] | None) -> tuple[str, int]:
    digest = file_sha256(path)
    size = path.stat().st_size
    if record is None:
        return digest, size
    expected_sha = record.get("sha256")
    if expected_sha and expected_sha != digest:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            f"cached file {path.name} does not match the recorded sha256",
            {"file": path.name, "expected": expected_sha, "actual": digest},
        )
    expected_bytes = record.get("bytes")
    if expected_bytes is not None and int(expected_bytes) != size:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            f"cached file {path.name} does not match the recorded byte count",
            {"file": path.name, "expected": expected_bytes, "actual": size},
        )
    return digest, size


def _license_files(spec: CaseSpec) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for role, license_info in spec.licenses:
        filename = f"licenses/{role}_{license_info.license_id}.txt"
        entries.append(
            {
                "role": role,
                "license_id": license_info.license_id,
                "license_url": license_info.license_url,
                "license_page": license_info.license_page,
                "attribution": license_info.attribution,
                "modification_note": license_info.modification_note,
                "path": filename,
            }
        )
    return entries


def _write_license_text(target: Path, entry: dict[str, Any]) -> None:
    text = "\n".join(
        [
            f"数据角色: {entry['role']}",
            f"许可: {entry['license_id']}",
            f"许可链接: {entry['license_url']}",
            f"来源说明页: {entry['license_page']}",
            f"署名要求: {entry['attribution']}",
            f"本包修改说明: {entry['modification_note']}",
            "",
            "说明: 许可全文未随包离线缓存（构建过程不联网），以 license_url 为准。",
            "本文件由 lowair.case_bundles.builder 生成，用于随包携带署名与许可标识。",
            "",
        ]
    )
    path = target / entry["path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _building_features(normalization: BuildingNormalization) -> list[dict[str, Any]]:
    features: list[dict[str, Any]] = []
    for building in normalization.buildings:
        info = normalization.sources[building.building_id]
        features.append(
            {
                "type": "Feature",
                "id": building.building_id,
                "geometry": {
                    "type": building.footprint_rd.type,
                    "coordinates": building.footprint_rd.coordinates,
                },
                "properties": {
                    "building_id": building.building_id,
                    "source_feature_id": building.source_feature_id,
                    "ground_nap_m": building.ground_nap_m,
                    "roof_max_nap_m": building.roof_max_nap_m,
                    "source_year": building.source_year,
                    "quality_flags": list(building.quality_flags),
                    "child_ids": list(info.child_ids),
                    "source_page": info.page_id,
                    "source_attributes": info.attributes,
                },
            }
        )
    return features


def _cell_features(normalization: CellNormalization) -> list[dict[str, Any]]:
    features: list[dict[str, Any]] = []
    for cell in normalization.cells:
        features.append(
            {
                "type": "Feature",
                "id": cell.cell_id,
                "geometry": {"type": cell.polygon_rd.type, "coordinates": cell.polygon_rd.coordinates},
                "properties": {
                    "cell_id": cell.cell_id,
                    "year": cell.year,
                    "population_count": cell.population_count,
                    "housing_count": cell.housing_count,
                    "unknown_fields": list(cell.unknown_fields),
                    "clip_fraction": cell.clip_fraction,
                    "demand_weight": cell.demand_weight,
                    "receiver_id": cell.receiver_id,
                },
            }
        )
    return features


def _bbox_contains(
    outer: tuple[float, ...] | list[float],
    inner: tuple[float, ...] | list[float],
    *,
    tolerance: float = 1e-6,
) -> bool:
    return (
        float(outer[0]) <= float(inner[0]) + tolerance
        and float(outer[1]) <= float(inner[1]) + tolerance
        and float(outer[2]) >= float(inner[2]) - tolerance
        and float(outer[3]) >= float(inner[3]) - tolerance
    )


def _parse_bbox_param(url: str | None) -> tuple[float, float, float, float] | None:
    if not url:
        return None
    try:
        values = parse_qs(urlsplit(str(url)).query).get("bbox")
    except ValueError:
        return None
    if not values:
        return None
    parts = values[0].split(",")
    if len(parts) != 4:
        return None
    try:
        numbers = tuple(float(part) for part in parts)
    except ValueError:
        return None
    if not all(math.isfinite(number) for number in numbers):
        return None
    return numbers  # type: ignore[return-value]


def _rounded_bbox(bbox: tuple[float, ...] | list[float] | None) -> list[float] | None:
    if bbox is None:
        return None
    return [round(float(value), 6) for value in bbox]


def _buildings_bounds(buildings: list[Any]) -> tuple[float, float, float, float] | None:
    from shapely.geometry import shape  # noqa: PLC0415 - 仅在构建时使用

    minx = miny = float("inf")
    maxx = maxy = float("-inf")
    found = False
    for building in buildings:
        geometry = building.footprint_rd
        bounds = shape({"type": geometry.type, "coordinates": geometry.coordinates}).bounds
        if not bounds or not all(math.isfinite(value) for value in bounds):
            continue
        found = True
        minx = min(minx, float(bounds[0]))
        miny = min(miny, float(bounds[1]))
        maxx = max(maxx, float(bounds[2]))
        maxy = max(maxy, float(bounds[3]))
    if not found:
        return None
    return (minx, miny, maxx, maxy)


def _obstacle_coverage(
    pages: list[cityjson.CityJsonPage],
    probe: dict[str, dict[str, Any]],
    spec: CaseSpec,
    buildings: BuildingNormalization,
) -> dict[str, Any]:
    """校验障碍资料（CityJSON 建筑轮廓）覆盖研究 bbox 及外扩 margin 的情况。

    结果写入 manifest/quality.json 的 ``bbox_coverage``，不满足时以明确 warning 记录，
    不静默；允许稀疏/无建筑区域仅告警而不硬失败。
    """

    research = [float(value) for value in spec.research_bbox_rd]
    fetch = [float(value) for value in spec.fetch_bbox_rd]
    declared: list[float] | None = None
    declared_source: str | None = None
    for page in pages:
        parsed = _parse_bbox_param(_self_link(page))
        if parsed is not None:
            declared = [round(float(value), 6) for value in parsed]
            declared_source = "response.links[rel=self]"
            break
    if declared is None:
        first_record = probe.get(spec.cityjson_files[0]) if spec.cityjson_files else None
        if isinstance(first_record, dict):
            parsed = _parse_bbox_param(str(first_record.get("url") or ""))
            if parsed is not None:
                declared = [round(float(value), 6) for value in parsed]
                declared_source = _probe_name(first_record)

    bounds = _buildings_bounds(buildings.buildings)
    bounds_list = _rounded_bbox(bounds)
    research_covered = bounds is not None and _bbox_contains(bounds, research)
    fetch_covered = bounds is not None and _bbox_contains(bounds, fetch)
    coverage_warnings: list[str] = []

    if declared is not None:
        if not _bbox_contains(declared, research):
            coverage_warnings.append(
                f"CityJSON 响应声明的获取 bbox {declared} 未覆盖研究 bbox {research}"
            )
        elif not _bbox_contains(declared, fetch):
            coverage_warnings.append(
                f"CityJSON 获取 bbox {declared} 未覆盖研究 bbox 外扩 margin_m={spec.margin_m:g} "
                f"的获取 bbox {[round(value, 6) for value in fetch]}；外扩 margin 内障碍资料可能不完整"
            )

    if bounds is None:
        status = "no_buildings"
        coverage_warnings.append(
            f"障碍资料（CityJSON 建筑轮廓）为空，无法覆盖研究 bbox {research} 与外扩获取 bbox "
            f"{[round(value, 6) for value in fetch]}"
        )
    elif not research_covered:
        status = "incomplete"
        coverage_warnings.append(
            f"障碍资料（CityJSON 建筑轮廓）范围 {bounds_list} 未覆盖研究 bbox {research}"
        )
    elif not fetch_covered:
        status = "margin_incomplete"
        coverage_warnings.append(
            f"障碍资料（CityJSON 建筑轮廓）范围 {bounds_list} 未覆盖研究 bbox 外扩 margin_m={spec.margin_m:g} "
            f"的获取 bbox {[round(value, 6) for value in fetch]}；margin 内障碍可能不完整"
        )
    else:
        status = "complete"

    return {
        "research_bbox_rd": research,
        "fetch_bbox_rd": [round(float(value), 6) for value in fetch],
        "declared_fetch_bbox_rd": declared,
        "declared_fetch_bbox_source": declared_source,
        "buildings_bounds_rd": bounds_list,
        "research_bbox_covered": bool(research_covered),
        "fetch_bbox_covered": bool(fetch_covered),
        "status": status,
        "warnings": coverage_warnings,
    }


def _quality_summary(
    buildings: BuildingNormalization,
    cells: CellNormalization,
    warnings: list[str],
) -> QualitySummary:
    return QualitySummary(
        building_count=len(buildings.buildings),
        rejected_building_count=buildings.rejected_count,
        roof_face_count=0,
        site_candidate_count=0,
        demand_cell_count=len(cells.cells),
        unknown_population_cell_count=cells.unknown_population_count,
        no_receiver_cell_count=0,
        missing_height_count=buildings.missing_height_count,
        duplicate_feature_count=buildings.duplicate_building_count,
        partial=False,
        warnings=warnings,
    )


def _counts(buildings: BuildingNormalization, cells: CellNormalization) -> dict[str, Any]:
    return {
        "cityjson_pages": buildings.page_count,
        "cityjson_features": buildings.feature_count,
        "city_objects": buildings.city_object_count,
        "building_city_objects": buildings.building_object_count,
        "building_part_city_objects": buildings.building_part_object_count,
        "other_city_objects": buildings.other_object_count,
        "unique_building_ids": buildings.unique_building_id_count,
        "duplicate_building_ids": buildings.duplicate_building_count,
        "rejected_buildings": buildings.rejected_count,
        "buildings_in_bundle": len(buildings.buildings),
        "buildings_inside_bbox": buildings.inside_bbox_count,
        "buildings_margin_only": buildings.margin_count,
        "buildings_outside_bbox_margin": buildings.outside_count,
        "missing_height_buildings": buildings.missing_height_count,
        "grid_cells_enumerated": cells.grid_cell_count,
        "cbs_cells_returned": cells.returned_cell_count,
        "cbs_cells_used": cells.used_cell_count,
        "cbs_cells_outside_bbox": cells.outside_cell_count,
        "cells_in_bundle": len(cells.cells),
        "cells_no_data": cells.no_data_cell_count,
        "cells_unknown_population": cells.unknown_population_count,
        "cells_unknown_housing": cells.unknown_housing_count,
        "cells_with_special_codes": cells.special_code_cell_count,
        "duplicate_cbs_cells": cells.duplicate_cell_count,
        "clipped_cells": cells.clipped_cell_count,
        "total_clip_area_m2": cells.total_clip_area_m2,
        "bbox_area_m2": cells.bbox_area_m2,
        "total_demand_weight": cells.total_demand_weight,
    }


def _processing(spec: CaseSpec) -> dict[str, Any]:
    return {
        "bbox_rd": list(spec.research_bbox_rd),
        "research_bbox_rd": list(spec.research_bbox_rd),
        "fetch_bbox_rd": [round(float(value), 6) for value in spec.fetch_bbox_rd],
        "margin_m": spec.margin_m,
        "footprint_lod": "0",
        "building_count_rule": "只计 Building CityObject；BuildingPart 永不单独计栋，也不与父对象重复计数",
        "dedupe_rule": "按 Building ID 跨页去重，保留首次出现；重复数量单独记录",
        "page_transform_rule": "每页独立应用 metadata.transform（scale/translate）；禁止把首页 transform 套给其他页",
        "height_rule": "roof_max_nap_m=b3_h_dak_max，ground_nap_m=b3_h_maaiveld；缺失保留并标记 MISSING_HEIGHT，绝不当作 0 m",
        "quality_flags_rule": "b3_kwaliteitsindicator / b3_nodata_fractie_* / b3_pw_onvoldoende 派生固定顺序标记",
        "bbox_rule": "research_bbox_rd 为研究区；障碍资料（CityJSON）按 fetch_bbox_rd = research_bbox_rd 外扩 margin_m 请求；保留与研究 bbox 外扩 margin_m 相交的全部建筑",
        "population_fetch_bbox_rule": "CBS 人口网格按 research_bbox_rd 请求（研究区内 100 m 网格）；获取 bbox 仅对障碍资料外扩",
        "cell_rule": "面积裁剪：clip_fraction = 源网格与 bbox 交集面积 / 源网格面积；demand_weight = population_count × clip_fraction",
        "cell_uniform_assumption": UNIFORM_ASSUMPTION,
        "cell_polygon_rule": "polygon_rd 为源网格完整几何，不做几何裁剪；bbox 内份额由 clip_fraction 表达",
        "special_code_rule": "负值（-99995/-99997 等）不是 0：population_count/housing_count 置 null，原值记入 unknown_fields",
        "missing_cell_rule": "按 RD 100 m 网格枚举 bbox；无返回数据的网格生成 unknown_fields=['no_data']、demand_weight=0.0 的显式 unknown 网格",
        "unknown_weight_rule": "unknown 人口的 demand_weight 只能取 0.0（契约要求有限浮点），但必须按 unknown_fields 处理，不得视为零需求",
        "year_rule": f"核验每条 jaarcode == {spec.product_year}，不符直接报错",
        "weather_aggregation": {
            "wind_speed_mps": WIND_AGGREGATION,
            "precipitation_mm": PRECIPITATION_AGGREGATION,
            "temperature_c": TEMPERATURE_AGGREGATION,
        },
        "crs_rule": "计算平面 EPSG:28992（RD New，米）；三维源 EPSG:7415（水平 RD New + 垂直 NAP）；normalized/*.geojson 为 RD 中间件，显式非 RFC7946",
        "time_rule": "UTC 存储；界面 Europe/Amsterdam 由接口/前端处理夏令时",
    }


def build_bundle(
    spec: CaseSpec,
    *,
    case_id: str,
    version: int,
    cache_dir: Path,
    bundle_root: Path,
) -> Path:
    """构建并原子落盘一个不可变案例包，返回最终目录。"""

    cache = Path(cache_dir)
    root = Path(bundle_root)
    validate_case_id(case_id)
    root.mkdir(parents=True, exist_ok=True)
    final_dir = root / case_id
    if final_dir.exists():
        raise LowairError(
            ErrorCode.CONFLICT,
            f"bundle directory already exists and must never be overwritten: {final_dir}",
            {"case_id": case_id, "path": str(final_dir)},
        )

    probe = _probe_records(cache, spec)
    pages, page_warnings = _load_pages(cache, spec)

    population_path = cache / spec.population_file
    weather_path = cache / spec.weather_file
    missing = [str(path.name) for path in (population_path, weather_path) if not path.is_file()]
    if missing:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "cached population/weather inputs are missing",
            {"missing": missing, "cache_dir": str(cache)},
        )

    buildings = normalize_buildings_detailed(pages, spec.bbox_rd, margin_m=spec.margin_m)
    number_matched = pages[0].number_matched
    warnings: list[str] = list(page_warnings) + list(buildings.warnings)
    if number_matched is not None and buildings.city_object_count < int(number_matched):
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "cached pages contain fewer CityObjects than numberMatched",
            {
                "city_objects": buildings.city_object_count,
                "number_matched": int(number_matched),
                "pages": len(pages),
            },
        )
    if number_matched is not None and buildings.city_object_count > int(number_matched):
        warnings.append(
            f"CityObject 数 {buildings.city_object_count} 多于首页 numberMatched {int(number_matched)}，需人工复核"
        )

    collection = cbs_source.read_collection(population_path)
    cells = normalize_cells_detailed(collection, spec.bbox_rd, expected_year=spec.product_year)
    warnings.extend(cells.warnings)

    coverage = _obstacle_coverage(pages, probe, spec, buildings)
    warnings.extend(coverage["warnings"])

    weather_record = probe.get(spec.weather_file, {})
    raw_weather = weather_source.read_sample(
        weather_path,
        request_url=str(weather_record.get("url")) if weather_record.get("url") else None,
    )
    weather = normalize_weather(raw_weather)
    warnings.extend(weather.warnings)

    warnings.append(
        "roof_face_count / site_candidate_count / no_receiver_cell_count 由后续模块派生，本数据包不含，取 0 不代表不存在"
    )

    temp_dir = root / f".tmp_{case_id}_{uuid.uuid4().hex}"
    try:
        temp_dir.mkdir(parents=True, exist_ok=False)
        _write_bundle(
            temp_dir,
            spec=spec,
            case_id=case_id,
            version=version,
            cache=cache,
            pages=pages,
            probe=probe,
            buildings=buildings,
            cells=cells,
            weather=weather,
            collection=collection,
            coverage=coverage,
            warnings=warnings,
        )
        _atomic_rename(temp_dir, final_dir)
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return final_dir


def _write_bundle(
    target: Path,
    *,
    spec: CaseSpec,
    case_id: str,
    version: int,
    cache: Path,
    pages: list[cityjson.CityJsonPage],
    probe: dict[str, dict[str, Any]],
    buildings: BuildingNormalization,
    cells: CellNormalization,
    weather: WeatherNormalization,
    collection: cbs_source.CbsCollection,
    coverage: dict[str, Any],
    warnings: list[str],
) -> None:
    raw_dir = target / "raw"
    normalized_dir = target / "normalized"
    raw_dir.mkdir(parents=True, exist_ok=True)
    normalized_dir.mkdir(parents=True, exist_ok=True)
    (target / "computational").mkdir(parents=True, exist_ok=True)

    raw_entries: list[dict[str, Any]] = []
    request_records: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    # --- raw: CityJSON 分页 ---
    for index, page in enumerate(pages):
        name = spec.cityjson_files[index]
        source_path = cache / name
        record = probe.get(name)
        digest, size = _verify_cached_file(source_path, record)
        shutil.copyfile(source_path, raw_dir / name)
        url = _self_link(page) or (str(record.get("url")) if record and record.get("url") else None)
        url_source = "response.links[rel=self]" if _self_link(page) else "probe_record"
        status = record.get("status") if record else None
        retrieved_utc, retrieved_precision, retrieved_source = _retrieved(record, spec.evidence_checked_on)
        entry = {
            "raw_path": f"raw/{name}",
            "role": "cityjson_page",
            "page_index": index,
            "url": url,
            "url_source": url_source,
            "retrieved_utc": retrieved_utc,
            "retrieved_utc_precision": retrieved_precision,
            "retrieved_utc_source": retrieved_source,
            "http_status": status,
            "http_status_source": _probe_name(record),
            "bytes": size,
            "sha256": digest,
        }
        raw_entries.append(entry)
        request_records.append(entry)
        license_info = spec.license_for("cityjson")
        sources.append(
            {
                "source_id": f"3dbag_pand_page_{index + 1:02d}",
                "role": "cityjson_page",
                "url": url or "",
                "license_id": license_info.license_id,
                "license_url": license_info.license_url,
                "attribution": license_info.attribution,
                "retrieved_utc": retrieved_utc,
                "product_year": None,
                "crs": "EPSG:7415",
                "vertical_datum": "NAP",
                "sha256": digest,
                "bytes": size,
                "notes": "b3_pw_datum 为逐栋产品年份；原始响应为分页 CityJSON",
            }
        )

    # --- raw: 人口 ---
    population_name = spec.population_file
    population_path = cache / population_name
    population_record = probe.get(population_name)
    digest, size = _verify_cached_file(population_path, population_record)
    shutil.copyfile(population_path, raw_dir / population_name)
    population_url = str(population_record.get("url")) if population_record and population_record.get("url") else None
    entry = {
        "raw_path": f"raw/{population_name}",
        "role": "population",
        "page_index": None,
        "url": population_url,
        "url_source": _probe_name(population_record) if population_url else "not_recorded_in_cache",
        "retrieved_utc": collection.timestamp_utc or spec.evidence_checked_on,
        "retrieved_utc_precision": "second" if collection.timestamp_utc else "date",
        "retrieved_utc_source": "response.timeStamp" if collection.timestamp_utc else "02 规范核验日期",
        "http_status": population_record.get("status") if population_record else None,
        "http_status_source": _probe_name(population_record),
        "bytes": size,
        "sha256": digest,
    }
    raw_entries.append(entry)
    request_records.append(entry)
    license_info = spec.license_for("population")
    sources.append(
        {
            "source_id": f"cbs_vierkant100_{spec.product_year}",
            "role": "population",
            "url": population_url or "",
            "license_id": license_info.license_id,
            "license_url": license_info.license_url,
            "attribution": license_info.attribution,
            "retrieved_utc": collection.timestamp_utc or spec.evidence_checked_on,
            "product_year": spec.product_year,
            "crs": "EPSG:4326",
            "vertical_datum": None,
            "sha256": digest,
            "bytes": size,
            "notes": "响应为 OGC CRS84；存储 CRS 为 EPSG:28992，本包已投影回 RD New",
        }
    )

    # --- raw: 天气 ---
    weather_name = spec.weather_file
    weather_path = cache / weather_name
    weather_record = probe.get(weather_name)
    digest, size = _verify_cached_file(weather_path, weather_record)
    shutil.copyfile(weather_path, raw_dir / weather_name)
    weather_url = str(weather_record.get("url")) if weather_record and weather_record.get("url") else None
    weather_retrieved, weather_precision, weather_retrieved_source = _retrieved(weather_record, spec.evidence_checked_on)
    entry = {
        "raw_path": f"raw/{weather_name}",
        "role": "weather",
        "page_index": None,
        "url": weather_url,
        "url_source": _probe_name(weather_record) if weather_url else "not_recorded_in_cache",
        "retrieved_utc": weather_retrieved,
        "retrieved_utc_precision": weather_precision,
        "retrieved_utc_source": weather_retrieved_source,
        "http_status": weather_record.get("status") if weather_record else None,
        "http_status_source": _probe_name(weather_record),
        "bytes": size,
        "sha256": digest,
    }
    raw_entries.append(entry)
    request_records.append(entry)
    license_info = spec.license_for("weather")
    sources.append(
        {
            "source_id": "open_meteo_era5_archive",
            "role": "weather",
            "url": weather_url or "",
            "license_id": license_info.license_id,
            "license_url": license_info.license_url,
            "attribution": license_info.attribution,
            "retrieved_utc": weather_retrieved,
            "product_year": spec.product_year,
            "crs": "EPSG:4326",
            "vertical_datum": None,
            "sha256": digest,
            "bytes": size,
            "notes": "ERA5 历史再分析；返回网格点位置，不是请求点",
        }
    )

    # --- raw: 探针/集合元数据（保持包自洽） ---
    provenance_entries: list[dict[str, Any]] = []
    for name in spec.provenance_files:
        source_path = cache / name
        if not source_path.is_file():
            continue
        digest, size = _verify_cached_file(source_path, None)
        destination = raw_dir / "provenance" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, destination)
        provenance_entries.append(
            {
                "raw_path": f"raw/provenance/{name}",
                "role": "provenance",
                "bytes": size,
                "sha256": digest,
            }
        )

    _dump(raw_dir / "requests.json", {"requests": request_records})

    # --- normalized ---
    buildings_payload = {
        "type": "FeatureCollection",
        "crs_note": "EPSG:28992 RD New 米制中间件；显式非 RFC7946 交换文件",
        "vertical_datum": "NAP",
        "features": _building_features(buildings),
    }
    _dump(normalized_dir / "buildings.geojson", buildings_payload)

    cells_payload = {
        "type": "FeatureCollection",
        "crs_note": "EPSG:28992 RD New 米制中间件；显式非 RFC7946 交换文件",
        "features": _cell_features(cells),
    }
    _dump(normalized_dir / "demand_cells.geojson", cells_payload)

    _dump(normalized_dir / "weather.json", weather.record)

    normalized_files = {
        "buildings": normalized_dir / "buildings.geojson",
        "demand_cells": normalized_dir / "demand_cells.geojson",
        "weather": normalized_dir / "weather.json",
    }
    normalized_hashes = {name: file_sha256(path) for name, path in sorted(normalized_files.items())}
    normalized_sizes = {name: path.stat().st_size for name, path in sorted(normalized_files.items())}

    layers = {
        "buildings": {
            "path": "normalized/buildings.geojson",
            "format": "geojson",
            "crs": "EPSG:28992",
            "vertical_datum": "NAP",
            "feature_count": len(buildings.buildings),
            "bytes": normalized_sizes["buildings"],
            "sha256": normalized_hashes["buildings"],
            "notes": "RD New 米制中间件，非 RFC7946；对外 WGS84 图层由接口层重投影",
        },
        "demand_cells": {
            "path": "normalized/demand_cells.geojson",
            "format": "geojson",
            "crs": "EPSG:28992",
            "vertical_datum": None,
            "feature_count": len(cells.cells),
            "bytes": normalized_sizes["demand_cells"],
            "sha256": normalized_hashes["demand_cells"],
            "notes": "含显式 unknown 网格；demand_weight 为合成配送需求权重，非真实订单",
        },
        "weather": {
            "path": "normalized/weather.json",
            "format": "json",
            "crs": "EPSG:4326",
            "vertical_datum": None,
            "feature_count": 1,
            "bytes": normalized_sizes["weather"],
            "sha256": normalized_hashes["weather"],
            "notes": "固定时段快照 + 完整小时序列",
        },
    }

    license_entries = _license_files(spec)
    for entry in license_entries:
        _write_license_text(target, entry)

    counts = _counts(buildings, cells)
    processing = _processing(spec)
    quality = _quality_summary(buildings, cells, warnings)

    content_hash = stable_hash(
        {
            "raw_sha256": sorted(entry["sha256"] for entry in raw_entries),
            "provenance_sha256": sorted(entry["sha256"] for entry in provenance_entries),
            "normalized": normalized_hashes,
            "processing": processing,
            "counts": counts,
            "bbox_coverage": coverage,
            "data_identity": DATA_IDENTITY,
            "schema_version": SCHEMA_VERSION,
        }
    )

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "case_id": case_id,
        "case_family": spec.case_family,
        "case_version": version,
        "case_type": spec.case_type.value,
        "bbox_rd": list(spec.bbox_rd),
        "research_bbox_rd": list(spec.research_bbox_rd),
        "fetch_bbox_rd": [round(float(value), 6) for value in spec.fetch_bbox_rd],
        "bbox_coverage": coverage,
        "data_identity": DATA_IDENTITY,
        "capabilities": [capability.value for capability in spec.capabilities],
        "product_year": spec.product_year,
        "generator": GENERATOR,
        "sources": sources,
        "raw_files": raw_entries,
        "provenance_files": provenance_entries,
        "layers": layers,
        "processing": processing,
        "counts": counts,
        "licenses": license_entries,
        "derived_dependencies": [
            "roof_candidates / receivers 由 roofs/receivers 模块从 raw/ 的 BuildingPart LoD2.2 派生，不在本包内",
            "demand_weight 是人口加权的合成配送需求，不是真实订单；任务集由 simulation 模块另行派生",
            "normalized/*.geojson 为 RD New 中间件；对外 WGS84 图层由接口层重投影",
            "computational/ 保留为空：案例包不可变，派生网格与 source_ids 写入 runs/ 目录",
            "quality.json 中 roof_face_count / site_candidate_count / no_receiver_cell_count 由后续模块填写",
        ],
        "content_hash": content_hash,
    }

    bundle_hash = stable_hash(manifest, normalized_hashes)
    manifest["bundle_hash"] = bundle_hash

    _dump(target / "manifest.json", manifest)
    _dump(
        target / "quality.json",
        {
            "summary": quality.model_dump(mode="json"),
            "counts": counts,
            "bbox_coverage": coverage,
            "unknown_cells": cells.unknown_fields,
            "rejected_buildings": buildings.rejected,
            "warnings": warnings,
        },
    )
