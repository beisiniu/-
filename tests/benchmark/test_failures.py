"""结构缺陷必须被逐条记录，路线不得被静默丢弃。"""

from __future__ import annotations

import json
import math
from copy import deepcopy

import pytest

from lowair.schemas import ErrorCode, LowairError

from .conftest import default_tables, make_package_payload, make_route_payload

ROUTE_ID = "RouteID_synthetic"


def _run(bundle_factory, service_factory, case_id: str, **kwargs):
    bundle_factory(case_id, **kwargs)
    return service_factory().run_amazon_integrity(case_id)


def _assert_no_non_finite(result) -> None:
    def reject(constant: str) -> None:
        raise AssertionError(f"non-finite constant leaked into the result: {constant}")

    json.loads(result.model_dump_json(), parse_constant=reject)


def test_clean_synthetic_bundle_passes(bundle_factory, service_factory) -> None:
    result = _run(bundle_factory, service_factory, "clean")
    assert result.all_passed is True
    assert result.route_count == 1
    route = result.routes[0]
    assert route.stop_count == 3
    assert route.package_count == 2
    assert route.matrix_shape == [3, 3]
    assert route.matrix_complete is True
    assert route.sequence_complete is True
    assert route.mass_observed is False
    assert route.errors == []
    # 站点 zone_id 与包裹时间窗是 NaN，必须被记录为缺失字段
    assert route.nan_fields == [
        "package.*.time_window.end_time_utc",
        "package.*.time_window.start_time_utc",
        "route.stops.*.zone_id",
    ]


def test_stop_id_mismatch_is_recorded(bundle_factory, service_factory) -> None:
    tables = default_tables()
    tables["package"][ROUTE_ID]["EXTRA"] = {}
    result = _run(bundle_factory, service_factory, "stop_mismatch", tables=tables)
    assert result.all_passed is False
    assert result.route_count == 1
    errors = result.routes[0].errors
    assert any(error.startswith("package_stop_ids_mismatch") for error in errors)


def test_incomplete_matrix_is_recorded(bundle_factory, service_factory) -> None:
    tables = default_tables()
    del tables["travel"][ROUTE_ID]["D1"]["D0"]
    result = _run(bundle_factory, service_factory, "matrix_gap", tables=tables)
    route = result.routes[0]
    assert route.matrix_complete is False
    assert any(error.startswith("matrix_incomplete") for error in route.errors)
    assert result.all_passed is False


def test_nan_travel_time_is_null_and_recorded(bundle_factory, service_factory) -> None:
    tables = default_tables()
    tables["travel"][ROUTE_ID]["D0"]["D1"] = float("nan")
    result = _run(bundle_factory, service_factory, "matrix_nan", tables=tables)
    route = result.routes[0]
    assert route.matrix_complete is False
    assert "travel.*" in route.nan_fields
    assert any(error.startswith("matrix_non_finite") for error in route.errors)
    assert any(error.startswith("matrix_incomplete") for error in route.errors)
    _assert_no_non_finite(result)


def test_incomplete_sequence_is_recorded(bundle_factory, service_factory) -> None:
    tables = default_tables()
    del tables["sequence"][ROUTE_ID]["actual"]["D1"]
    result = _run(bundle_factory, service_factory, "seq_gap", tables=tables)
    route = result.routes[0]
    assert route.sequence_complete is False
    assert any(error.startswith("sequence_incomplete") for error in route.errors)


def test_duplicated_sequence_index_is_recorded(bundle_factory, service_factory) -> None:
    tables = default_tables()
    actual = tables["sequence"][ROUTE_ID]["actual"]
    actual["D1"] = actual["D0"]
    result = _run(bundle_factory, service_factory, "seq_dup", tables=tables)
    route = result.routes[0]
    assert route.sequence_complete is False
    assert any(error.startswith("sequence_not_a_permutation") for error in route.errors)


def test_route_missing_from_one_file_is_not_dropped(bundle_factory, service_factory) -> None:
    tables = default_tables()
    other = "RouteID_other"
    tables["route"][other] = make_route_payload(("ST", "D0", "D1"), "ST")
    tables["package"][other] = make_package_payload(("ST", "D0", "D1"), "ST")
    result = _run(bundle_factory, service_factory, "missing_file", tables=tables)

    assert result.route_count == 2
    assert [route.route_id for route in result.routes] == sorted([ROUTE_ID, other])
    broken = next(route for route in result.routes if route.route_id == other)
    assert "missing_in_file:new_travel_times.json" in broken.errors
    assert "missing_in_file:new_actual_sequences.json" in broken.errors
    assert broken.matrix_complete is False
    assert broken.sequence_complete is False
    assert len(broken.source_hash) == 64
    assert result.all_passed is False


def test_packages_at_the_station_stop_are_recorded(bundle_factory, service_factory) -> None:
    tables = default_tables()
    tables["package"][ROUTE_ID]["ST"]["PackageID_at_station"] = {
        "time_window": {"start_time_utc": float("nan"), "end_time_utc": float("nan")},
        "planned_service_time_seconds": 10.0,
        "dimensions": {"depth_cm": 10.0, "height_cm": 10.0, "width_cm": 10.0},
    }
    result = _run(bundle_factory, service_factory, "station_pkg", tables=tables)
    route = result.routes[0]
    assert any(error.startswith("station_stop_has_packages") for error in route.errors)
    assert route.package_count == 3


