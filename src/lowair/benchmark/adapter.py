"""Amazon 13 条路线独立业务验证适配器（case_type=amazon_validation）。

隔离约束（03 契约 2.1 / T12）：
- 只读取 raw/ 下的四个官方 JSON，不导入也不调用城市路径、选址或 Delft 仿真入口；
- 不要求 RD 区界、cell_id 或 Delft 方案 ID；
- 坐标保持原始匿名扰动 WGS84，不重投影、不移动到 Delft。

语义约束（02 规范 5）：
- 旅行时间矩阵是**非对称历史平均地面行驶时间**（秒），不是道路几何，也不是逐次 GPS 实测；
- 没有已验证重量字段：mass_observed 恒为 false；包裹尺寸单位是 cm，容量是 cm³，不是 kg；
- 时间窗稀疏，按原样保留；NaN 规范为 null 并记录字段。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..hashing import file_sha256, stable_hash
from .normalise import NonFiniteFieldLog, load_raw_json, normalise_value

ROUTE_FILE = "new_route_data.json"
PACKAGE_FILE = "new_package_data.json"
TRAVEL_FILE = "new_travel_times.json"
SEQUENCE_FILE = "new_actual_sequences.json"

RAW_FILES: tuple[str, ...] = (ROUTE_FILE, PACKAGE_FILE, TRAVEL_FILE, SEQUENCE_FILE)

FILE_PREFIX: dict[str, str] = {
    ROUTE_FILE: "route",
    PACKAGE_FILE: "package",
    TRAVEL_FILE: "travel",
    SEQUENCE_FILE: "sequence",
}

STOP_TYPES = frozenset({"Station", "Dropoff"})
DIMENSION_KEYS: tuple[str, ...] = ("depth_cm", "height_cm", "width_cm")
TIME_WINDOW_KEYS: tuple[str, ...] = ("start_time_utc", "end_time_utc")
PACKAGE_KEYS = frozenset({"time_window", "planned_service_time_seconds", "dimensions"})

MAX_ID_EXAMPLES = 5


class AmazonRawFormatError(ValueError):
    """原始文件顶层结构不是 route_id -> 记录 的映射。"""


@dataclass(frozen=True)
class AmazonDataset:
    """四个原始文件规范化后的内容（NaN 已为 null），按路线对齐。"""

    route_ids: tuple[str, ...]
    route: dict[str, Any]
    package: dict[str, Any]
    travel: dict[str, Any]
    sequence: dict[str, Any]
    nan_counts: dict[str, dict[str, int]]

    def payload(self, file_name: str, route_id: str) -> Any:
        return getattr(self, FILE_PREFIX[file_name]).get(route_id)


@dataclass(frozen=True)
class RouteAudit:
    """单条路线的结构校验结果。errors 非空即该条未通过，但记录始终保留。"""

    route_id: str
    station_code: str
    date: str | None
    stop_count: int
    dropoff_count: int
    package_count: int
    matrix_shape: list[int]
    matrix_complete: bool
    sequence_complete: bool
    nan_fields: list[str]
    nan_counts: dict[str, int]
    errors: list[str]
    observations: list[str]
    source_hash: str
    sparse_time_windows: int = 0
    package_volume_cm3: float = 0.0
    capacity_cm3: float | None = None
    asymmetry_pairs: int = 0
    asymmetry_total_pairs: int = 0
    asymmetry_max_abs_s: float = 0.0
    negative_travel_time_count: int = 0
    negative_travel_time_examples: tuple[str, ...] = ()


def _examples(ids: list[str]) -> str:
    if not ids:
        return ""
    head = ",".join(ids[:MAX_ID_EXAMPLES])
    more = "" if len(ids) <= MAX_ID_EXAMPLES else f",+{len(ids) - MAX_ID_EXAMPLES}more"
    return f" ({head}{more})"


def _set_diff_message(expected: set[str], observed: set[str]) -> str:
    missing = sorted(expected - observed)
    extra = sorted(observed - expected)
    return f"missing={len(missing)}{_examples(missing)} extra={len(extra)}{_examples(extra)}"


class AmazonValidationAdapter:
    """加载并校验 Amazon 样本；不做任何城市链路计算。"""

    def __init__(self, raw_dir: Path) -> None:
        self.raw_dir = Path(raw_dir)

    # ------------------------------------------------------------------ 加载
    def file_digests(self) -> dict[str, str]:
        return {name: file_sha256(self.raw_dir / name) for name in RAW_FILES}

    def load(self) -> AmazonDataset:
        tables: dict[str, dict[str, Any]] = {}
        nan_counts: dict[str, dict[str, int]] = {}
        route_ids: set[str] = set()

        for name in RAW_FILES:
            raw = load_raw_json(self.raw_dir / name)
            if not isinstance(raw, dict):
                raise AmazonRawFormatError(f"{name}: top level must be an object keyed by route id")
            prefix = FILE_PREFIX[name]
            table: dict[str, Any] = {}
            for route_id in sorted(raw):
                payload = raw[route_id]
                log = NonFiniteFieldLog(prefix=prefix)
                table[route_id] = normalise_value(payload, log)
                if log.counts:
                    bucket = nan_counts.setdefault(route_id, {})
                    for field_name, count in log.counts.items():
                        bucket[field_name] = bucket.get(field_name, 0) + count
            tables[prefix] = table
            route_ids.update(table)

        return AmazonDataset(
            route_ids=tuple(sorted(route_ids)),
            route=tables[FILE_PREFIX[ROUTE_FILE]],
            package=tables[FILE_PREFIX[PACKAGE_FILE]],
            travel=tables[FILE_PREFIX[TRAVEL_FILE]],
            sequence=tables[FILE_PREFIX[SEQUENCE_FILE]],
            nan_counts=nan_counts,
        )

    # ------------------------------------------------------------------ 校验
    def audit(self, dataset: AmazonDataset, route_id: str) -> RouteAudit:
        route_payload = dataset.payload(ROUTE_FILE, route_id)
        package_payload = dataset.payload(PACKAGE_FILE, route_id)
        travel_payload = dataset.payload(TRAVEL_FILE, route_id)
        sequence_payload = dataset.payload(SEQUENCE_FILE, route_id)

        errors: list[str] = []
        observations: list[str] = []

        for name, payload in (
            (ROUTE_FILE, route_payload),
            (PACKAGE_FILE, package_payload),
            (TRAVEL_FILE, travel_payload),
            (SEQUENCE_FILE, sequence_payload),
        ):
            if payload is None:
                errors.append(f"missing_in_file:{name}")
            elif not isinstance(payload, dict):
                errors.append(f"payload_not_object:{name}")

        station_code, date, stop_ids, station_ids, dropoff_count, capacity_cm3 = (
            self._audit_route_record(route_payload, errors)
        )
        package_count, sparse_windows, package_volume_cm3 = self._audit_packages(
            package_payload, stop_ids, station_ids, errors, observations
        )
        matrix_shape, matrix_complete, asym, negatives = self._audit_matrix(
            travel_payload, stop_ids, errors, observations
        )
        if negatives[0]:
            # 原始负值保留不改写，但记为质量错误/校验失败项。
            errors.append(
                f"negative_travel_time:count={negatives[0]}{_examples(list(negatives[1]))}"
            )
        nan_counts = dict(dataset.nan_counts.get(route_id, {}))
        travel_nan = sorted(name for name in nan_counts if name.startswith("travel."))
        if travel_nan:
            errors.append(f"matrix_non_finite:fields={','.join(travel_nan)}")
            matrix_complete = False
        sequence_complete = self._audit_sequence(sequence_payload, stop_ids, errors)

        source_hash = stable_hash(
            route_id, route_payload, package_payload, travel_payload, sequence_payload
        )

        return RouteAudit(
            route_id=route_id,
            station_code=station_code,
            date=date,
            stop_count=len(stop_ids),
            dropoff_count=dropoff_count,
            package_count=package_count,
            matrix_shape=matrix_shape,
            matrix_complete=matrix_complete,
            sequence_complete=sequence_complete,
            nan_fields=sorted(nan_counts),
            nan_counts=nan_counts,
            errors=errors,
            observations=observations,
            source_hash=source_hash,
            sparse_time_windows=sparse_windows,
            package_volume_cm3=package_volume_cm3,
            capacity_cm3=capacity_cm3,
            asymmetry_pairs=asym[0],
            asymmetry_total_pairs=asym[1],
            asymmetry_max_abs_s=asym[2],
            negative_travel_time_count=negatives[0],
            negative_travel_time_examples=negatives[1],
        )

    # ------------------------------------------------------------ 路线记录
    @staticmethod
    def _audit_route_record(
        route_payload: Any, errors: list[str]
    ) -> tuple[str, str | None, list[str], list[str], int, float | None]:
        station_code = ""
        date: str | None = None
        stop_ids: list[str] = []
        station_ids: list[str] = []
        dropoff_count = 0
        capacity_cm3: float | None = None

        if not isinstance(route_payload, dict):
            return station_code, date, stop_ids, station_ids, dropoff_count, capacity_cm3

        raw_station_code = route_payload.get("station_code")
        if isinstance(raw_station_code, str) and raw_station_code:
            station_code = raw_station_code
        else:
            errors.append("station_code_invalid")

        raw_date = route_payload.get("date_YYYY_MM_DD")
        if isinstance(raw_date, str) and raw_date:
            date = raw_date
        else:
            errors.append("date_invalid")

        stops = route_payload.get("stops")
        if not isinstance(stops, dict):
            errors.append("stops_not_object")
            return station_code, date, stop_ids, station_ids, dropoff_count, capacity_cm3

        stop_ids = sorted(stops)
        bad_types: list[str] = []
        for stop_id in stop_ids:
            stop = stops[stop_id]
            if not isinstance(stop, dict):
                bad_types.append(f"{stop_id}:not_object")
                continue
            stop_type = stop.get("type")
            if stop_type == "Station":
                station_ids.append(stop_id)
            elif stop_type == "Dropoff":
                dropoff_count += 1
            else:
                bad_types.append(f"{stop_id}:{stop_type!r}")
            for coord_key in ("lat", "lng"):
                coord = stop.get(coord_key)
                if coord is not None and not isinstance(coord, (int, float)):
                    bad_types.append(f"{stop_id}.{coord_key}:not_number")
        if bad_types:
            errors.append(f"stop_record_invalid:{len(bad_types)}{_examples(bad_types)}")
        if len(station_ids) != 1:
            errors.append(f"station_stop_count_invalid:observed={len(station_ids)}")

        capacity = route_payload.get("executor_capacity_cm3")
        if (
            not isinstance(capacity, (int, float))
            or isinstance(capacity, bool)
            or capacity <= 0
        ):
            errors.append("executor_capacity_invalid")
        else:
            capacity_cm3 = float(capacity)

        return station_code, date, stop_ids, station_ids, dropoff_count, capacity_cm3

    # -------------------------------------------------------------- 包裹表
    @staticmethod
    def _audit_packages(
        package_payload: Any,
        stop_ids: list[str],
        station_ids: list[str],
        errors: list[str],
        observations: list[str],
    ) -> tuple[int, int, float]:
        package_count = 0
        sparse_windows = 0
        total_volume_cm3 = 0.0
        if not isinstance(package_payload, dict):
            return package_count, sparse_windows, total_volume_cm3

        observed_ids = set(package_payload)
        expected_ids = set(stop_ids)
        if expected_ids and observed_ids != expected_ids:
            errors.append(
                "package_stop_ids_mismatch:" + _set_diff_message(expected_ids, observed_ids)
            )

        station_set = set(station_ids)
        package_locations: dict[str, list[str]] = {}
        missing_fields = 0
        bad_dimension = 0
        bad_service_time = 0
        bad_time_window = 0
        station_packages = 0
        extra_fields: set[str] = set()

        for stop_id in sorted(package_payload):
            packages = package_payload[stop_id]
            if not isinstance(packages, dict):
                errors.append(f"package_container_not_object:{stop_id}")
                continue
            if stop_id in station_set:
                station_packages += len(packages)
            for package_id in sorted(packages):
                package_count += 1
                package_locations.setdefault(package_id, []).append(stop_id)
                package = packages[package_id]
                if not isinstance(package, dict):
                    missing_fields += 1
                    continue
                extra_fields.update(set(package) - PACKAGE_KEYS)
                if not PACKAGE_KEYS.issubset(package):
                    missing_fields += 1

                dimensions = package.get("dimensions")
                if not isinstance(dimensions, dict):
                    bad_dimension += 1
                else:
                    values: list[float] = []
                    ok = True
                    for key in DIMENSION_KEYS:
                        value = dimensions.get(key)
                        if (
                            not isinstance(value, (int, float))
                            or isinstance(value, bool)
                            or value <= 0
                        ):
                            ok = False
                            break
                        values.append(float(value))
                    if ok:
                        total_volume_cm3 += values[0] * values[1] * values[2]
                    else:
                        bad_dimension += 1

                service_time = package.get("planned_service_time_seconds")
                if (
                    not isinstance(service_time, (int, float))
                    or isinstance(service_time, bool)
                    or service_time < 0
                ):
                    bad_service_time += 1

                time_window = package.get("time_window")
                if not isinstance(time_window, dict):
                    bad_time_window += 1
                else:
                    absent = 0
                    for key in TIME_WINDOW_KEYS:
                        value = time_window.get(key)
                        if value is None:
                            absent += 1
                        elif not isinstance(value, str):
                            bad_time_window += 1
                    if absent == len(TIME_WINDOW_KEYS):
                        sparse_windows += 1

        if missing_fields:
            errors.append(f"package_fields_invalid:count={missing_fields}")
        if bad_dimension:
            errors.append(f"package_dimension_invalid:count={bad_dimension}")
        if bad_service_time:
            errors.append(f"package_service_time_invalid:count={bad_service_time}")
        if bad_time_window:
            errors.append(f"package_time_window_invalid:count={bad_time_window}")
        if station_packages:
            errors.append(f"station_stop_has_packages:count={station_packages}")
        if extra_fields:
            observations.append(
                "unexpected package fields kept as-is: " + ",".join(sorted(extra_fields))
            )

        duplicates = sorted(pid for pid, stops in package_locations.items() if len(stops) > 1)
        if duplicates:
            observations.append(
                f"package ids repeated across stops: {len(duplicates)}{_examples(duplicates)}"
            )
        return package_count, sparse_windows, total_volume_cm3

    # -------------------------------------------------------------- 时间矩阵
    @staticmethod
    def _audit_matrix(
        travel_payload: Any,
        stop_ids: list[str],
        errors: list[str],
        observations: list[str],
    ) -> tuple[list[int], bool, tuple[int, int, float], tuple[int, tuple[str, ...]]]:
        shape = [0, 0]
        complete = False
        asym = (0, 0, 0.0)
        negatives: tuple[int, tuple[str, ...]] = (0, ())
        if not isinstance(travel_payload, dict):
            return shape, complete, asym, negatives

        row_keys = sorted(travel_payload)
        column_keys: set[str] = set()
        row_invalid = 0
        for row_key in row_keys:
            row = travel_payload[row_key]
            if isinstance(row, dict):
                column_keys.update(row)
            else:
                row_invalid += 1
        shape = [len(row_keys), len(column_keys)]

        expected_ids = stop_ids or row_keys
        expected_set = set(expected_ids)
        if set(row_keys) != expected_set:
            errors.append("matrix_rows_mismatch:" + _set_diff_message(expected_set, set(row_keys)))
        if column_keys - expected_set:
            extra_columns = sorted(column_keys - expected_set)
            errors.append(
                f"matrix_extra_columns:count={len(extra_columns)}{_examples(extra_columns)}"
            )
        if row_invalid:
            errors.append(f"matrix_row_not_object:count={row_invalid}")

        missing_cells = 0
        invalid_cells = 0
        negative_count = 0
        negative_examples: list[str] = []
        for row_key in expected_ids:
            row = travel_payload.get(row_key)
            if not isinstance(row, dict):
                missing_cells += len(expected_ids)
                continue
            for column_key in expected_ids:
                value = row.get(column_key)
                if value is None:
                    missing_cells += 1
                elif not isinstance(value, (int, float)) or isinstance(value, bool):
                    invalid_cells += 1
                elif float(value) < 0.0:
                    negative_count += 1
                    if len(negative_examples) < MAX_ID_EXAMPLES:
                        negative_examples.append(f"{row_key}->{column_key}={value}")
        if negative_count:
            negatives = (negative_count, tuple(negative_examples))
        if missing_cells:
            errors.append(f"matrix_incomplete:missing_cells={missing_cells}")
        if invalid_cells:
            errors.append(f"matrix_entry_invalid:count={invalid_cells}")

        complete = (
            not missing_cells
            and not invalid_cells
            and not row_invalid
            and set(row_keys) == expected_set
            and not (column_keys - expected_set)
        )

        if complete:
            asymmetric = 0
            total_pairs = 0
            max_abs = 0.0
            for i, row_key in enumerate(expected_ids):
                row = travel_payload[row_key]
                for column_key in expected_ids[i + 1 :]:
                    total_pairs += 1
                    diff = abs(float(row[column_key]) - float(travel_payload[column_key][row_key]))
                    if diff > 0.0:
                        asymmetric += 1
                        if diff > max_abs:
                            max_abs = diff
            asym = (asymmetric, total_pairs, max_abs)

            diagonal = [
                f"{stop_id}={travel_payload[stop_id][stop_id]}"
                for stop_id in expected_ids
                if float(travel_payload[stop_id][stop_id]) != 0.0
            ]
            if diagonal:
                observations.append(
                    "non-zero self travel time kept as-is: " + ",".join(diagonal[:MAX_ID_EXAMPLES])
                )

        return shape, complete, asym, negatives

    # -------------------------------------------------------------- 实际顺序
    @staticmethod
    def _audit_sequence(sequence_payload: Any, stop_ids: list[str], errors: list[str]) -> bool:
        if not isinstance(sequence_payload, dict):
            return False
        actual = sequence_payload.get("actual")
        if not isinstance(actual, dict):
            errors.append("sequence_container_not_object")
            return False

        expected_set = set(stop_ids) if stop_ids else set(actual)
        observed_set = set(actual)
        keys_ok = observed_set == expected_set
        if not keys_ok:
            errors.append(
                "sequence_incomplete:" + _set_diff_message(expected_set, observed_set)
            )

        values = list(actual.values())
        permutation_ok = all(
            isinstance(value, int) and not isinstance(value, bool) for value in values
        ) and sorted(values) == list(range(len(values)))
        if not permutation_ok:
            errors.append(f"sequence_not_a_permutation:entries={len(values)}")

        return keys_ok and permutation_ok
