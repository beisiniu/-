"""Amazon 独立业务验证服务（run kind = benchmark，任务 amazon_integrity）。

``run_amazon_integrity(case_id)`` 只做结构/单位/关联校验并汇总，不产生 Delft 结论：

- 只接受 ``case_type=amazon_validation`` 且 capabilities 只有 ``business_validation`` 的案例包；
- 不调用城市路径、选址或 Delft 仿真入口，不要求 RD 区界、cell_id 或 Delft 方案 ID；
- 运行种类记录在 ``BenchmarkResult.notes``：``run_kind=benchmark; task=amazon_integrity``；
- 结果中的 ``mass_observed`` 恒为 false（样本没有已验证重量字段）。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from ..hashing import file_sha256, stable_hash
from ..schemas import BenchmarkResult, BenchmarkRoute, Capability, CaseType, ErrorCode, LowairError
from .adapter import (
    PACKAGE_FILE,
    RAW_FILES,
    ROUTE_FILE,
    SEQUENCE_FILE,
    TRAVEL_FILE,
    AmazonRawFormatError,
    AmazonValidationAdapter,
    RouteAudit,
)

ADAPTER_VERSION = "amazon_almrrc13_adapter/1.0.0"
BENCHMARK_TASK = "amazon_integrity"
RUN_KIND = "benchmark"
LICENSE_ID = "CC-BY-NC-4.0"

DEFAULT_BUNDLES_ROOT = Path(__file__).resolve().parents[3] / "data" / "case_bundles"

CASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _fail(code: ErrorCode, message: str, **details: Any) -> LowairError:
    return LowairError(code, message, details or None)


class BenchmarkService:
    """D 业务验证：benchmark/。实现 interfaces.BenchmarkService 协议。"""

    def __init__(self, bundles_root: Path | None = None) -> None:
        self.bundles_root = Path(bundles_root) if bundles_root is not None else DEFAULT_BUNDLES_ROOT

    # ------------------------------------------------------------------ 入口
    def run_amazon_integrity(self, case_id: str) -> BenchmarkResult:
        started = time.perf_counter()
        bundle_dir = self._resolve_bundle_dir(case_id)
        manifest = self._load_manifest(bundle_dir, case_id)
        license_id = self._check_isolation(manifest)
        digests = self._verify_raw_files(bundle_dir, manifest)

        adapter = AmazonValidationAdapter(bundle_dir / "raw")
        try:
            dataset = adapter.load()
        except AmazonRawFormatError as exc:
            raise _fail(ErrorCode.VALIDATION_ERROR, str(exc), case_id=case_id) from exc
        except json.JSONDecodeError as exc:
            raise _fail(
                ErrorCode.VALIDATION_ERROR,
                f"raw json cannot be parsed: {exc}",
                case_id=case_id,
            ) from exc

        audits = [adapter.audit(dataset, route_id) for route_id in dataset.route_ids]
        routes = [
            BenchmarkRoute(
                route_id=audit.route_id,
                station_code=audit.station_code,
                date=audit.date,
                stop_count=audit.stop_count,
                package_count=audit.package_count,
                matrix_shape=audit.matrix_shape,
                matrix_complete=audit.matrix_complete,
                sequence_complete=audit.sequence_complete,
                nan_fields=audit.nan_fields,
                mass_observed=False,
                errors=audit.errors,
                source_hash=audit.source_hash,
            )
            for audit in audits
        ]

        input_hash = stable_hash(ADAPTER_VERSION, case_id, digests)
        notes = self._build_notes(case_id, audits, license_id)
        runtime_ms = (time.perf_counter() - started) * 1000.0

        return BenchmarkResult(
            case_id=case_id,
            route_count=len(routes),
            routes=routes,
            total_packages=sum(route.package_count for route in routes),
            total_stops=sum(route.stop_count for route in routes),
            # all_passed 语义沿用现有实现：每条路线 errors 为空才为 True；
            # 负旅行时间保留原值但记入 errors（negative_travel_time），因此会令 all_passed=False。
            all_passed=all(not route.errors for route in routes),
            notes=notes,
            license_id=license_id,
            input_hash=input_hash,
            runtime_ms=runtime_ms,
        )

    # -------------------------------------------------------------- 案例包
    def _resolve_bundle_dir(self, case_id: str) -> Path:
        """case_id 只能是包目录名本身，不接受路径分隔符或绝对路径。"""

        if not isinstance(case_id, str) or not CASE_ID_PATTERN.match(case_id):
            raise _fail(
                ErrorCode.VALIDATION_ERROR,
                "case_id must be a plain bundle directory name",
                case_id=case_id,
            )
        return self.bundles_root / case_id

    def _load_manifest(self, bundle_dir: Path, case_id: str) -> dict[str, Any]:
        if not bundle_dir.is_dir():
            raise _fail(
                ErrorCode.NOT_FOUND,
                f"case bundle directory not found: {case_id}",
                case_id=case_id,
            )
        manifest_path = bundle_dir / "manifest.json"
        if not manifest_path.is_file():
            raise _fail(
                ErrorCode.NOT_FOUND, f"manifest.json not found for case {case_id}", case_id=case_id
            )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise _fail(
                ErrorCode.VALIDATION_ERROR, f"manifest.json is not valid json: {exc}", case_id=case_id
            ) from exc
        if not isinstance(manifest, dict):
            raise _fail(
                ErrorCode.VALIDATION_ERROR, "manifest.json must be an object", case_id=case_id
            )
        declared = manifest.get("case_id")
        if declared != case_id:
            raise _fail(
                ErrorCode.VALIDATION_ERROR,
                f"manifest case_id {declared!r} does not match requested {case_id!r}",
                case_id=case_id,
            )
        return manifest

    @staticmethod
    def _check_isolation(manifest: dict[str, Any]) -> str:
        case_type = manifest.get("case_type")
        if case_type != str(CaseType.AMAZON_VALIDATION):
            raise _fail(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "run_amazon_integrity only accepts case_type=amazon_validation",
                case_type=case_type,
            )
        capabilities = manifest.get("capabilities")
        if not isinstance(capabilities, list) or [str(c) for c in capabilities] != [
            str(Capability.BUSINESS_VALIDATION)
        ]:
            raise _fail(
                ErrorCode.UNSUPPORTED_CAPABILITY,
                "amazon_validation bundle must expose exactly the business_validation capability",
                capabilities=capabilities,
            )

        sources = manifest.get("source_manifests")
        if not isinstance(sources, list):
            raise _fail(ErrorCode.VALIDATION_ERROR, "manifest.source_manifests must be a list")
        by_id = {
            entry.get("source_id"): entry
            for entry in sources
            if isinstance(entry, dict) and isinstance(entry.get("source_id"), str)
        }
        route_source = by_id.get(ROUTE_FILE)
        if route_source is None:
            raise _fail(
                ErrorCode.VALIDATION_ERROR,
                f"manifest must declare a source manifest with source_id={ROUTE_FILE}",
            )
        license_id = route_source.get("license_id")
        if not isinstance(license_id, str) or not license_id:
            raise _fail(ErrorCode.VALIDATION_ERROR, "source manifest license_id is missing")
        if "NC" not in license_id.upper():
            raise _fail(
                ErrorCode.VALIDATION_ERROR,
                "amazon validation data must keep a non-commercial licence id",
                license_id=license_id,
            )
        return license_id

    @staticmethod
    def _verify_raw_files(bundle_dir: Path, manifest: dict[str, Any]) -> dict[str, str]:
        sources = manifest.get("source_manifests")
        by_id = {
            entry.get("source_id"): entry
            for entry in sources
            if isinstance(entry, dict) and isinstance(entry.get("source_id"), str)
        }
        digests: dict[str, str] = {}
        raw_dir = bundle_dir / "raw"
        for name in RAW_FILES:
            entry = by_id.get(name)
            if entry is None:
                raise _fail(
                    ErrorCode.VALIDATION_ERROR,
                    f"manifest must declare a source manifest with source_id={name}",
                )
            path = raw_dir / name
            if not path.is_file():
                raise _fail(
                    ErrorCode.NOT_FOUND, f"raw file missing in bundle: {name}", file=name
                )
            digest = file_sha256(path)
            expected = entry.get("sha256")
            if expected != digest:
                raise _fail(
                    ErrorCode.VALIDATION_ERROR,
                    f"raw file sha256 mismatch for {name}",
                    file=name,
                    expected=expected,
                    observed=digest,
                )
            size = path.stat().st_size
            if entry.get("bytes") != size:
                raise _fail(
                    ErrorCode.VALIDATION_ERROR,
                    f"raw file byte size mismatch for {name}",
                    file=name,
                    expected=entry.get("bytes"),
                    observed=size,
                )
            digests[name] = digest
        return digests

    # ---------------------------------------------------------------- 备注
    @staticmethod
    def _build_notes(case_id: str, audits: list[RouteAudit], license_id: str) -> list[str]:
        total_stops = sum(audit.stop_count for audit in audits)
        total_dropoffs = sum(audit.dropoff_count for audit in audits)
        total_packages = sum(audit.package_count for audit in audits)
        sparse = sum(audit.sparse_time_windows for audit in audits)
        asym_pairs = sum(audit.asymmetry_pairs for audit in audits)
        asym_total = sum(audit.asymmetry_total_pairs for audit in audits)
        asym_max = max((audit.asymmetry_max_abs_s for audit in audits), default=0.0)

        ratios = [
            audit.package_volume_cm3 / audit.capacity_cm3
            for audit in audits
            if audit.capacity_cm3
        ]

        neg_total = sum(audit.negative_travel_time_count for audit in audits)
        notes = [
            f"run_kind={RUN_KIND}; task={BENCHMARK_TASK}; case_id={case_id}; "
            "case_type=amazon_validation; capabilities=business_validation",
            "isolation: no city routing, siting or Delft simulation entry point is called; "
            "RD bbox, cell_id and solution_id are not required",
            "travel_times semantics: asymmetric historical average ground travel time in seconds; "
            "not road geometry and not per-trip GPS traces",
            f"negative travel times: {neg_total} entries kept as-is (not clamped or zeroed); "
            "negative entries are recorded as route.errors negative_travel_time and fail all_passed",
            "all_passed semantics: true only when every route has an empty errors list; "
            "asymmetric matrices remain allowed and are not an error",
            "coordinates: anonymised/perturbed WGS84 lat/lng, kept as-is; "
            "not usable for per-building landing checks and never moved to Delft",
            "weight: no verified mass field in this sample; mass_observed=false; "
            "package dimensions are cm and executor_capacity_cm3 is a volume, not kg",
            "time windows are sparse and kept as-is; NaN and other non-finite values are "
            "normalised to null and listed in nan_fields",
            f"counts: routes={len(audits)} stops={total_stops} dropoffs={total_dropoffs} "
            f"packages={total_packages}",
            "stop_count includes the single Station stop of each route; "
            "dropoffs are counted separately in this note",
            f"matrix asymmetry: {asym_pairs} of {asym_total} unordered stop pairs differ; "
            f"max |t_ab-t_ba|={asym_max:.1f}s",
            f"sparse time windows: {sparse} of {total_packages} package entries have no window",
            f"license_id={license_id}; non-commercial course research only; "
            "kept separate from the CC BY 4.0 geographic data",
        ]
        if ratios:
            notes.append(
                "package volume vs executor_capacity_cm3 ratio: "
                f"min={min(ratios):.4f} max={max(ratios):.4f}"
            )
        else:
            notes.append("package volume vs executor_capacity_cm3 ratio: not available")

        for audit in audits:
            if audit.nan_counts:
                detail = ", ".join(
                    f"{name}={audit.nan_counts[name]}" for name in sorted(audit.nan_counts)
                )
                notes.append(f"nan {audit.route_id}: {detail}")
        for audit in audits:
            for observation in audit.observations:
                notes.append(f"observation {audit.route_id}: {observation}")
        for audit in audits:
            for error in audit.errors:
                notes.append(f"error {audit.route_id}: {error}")
        return notes


__all__ = [
    "ADAPTER_VERSION",
    "BENCHMARK_TASK",
    "DEFAULT_BUNDLES_ROOT",
    "LICENSE_ID",
    "RUN_KIND",
    "BenchmarkService",
    "PACKAGE_FILE",
    "RAW_FILES",
    "ROUTE_FILE",
    "SEQUENCE_FILE",
    "TRAVEL_FILE",
]
