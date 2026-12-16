"""``DataService`` 协议实现（模块级函数）。

- ``list_cases`` 扫描 ``data/case_bundles/*/manifest.json``；其他案例类型（如后续加入的
  ``amazon_validation``）只要写出同构 manifest 就能被发现，无需改代码。
- ``prepare_case`` 默认**只读缓存、绝不联网**；``refresh=True`` 产生新版本目录，永不覆盖旧包。
  在线抓取是独立的显式步骤（``refresh_sources``），``prepare_case(..., online=True)`` 才会调用它。
- ``load_*`` 全部走本地文件，断网可用。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..hashing import file_sha256, stable_hash
from ..schemas.api import CaseSummary, PrepareRunRequest
from ..schemas.common import ErrorCode, LowairError
from ..schemas.objects import (
    Building,
    CaseBundle,
    DemandCell,
    QualitySummary,
    RdGeometry,
    SourceManifest,
    WeatherSnapshot,
)
from ..sources import cbs as cbs_source
from ..sources import download as download_source
from . import paths as bundle_paths
from .builder import CASE_SPECS, CaseSpec, build_bundle, validate_case_id

MANIFEST_NAME = "manifest.json"
QUALITY_NAME = "quality.json"
BUILDINGS_PATH = "normalized/buildings.geojson"
CELLS_PATH = "normalized/demand_cells.geojson"
WEATHER_PATH = "normalized/weather.json"

DEFAULT_QUALITY = QualitySummary(
    building_count=0,
    rejected_building_count=0,
    roof_face_count=0,
    site_candidate_count=0,
    demand_cell_count=0,
    unknown_population_cell_count=0,
    no_receiver_cell_count=0,
    missing_height_count=0,
    duplicate_feature_count=0,
    partial=False,
)


def _spec_for(case_id: str) -> tuple[CaseSpec, str, int | None]:
    validate_case_id(case_id)
    family, version = bundle_paths.split_case_id(case_id)
    spec = CASE_SPECS.get(family)
    if spec is None:
        raise LowairError(
            ErrorCode.UNSUPPORTED_CAPABILITY,
            f"case family not supported by the data service: {family}",
            {"case_id": case_id, "supported": sorted(CASE_SPECS)},
        )
    return spec, family, version


def _contained_dir(case_id: str, root: Path | str | None = None) -> Path:
    """解析案例包目录并保证结果位于 bundle_root 之内（拒绝穿越/绝对路径/符号链接逃逸）。"""

    validate_case_id(case_id)
    base = bundle_paths.bundle_root(root).resolve()
    directory = base / case_id
    if directory.is_symlink():
        raise LowairError(
            ErrorCode.NOT_FOUND, f"case bundle not found: {case_id}", {"case_id": case_id}, retryable=False
        )
    try:
        resolved = directory.resolve()
    except OSError as error:
        raise LowairError(
            ErrorCode.NOT_FOUND, f"case bundle not found: {case_id}", {"case_id": case_id}, retryable=False
        ) from error
    if resolved.parent != base or resolved.name != case_id:
        raise LowairError(
            ErrorCode.NOT_FOUND, f"case bundle not found: {case_id}", {"case_id": case_id}, retryable=False
        )
    return resolved


def _contained_file(directory: Path, raw: Any, *, what: str, case_id: str) -> Path:
    """manifest 内的相对路径必须解析到案例包目录之内；错误消息不泄露绝对路径。"""

    def _reject() -> LowairError:
        return LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"unsafe {what} path in case manifest",
            {"case_id": case_id},
            retryable=False,
        )

    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise _reject()
    if raw.startswith(("/", "\\")) or ":" in raw:
        raise _reject()
    candidate = directory / raw
    try:
        resolved = candidate.resolve()
    except OSError as error:
        raise _reject() from error
    if resolved != directory and directory not in resolved.parents:
        raise _reject()
    return resolved


def _listed_case_dirs(root: Path | str | None = None) -> list[Path]:
    directories: list[Path] = []
    for directory in bundle_paths.list_case_dirs(root):
        try:
            safe = _contained_dir(directory.name, root)
        except LowairError:
            continue
        if safe == directory.resolve() and (safe / MANIFEST_NAME).is_file():
            directories.append(safe)
    return directories


def _read_manifest(case_id: str, root: Path | str | None = None) -> tuple[Path, dict[str, Any]]:
    directory = _contained_dir(case_id, root)
    manifest_path = directory / MANIFEST_NAME
    try:
        if manifest_path.is_symlink():
            raise LowairError(
                ErrorCode.NOT_FOUND,
                f"case bundle not found: {case_id}",
                {"case_id": case_id},
                retryable=False,
            )
        resolved_manifest = manifest_path.resolve()
    except OSError as error:
        raise LowairError(
            ErrorCode.NOT_FOUND,
            f"case bundle not found: {case_id}",
            {"case_id": case_id},
            retryable=False,
        ) from error
    if resolved_manifest.parent != directory or not manifest_path.is_file():
        raise LowairError(
            ErrorCode.NOT_FOUND,
            f"case bundle not found: {case_id}",
            {"case_id": case_id, "reason": "manifest_missing"},
        )
    try:
        data = json.loads(manifest_path.read_bytes())
    except json.JSONDecodeError as error:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"manifest is not valid JSON: {error}",
            {"case_id": case_id},
        ) from error
    if not isinstance(data, dict):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR, "manifest must be a JSON object", {"case_id": case_id}
        )
    return directory, data


def _summary_from_manifest(directory: Path, manifest: dict[str, Any]) -> CaseSummary:
    warnings: list[str] = []
    quality_payload = manifest.get("quality_summary")
    if not isinstance(quality_payload, dict):
        quality_path = directory / QUALITY_NAME
        if quality_path.is_file():
            try:
                quality_payload = json.loads(quality_path.read_bytes()).get("summary")
            except json.JSONDecodeError:
                quality_payload = None
    if not isinstance(quality_payload, dict):
        warnings.append("manifest 缺少 quality_summary，已使用零值占位（不代表该案例没有对象）")
        quality_payload = DEFAULT_QUALITY.model_dump(mode="json")
    else:
        quality_payload = dict(quality_payload)
    known = set(QualitySummary.model_fields)
    dropped = sorted(key for key in quality_payload if key not in known)
    if dropped:
        warnings.append(f"quality_summary 含未知字段，已忽略：{dropped}")
    quality_payload = {key: value for key, value in quality_payload.items() if key in known}
    existing_warnings = list(quality_payload.get("warnings", []))
    quality_payload["warnings"] = existing_warnings + warnings
    quality = QualitySummary(**quality_payload)

    data_identity = manifest.get("data_identity")
    if not isinstance(data_identity, str) or not data_identity:
        data_identity = "未声明数据身份（manifest 缺少 data_identity）"
    capabilities = manifest.get("capabilities") or []
    case_id = directory.name
    manifest_case_id = manifest.get("case_id")
    if manifest_case_id and manifest_case_id != case_id:
        quality = quality.model_copy(
            update={
                "warnings": quality.warnings
                + [f"manifest.case_id={manifest_case_id} 与目录名 {case_id} 不一致，按目录名发现"]
            }
        )
    bundle_hash = manifest.get("bundle_hash")
    if not isinstance(bundle_hash, str) or not bundle_hash:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"manifest without bundle_hash: {case_id}",
            {"case_id": case_id},
        )
    return CaseSummary(
        case_id=case_id,
        case_type=str(manifest.get("case_type", "")),
        schema_version=str(manifest.get("schema_version", "")),
        capabilities=[str(item) for item in capabilities],
        quality_summary=quality,
        bundle_hash=bundle_hash,
        data_identity=data_identity,
    )


def list_cases(*, root: Path | str | None = None) -> list[CaseSummary]:
    """发现 ``root/*/manifest.json``；任何案例类型只要写出同构 manifest 即可被发现。"""

    summaries: list[CaseSummary] = []
    for directory in _listed_case_dirs(root):
        manifest_path = directory / MANIFEST_NAME
        try:
            manifest = json.loads(manifest_path.read_bytes())
        except json.JSONDecodeError:
            continue
        if not isinstance(manifest, dict):
            continue
        try:
            summaries.append(_summary_from_manifest(directory, manifest))
        except (LowairError, ValueError):
            continue
    return summaries


def load_bundle(case_id: str, *, root: Path | str | None = None) -> CaseBundle:
    directory, manifest = _read_manifest(case_id, root)
    summary = _summary_from_manifest(directory, manifest)
    # 兼容两种键名：本构建器写 ``sources``；其他案例包可能直接写契约字段名 ``source_manifests``。
    raw_sources = manifest.get("sources")
    if raw_sources is None:
        raw_sources = manifest.get("source_manifests") or []
    sources = [SourceManifest(**_source_payload(item)) for item in raw_sources]
    bbox = manifest.get("bbox_rd")
    case_type = manifest.get("case_type")
    if not case_type:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"manifest without case_type: {case_id}",
            {"case_id": case_id},
        )
    return CaseBundle(
        case_id=directory.name,
        schema_version=str(manifest.get("schema_version", summary.schema_version)),
        case_type=case_type,
        bbox_rd=[float(value) for value in bbox] if bbox else None,
        source_manifests=sources,
        quality_summary=summary.quality_summary,
        capabilities=summary.capabilities,
        bundle_hash=summary.bundle_hash,
    )


def _source_payload(item: dict[str, Any]) -> dict[str, Any]:
    if not item.get("source_id"):
        raise LowairError(ErrorCode.VALIDATION_ERROR, "source manifest entry without source_id", {"entry": item})
    payload = {
        "source_id": item["source_id"],
        "url": item.get("url") or "",
        "license_id": item.get("license_id") or "",
        "license_url": item.get("license_url") or "",
        "attribution": item.get("attribution") or "",
        "retrieved_utc": item.get("retrieved_utc") or "",
        "product_year": item.get("product_year"),
        "crs": item.get("crs") or "",
        "vertical_datum": item.get("vertical_datum"),
        "sha256": item.get("sha256") or "",
        "bytes": int(item.get("bytes") or 0),
    }
    if item.get("notes"):
        payload["notes"] = item["notes"]
    return payload


def _layer_path(directory: Path, manifest: dict[str, Any], layer: str, default: str) -> Path:
    layers = manifest.get("layers") or {}
    entry = layers.get(layer) or {}
    raw = entry.get("path") if isinstance(entry, dict) else None
    return _contained_file(
        directory,
        raw if isinstance(raw, str) and raw else default,
        what=f"{layer} layer",
        case_id=directory.name,
    )


def load_buildings(case_id: str, *, root: Path | str | None = None) -> list[Building]:
    directory, manifest = _read_manifest(case_id, root)
    path = _layer_path(directory, manifest, "buildings", BUILDINGS_PATH)
    if not path.is_file():
        raise LowairError(
            ErrorCode.NOT_FOUND, f"buildings layer missing for case {case_id}", {"case_id": case_id}
        )
    payload = json.loads(path.read_bytes())
    buildings: list[Building] = []
    for feature in payload.get("features", []):
        properties = feature.get("properties") or {}
        buildings.append(
            Building(
                building_id=str(properties["building_id"]),
                footprint_rd=RdGeometry(**feature["geometry"]),
                ground_nap_m=properties.get("ground_nap_m"),
                roof_max_nap_m=properties.get("roof_max_nap_m"),
                source_year=properties.get("source_year"),
                quality_flags=list(properties.get("quality_flags") or []),
                source_feature_id=str(properties.get("source_feature_id") or properties["building_id"]),
            )
        )
    return buildings


def load_cells(case_id: str, *, root: Path | str | None = None) -> list[DemandCell]:
    directory, manifest = _read_manifest(case_id, root)
    path = _layer_path(directory, manifest, "demand_cells", CELLS_PATH)
    if not path.is_file():
        raise LowairError(
            ErrorCode.NOT_FOUND, f"demand cells layer missing for case {case_id}", {"case_id": case_id}
        )
    payload = json.loads(path.read_bytes())
    cells: list[DemandCell] = []
    for feature in payload.get("features", []):
        properties = feature.get("properties") or {}
        cells.append(
            DemandCell(
                cell_id=str(properties["cell_id"]),
                polygon_rd=RdGeometry(**feature["geometry"]),
                year=int(properties["year"]),
                population_count=properties.get("population_count"),
                housing_count=properties.get("housing_count"),
                unknown_fields=list(properties.get("unknown_fields") or []),
                clip_fraction=float(properties["clip_fraction"]),
                demand_weight=float(properties["demand_weight"]),
                receiver_id=properties.get("receiver_id"),
            )
        )
    return cells


def load_weather(case_id: str, *, root: Path | str | None = None) -> WeatherSnapshot:
    directory, manifest = _read_manifest(case_id, root)
    path = _layer_path(directory, manifest, "weather", WEATHER_PATH)
    if not path.is_file():
        raise LowairError(
            ErrorCode.NOT_FOUND, f"weather layer missing for case {case_id}", {"case_id": case_id}
        )
    payload = json.loads(path.read_bytes())
    snapshot = payload.get("snapshot")
    if not isinstance(snapshot, dict):
        raise LowairError(ErrorCode.VALIDATION_ERROR, "weather layer has no snapshot", {"case_id": case_id})
    return WeatherSnapshot(**snapshot)


def raw_cityjson_paths(case_id: str, *, root: Path | str | None = None) -> list[Path]:
    directory, manifest = _read_manifest(case_id, root)
    entries = [
        entry
        for entry in manifest.get("raw_files", [])
        if isinstance(entry, dict) and entry.get("role") == "cityjson_page"
    ]
    entries.sort(key=lambda item: (item.get("page_index") is None, item.get("page_index") or 0, item.get("raw_path")))
    paths: list[Path] = []
    missing: list[str] = []
    for entry in entries:
        raw_path = entry.get("raw_path")
        path = _contained_file(directory, raw_path, what="raw cityjson", case_id=case_id)
        paths.append(path)
        if not path.is_file():
            missing.append(f"page_index={entry.get('page_index')!r}")
    if missing:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "raw CityJSON pages referenced by the manifest are missing",
            {"case_id": case_id, "missing": missing},
        )
    return paths


def verify_bundle(case_id: str, *, root: Path | str | None = None) -> bool:
    """重算 manifest 与 normalized 文件哈希，校验包未被改动。

    仅适用于本构建器产出的包（manifest 含 ``layers`` 且哈希口径一致）。
    """

    directory, manifest = _read_manifest(case_id, root)
    layers = manifest.get("layers")
    if not isinstance(layers, dict) or not layers:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            "verify_bundle 仅适用于 lowair.case_bundles.builder 产出的包（manifest 缺少 layers）",
            {"case_id": case_id},
        )
    expected = manifest.get("bundle_hash")
    core = {key: value for key, value in manifest.items() if key != "bundle_hash"}
    normalized = {
        name: file_sha256(
            _contained_file(directory, str(entry["path"]), what=f"{name} layer", case_id=case_id)
        )
        for name, entry in sorted(layers.items())
        if isinstance(entry, dict) and entry.get("path")
    }
    return stable_hash(core, normalized) == expected


def refresh_sources(
    request: PrepareRunRequest,
    *,
    destination: Path | str | None = None,
    opener: Any | None = None,
    time_budget_s: float | None = None,
    resume: bool = False,
) -> Path:
    """可选的在线步骤：把白名单源下载到一个**新的**缓存目录并返回该目录。

    绝不写入既有缓存目录（原始证据只读、旧包引用的文件不可变）。
    ``time_budget_s`` 是整组分页下载的总时长预算（秒）；达到上限按 PARTIAL_DATA 报告，
    不返回被截断的缓存；已取回的分页原样保留在本次新建的目录里。
    ``resume=True`` 仅用于**续传上次未完成的本次目录**：已落盘且通过 probe 校验的分页
    不再重新请求，沿其 ``rel=next`` 继续；默认 False 仍拒绝非空目录、绝不覆盖已有文件。
    """

    spec, family, _version = _spec_for(request.case_id)
    if destination is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destination = bundle_paths.PROJECT_ROOT / "data" / "raw_cache" / f"{family}_{stamp}"
    destination = Path(destination)
    if destination.exists() and any(destination.iterdir()) and not resume:
        raise LowairError(
            ErrorCode.CONFLICT,
            f"download destination is not empty: {destination}",
            {"destination": str(destination)},
        )
    destination.mkdir(parents=True, exist_ok=True)

    limits = download_source.DownloadLimits(
        max_pages=request.max_pages,
        max_bytes=request.max_bytes,
        timeout_s=60.0,
        max_seconds=time_budget_s,
    )
    probe_path = destination / "online_source_probe.json"
    # 进行中的分页记录（逐页原子更新）；完成并写出最终 online_source_probe.json 后删除。
    # 中途失败时保留，供 resume=True 续传；它不叫 *_source_probe.json，不会被当作最终探针。
    progress_path = destination / "download_progress.json"
    existing: dict[str, dict[str, Any]] = {}
    if resume:
        for item in download_source.read_probe_records(progress_path) + download_source.read_probe_records(probe_path):
            if item.get("file"):
                existing.setdefault(str(item["file"]), item)

    cityjson_fetch = download_source.fetch_paginated_resumable(
        spec.cityjson_start_url,
        destination,
        prefix=f"{family}_page",
        progress_path=progress_path,
        first_name=spec.cityjson_files[0],
        seed_records=list(existing.values()),
        opener=opener,
        proxy=request.proxy,
        limits=limits,
    )
    page_records = [
        {
            "file": page.file_name,
            "url": page.url,
            "retrieved_utc": page.record.retrieved_utc,
            "status": page.record.status,
            "bytes": page.record.bytes,
            "sha256": page.record.sha256,
        }
        for page in cityjson_fetch.pages
    ]

    def _fetch_single(file_name: str, url: str) -> dict[str, Any]:
        path = destination / file_name
        cached = existing.get(file_name)
        if resume and cached is not None and path.is_file():
            digest = file_sha256(path)
            if (
                str(cached.get("url")) == url
                and str(cached.get("sha256")) == digest
                and cached.get("bytes") is not None
                and int(cached["bytes"]) == path.stat().st_size
            ):
                return {**cached}
            raise LowairError(
                ErrorCode.PARTIAL_DATA,
                f"cached file {file_name} does not match the recorded probe entry",
                {"file": file_name, "path": str(path)},
            )
        payload = download_source.fetch_json(url, opener=opener, proxy=request.proxy, limits=limits)
        if path.is_file():
            if file_sha256(path) != payload.record.sha256:
                raise LowairError(
                    ErrorCode.CONFLICT,
                    f"cache file {file_name} exists without a probe record and differs from the server response",
                    {"file": file_name, "path": str(path)},
                )
        else:
            path.write_bytes(payload.body)
        return {
            "file": file_name,
            "url": payload.url,
            "retrieved_utc": payload.record.retrieved_utc,
            "status": payload.record.status,
            "bytes": payload.record.bytes,
            "sha256": payload.record.sha256,
        }

    population_url = cbs_source.build_items_url(spec.research_bbox_rd, year=spec.product_year)
    population_record = _fetch_single(spec.population_file, population_url)
    weather_record = _fetch_single(spec.weather_file, spec.weather_request_url)

    download_source.write_probe_records(
        probe_path, [*page_records, population_record, weather_record]
    )
    if progress_path.is_file():
        progress_path.unlink()
    return destination


def _safe_versions(family: str, root: Path | str | None) -> list[int]:
    versions: list[int] = []
    for directory in _listed_case_dirs(root):
        name_family, version = bundle_paths.split_case_id(directory.name)
        if name_family == family and version is not None:
            versions.append(version)
    return sorted(versions)


def _latest_case_id(family: str, root: Path | str | None) -> str | None:
    versions = _safe_versions(family, root)
    if not versions:
        return None
    return f"{family}_v{versions[-1]}"


def prepare_case(
    request: PrepareRunRequest,
    *,
    root: Path | str | None = None,
    cache_dir: Path | str | None = None,
    online: bool = False,
    opener: Any | None = None,
) -> CaseBundle:
    """准备（或刷新）一个不可变案例包。

    - ``refresh=False``：已有包直接返回（冻结包只读），没有包时才从缓存构建 v1。
    - ``refresh=True``：构建**新版本目录**，永不覆盖旧包。
    - 默认不联网；``online=True`` 时先显式下载到新的缓存目录，下载失败直接报错，不静默回退。
    """

    spec, family, requested_version = _spec_for(request.case_id)
    base = bundle_paths.bundle_root(root).resolve()

    if not request.refresh:
        if requested_version is not None:
            try:
                directory = _contained_dir(request.case_id, root)
            except LowairError:
                directory = None
            if directory is not None and (directory / MANIFEST_NAME).is_file():
                return load_bundle(request.case_id, root=root)
        latest = _latest_case_id(family, root)
        if latest is not None:
            return load_bundle(latest, root=root)

    source_cache = bundle_paths.cache_dir(cache_dir)
    if online:
        source_cache = refresh_sources(request, opener=opener)

    versions = _safe_versions(family, root)
    version = (max(versions) + 1) if versions else 1
    case_id = f"{family}_v{version}"
    build_bundle(
        spec,
        case_id=case_id,
        version=version,
        cache_dir=source_cache,
        bundle_root=base,
    )
    return load_bundle(case_id, root=root)


__all__ = [
    "list_cases",
    "load_buildings",
    "load_bundle",
    "load_cells",
    "load_weather",
    "prepare_case",
    "raw_cityjson_paths",
    "refresh_sources",
    "verify_bundle",
]