def test_nan_service_time_is_recorded(bundle_factory, service_factory) -> None:
    tables = default_tables()
    tables["package"][ROUTE_ID]["D0"]["PackageID_D0_0"]["planned_service_time_seconds"] = float("nan")
    result = _run(bundle_factory, service_factory, "svc_nan", tables=tables)
    route = result.routes[0]
    assert "package.*.planned_service_time_seconds" in route.nan_fields
    assert any(error.startswith("package_service_time_invalid") for error in route.errors)
    _assert_no_non_finite(result)


def test_non_positive_dimension_is_recorded(bundle_factory, service_factory) -> None:
    tables = default_tables()
    tables["package"][ROUTE_ID]["D0"]["PackageID_D0_0"]["dimensions"]["height_cm"] = 0.0
    result = _run(bundle_factory, service_factory, "bad_dim", tables=tables)
    route = result.routes[0]
    assert any(error.startswith("package_dimension_invalid") for error in route.errors)


def test_negative_travel_time_is_kept_and_flagged_as_quality_error(bundle_factory, service_factory) -> None:
    from lowair.benchmark import AmazonValidationAdapter

    tables = default_tables()
    tables["travel"][ROUTE_ID]["D0"]["D1"] = -5.0
    tables["travel"][ROUTE_ID]["D1"]["D0"] = -2.5
    bundle_dir = bundle_factory("neg_travel", tables=tables)
    result = service_factory().run_amazon_integrity("neg_travel")
    route = result.routes[0]

    assert result.all_passed is False
    assert route.matrix_complete is True  # 完整性（所有单元存在且为数值）不因负值改变
    negative_errors = [error for error in route.errors if error.startswith("negative_travel_time:")]
    assert len(negative_errors) == 1
    assert negative_errors[0].startswith("negative_travel_time:count=2")
    assert "D0->D1=-5.0" in negative_errors[0] and "D1->D0=-2.5" in negative_errors[0]
    assert any(note.startswith(f"error {ROUTE_ID}:") and "negative_travel_time" in note for note in result.notes)
    assert any(note.startswith("negative travel times: 2 entries kept as-is") for note in result.notes)

    # 原始负值保留不改写、不截断为 0
    dataset = AmazonValidationAdapter(bundle_dir / "raw").load()
    assert dataset.travel[ROUTE_ID]["D0"]["D1"] == -5.0
    assert dataset.travel[ROUTE_ID]["D1"]["D0"] == -2.5


def test_asymmetric_positive_matrix_is_still_allowed(bundle_factory, service_factory) -> None:
    tables = default_tables()
    tables["travel"][ROUTE_ID]["D0"]["D1"] = 10.0
    tables["travel"][ROUTE_ID]["D1"]["D0"] = 25.0
    result = _run(bundle_factory, service_factory, "asym_positive", tables=tables)
    assert result.all_passed is True
    assert result.routes[0].errors == []


def test_missing_bundle_raises_not_found(service_factory) -> None:
    with pytest.raises(LowairError) as excinfo:
        service_factory().run_amazon_integrity("does_not_exist")
    assert excinfo.value.code == ErrorCode.NOT_FOUND


@pytest.mark.parametrize(
    "bad_case_id", ["../evidence", "a/b", "..", "", "C:\\Windows", "bad id", "包"]
)
def test_path_like_case_id_is_rejected(service_factory, bad_case_id: str) -> None:
    with pytest.raises(LowairError) as excinfo:
        service_factory().run_amazon_integrity(bad_case_id)
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_wrong_digest_is_rejected(bundle_factory, service_factory) -> None:
    bundle_factory("bad_digest", wrong_digest_for=("new_route_data.json",))
    with pytest.raises(LowairError) as excinfo:
        service_factory().run_amazon_integrity("bad_digest")
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_missing_raw_file_is_rejected(bundle_factory, service_factory) -> None:
    bundle_factory("no_raw", omit_files=("new_package_data.json",))
    with pytest.raises(LowairError) as excinfo:
        service_factory().run_amazon_integrity("no_raw")
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_commercial_licence_is_rejected(bundle_factory, service_factory) -> None:
    bundle_factory("commercial", license_id="CC-BY-4.0")
    with pytest.raises(LowairError) as excinfo:
        service_factory().run_amazon_integrity("commercial")
    assert excinfo.value.code == ErrorCode.VALIDATION_ERROR


def test_all_routes_are_reported_when_only_one_fails(bundle_factory, service_factory) -> None:
    tables = default_tables()
    other = "RouteID_other"
    tables["route"][other] = make_route_payload(("ST", "D0", "D1"), "ST")
    tables["package"][other] = make_package_payload(("ST", "D0", "D1"), "ST")
    tables["travel"][other] = deepcopy(tables["travel"][ROUTE_ID])
    tables["sequence"][other] = deepcopy(tables["sequence"][ROUTE_ID])
    del tables["travel"][other]["D0"]["D1"]

    result = _run(bundle_factory, service_factory, "one_bad", tables=tables)
    assert result.route_count == 2
    good = next(route for route in result.routes if route.route_id == ROUTE_ID)
    bad = next(route for route in result.routes if route.route_id == other)
    assert good.errors == []
    assert bad.errors
    assert result.all_passed is False
    assert any(note.startswith("error RouteID_other") for note in result.notes)
    assert math.isfinite(result.runtime_ms)
