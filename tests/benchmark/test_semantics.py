"""字段语义保真：NaN→null、非对称矩阵、缺重量、稀疏时间窗、坐标不搬动。"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Iterator

import pytest

from lowair.benchmark import AmazonValidationAdapter

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_DIR = REPO_ROOT / "data" / "case_bundles" / "amazon_almrrc13_v1"
RAW_DIR = BUNDLE_DIR / "raw"

ROUTE_FILE = "new_route_data.json"
PACKAGE_FILE = "new_package_data.json"
TRAVEL_FILE = "new_travel_times.json"
SEQUENCE_FILE = "new_actual_sequences.json"


@pytest.fixture(scope="module")
def adapter() -> AmazonValidationAdapter:
    return AmazonValidationAdapter(RAW_DIR)


@pytest.fixture(scope="module")
def dataset(adapter: AmazonValidationAdapter):
    return adapter.load()


@pytest.fixture(scope="module")
def raw() -> dict[str, Any]:
    return {
        name: json.loads((RAW_DIR / name).read_text(encoding="utf-8"))
        for name in (ROUTE_FILE, PACKAGE_FILE, TRAVEL_FILE, SEQUENCE_FILE)
    }


def walk(value: Any, path: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from walk(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from walk(item, f"{path}[{index}]")
    else:
        yield path, value


def test_route_ids_agree_across_all_four_files(dataset, raw) -> None:
    assert set(dataset.route_ids) == set(raw[ROUTE_FILE])
    assert set(dataset.route_ids) == set(raw[PACKAGE_FILE])
    assert set(dataset.route_ids) == set(raw[TRAVEL_FILE])
    assert set(dataset.route_ids) == set(raw[SEQUENCE_FILE])
    assert len(dataset.route_ids) == 13


def test_nan_is_normalised_to_null_and_recorded(dataset, raw) -> None:
    raw_non_finite = [
        path
        for name in (ROUTE_FILE, PACKAGE_FILE, TRAVEL_FILE, SEQUENCE_FILE)
        for path, value in walk(raw[name])
        if isinstance(value, float) and not math.isfinite(value)
    ]
    assert raw_non_finite, "raw sample is expected to contain NaN"

    for name, table in (
        (ROUTE_FILE, dataset.route),
        (PACKAGE_FILE, dataset.package),
        (TRAVEL_FILE, dataset.travel),
        (SEQUENCE_FILE, dataset.sequence),
    ):
        leftovers = [
            path
            for path, value in walk(table)
            if isinstance(value, float) and not math.isfinite(value)
        ]
        assert leftovers == [], f"{name} still exposes non-finite values: {leftovers[:3]}"

    for route_id in dataset.route_ids:
        fields = sorted(dataset.nan_counts.get(route_id, {}))
        assert "route.stops.*.zone_id" in fields
        assert "package.*.time_window.start_time_utc" in fields
        assert "package.*.time_window.end_time_utc" in fields


def test_nan_fields_are_logical_names_not_id_lists(dataset) -> None:
    for route_id, counts in dataset.nan_counts.items():
        assert counts, route_id
        for name in counts:
            assert "PackageID_" not in name
            assert not name.endswith("NaN")
            assert name.startswith(("route.", "package.", "travel.", "sequence."))


def test_matrix_keeps_raw_asymmetric_values(dataset, raw) -> None:
    route_id = dataset.route_ids[0]
    observed = dataset.travel[route_id]
    expected = raw[TRAVEL_FILE][route_id]
    assert observed.keys() == expected.keys()
    asymmetric_pairs = 0
    stop_ids = sorted(expected)
    for origin in stop_ids:
        assert observed[origin].keys() == expected[origin].keys()
        for destination in stop_ids:
            assert observed[origin][destination] == expected[origin][destination]
            if origin < destination and observed[origin][destination] != observed[destination][origin]:
                asymmetric_pairs += 1
    assert asymmetric_pairs > 0, "historical average ground time is expected to be asymmetric"


def test_matrix_is_never_symmetrised(dataset) -> None:
    route_id = dataset.route_ids[0]
    matrix = dataset.travel[route_id]
    stop_ids = sorted(matrix)
    asymmetric = sum(
        1
        for origin in stop_ids
        for destination in stop_ids
        if origin < destination and matrix[origin][destination] != matrix[destination][origin]
    )
    # a symmetrised matrix would report 0 asymmetric pairs
    assert asymmetric > len(stop_ids)


def test_no_weight_field_exists(dataset) -> None:
    forbidden = ("mass", "weight", "kg", "pound", "lb")
    for route_id in dataset.route_ids:
        for path, value in walk(dataset.package[route_id]):
            leaf = path.rsplit(".", 1)[-1].lower()
            assert not any(token in leaf for token in forbidden), path
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                assert leaf.endswith("_cm") or leaf.endswith("_seconds"), path


def test_volume_units_are_centimetres(dataset) -> None:
    for route_id in dataset.route_ids:
        route = dataset.route[route_id]
        assert "executor_capacity_cm3" in route
        for stop_id, packages in dataset.package[route_id].items():
            for package_id, package in packages.items():
                assert sorted(package["dimensions"]) == ["depth_cm", "height_cm", "width_cm"]
                assert all(value > 0 for value in package["dimensions"].values())
                assert package["planned_service_time_seconds"] >= 0


def test_sparse_time_windows_are_kept_as_they_are(dataset, raw) -> None:
    total = 0
    sparse = 0
    for route_id in dataset.route_ids:
        for stop_id, packages in dataset.package[route_id].items():
            for package_id, package in packages.items():
                total += 1
                window = package["time_window"]
                raw_window = raw[PACKAGE_FILE][route_id][stop_id][package_id]["time_window"]
                absent = 0
                for key in ("start_time_utc", "end_time_utc"):
                    raw_value = raw_window[key]
                    if isinstance(raw_value, float) and math.isnan(raw_value):
                        assert window[key] is None
                        absent += 1
                    else:
                        assert window[key] == raw_value
                        assert isinstance(window[key], str)
                if absent == 2:
                    sparse += 1
    assert total == 3129
    assert sparse == 2919


def test_coordinates_stay_anonymised_and_never_move_to_delft(dataset, raw) -> None:
    for route_id in dataset.route_ids:
        for stop_id, stop in dataset.route[route_id]["stops"].items():
            raw_stop = raw[ROUTE_FILE][route_id]["stops"][stop_id]
            assert stop["lat"] == raw_stop["lat"]
            assert stop["lng"] == raw_stop["lng"]
            # Delft is roughly lat 52.0 / lng 4.35; the sample must stay where it was published.
            assert 25.0 < stop["lat"] < 50.0
            assert -125.0 < stop["lng"] < -65.0


def test_station_stop_carries_no_packages(dataset) -> None:
    for route_id in dataset.route_ids:
        stops = dataset.route[route_id]["stops"]
        station_ids = [sid for sid, stop in stops.items() if stop["type"] == "Station"]
        assert len(station_ids) == 1
        assert dataset.package[route_id][station_ids[0]] == {}


def test_actual_sequence_is_a_full_permutation(dataset) -> None:
    for route_id in dataset.route_ids:
        actual = dataset.sequence[route_id]["actual"]
        stop_ids = set(dataset.route[route_id]["stops"])
        assert set(actual) == stop_ids
        assert sorted(actual.values()) == list(range(len(stop_ids)))
        station = next(
            sid for sid, stop in dataset.route[route_id]["stops"].items() if stop["type"] == "Station"
        )
        assert actual[station] == 0
