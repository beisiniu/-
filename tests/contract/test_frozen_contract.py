"""冻结契约自检：任何模块都不得绕过这些约束。"""

from __future__ import annotations

import math

import pytest

from lowair import presets
from lowair.hashing import stable_hash
from lowair.interfaces import (
    BenchmarkService,
    DataService,
    RoofService,
    RoutingService,
    SimulationService,
    SitingService,
    StorageService,
)
from lowair.schemas import (
    SCHEMA_VERSION,
    Building,
    CaseBundle,
    ErrorCode,
    LowairError,
    Route,
    RunKind,
    Site,
    Solution,
)
from lowair.sources import cityjson


def _building(**overrides):
    payload = {
        "building_id": "b1",
        "footprint_rd": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]},
        "roof_max_nap_m": 17.946,
        "ground_nap_m": 1.16,
        "source_feature_id": "f1",
    }
    payload.update(overrides)
    return Building(**payload)


def test_schema_version_is_pinned():
    assert SCHEMA_VERSION == "1.0.0"


def test_extra_fields_are_rejected():
    with pytest.raises(Exception):
        _building(unknown_field=1)


def test_non_finite_numbers_are_rejected():
    with pytest.raises(Exception):
        _building(roof_max_nap_m=math.nan)
    with pytest.raises(Exception):
        _building(roof_max_nap_m=math.inf)


def test_position_requires_two_components():
    with pytest.raises(Exception):
        Site(
            site_id="s1",
            roof_id="r1",
            building_id="b1",
            position_rd=[1.0, 2.0, 3.0],
            roof_nap_m=10.0,
            geometry_screen_status="passed",
        )


def test_route_polyline_requires_xyz():
    with pytest.raises(Exception):
        Route(
            route_id="r1",
            from_id="a",
            to_id="b",
            polyline_rd_nap=[[1.0, 2.0]],
            policy="shortest",
            cruise_nap_m=40.0,
            horizontal_m=1.0,
            vertical_m=1.0,
            flight_s=1.0,
            exposure_metrics={"evaluated": False},
            checks={},
            model_status="feasible",
            evidence_status="derived",
            input_hash="h",
        )


def test_case_bundle_is_a_union_by_case_type():
    bundle = CaseBundle(
        case_id="amazon_almrrc13_v1",
        case_type="amazon_validation",
        source_manifests=[],
        quality_summary={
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
        capabilities=["business_validation"],
        bundle_hash="h",
    )
    assert bundle.bbox_rd is None


def test_error_object_shape():
    error = LowairError(ErrorCode.NO_PATH, "no path", {"from": "a", "to": "b"})
    payload = error.to_dict()
    assert payload["code"] == "NO_PATH"
    assert payload["retryable"] is False
    assert LowairError(ErrorCode.SOURCE_UNAVAILABLE, "x").to_dict()["retryable"] is True


def test_stable_hash_is_order_insensitive_and_deterministic():
    left = stable_hash({"a": 1, "b": [1, 2]})
    right = stable_hash({"b": [1, 2], "a": 1})
    assert left == right
    assert stable_hash({"a": 1}) != stable_hash({"a": 2})


def test_stable_hash_rejects_non_finite():
    with pytest.raises(ValueError):
        stable_hash({"a": math.nan})


def test_cityjson_applies_transform_per_page():
    page_a = cityjson.page_from_data(
        {
            "metadata": {"transform": {"scale": [0.001, 0.001, 0.001], "translate": [100.0, 200.0, 0.0]}},
            "features": [
                {"id": "fa", "vertices": [[0, 0, 0], [1000, 0, 0]], "CityObjects": {"b": {"type": "Building"}}}
            ],
        }
    )
    page_b = cityjson.page_from_data(
        {
            "metadata": {"transform": {"scale": [0.01, 0.01, 0.01], "translate": [10.0, 20.0, 1.0]}},
            "features": [
                {"id": "fb", "vertices": [[0, 0, 0], [100, 0, 0]], "CityObjects": {"b": {"type": "Building"}}}
            ],
        }
    )
    first = next(cityjson.iter_features(page_a))
    second = next(cityjson.iter_features(page_b))
    assert first.vertices[1].tolist() == [101.0, 200.0, 0.0]
    assert second.vertices[1].tolist() == [11.0, 20.0, 1.0]


def test_cityjson_requires_transform():
    with pytest.raises(ValueError):
        cityjson.page_from_data({"metadata": {}, "features": []})


def test_cityjson_rejects_foreign_pagination_host():
    with pytest.raises(ValueError):
        cityjson.assert_allowed_host("https://evil.example.com/collections/pand/items")


def test_presets_are_valid_teaching_assumptions():
    aircraft = presets.AIRCRAFT_TEMPLATES["teaching_quad_2kg"]
    assert aircraft.fleet_per_site >= 1
    assert 0 < aircraft.reserve_ratio < 1
    assert presets.GOODS_TEMPLATES["parcel_small"].evidence_status.value == "assumed"
    assert presets.DEFAULT_ROUTE_CONFIG.cruise_nap_m > 0


def test_interfaces_expose_the_frozen_methods():
    for protocol, methods in (
        (DataService, ("list_cases", "prepare_case", "load_bundle", "load_buildings", "load_cells", "load_weather", "raw_cityjson_paths")),
        (RoofService, ("extract_roof_faces", "screen_sites", "stratify_candidates", "match_receivers")),
        (RoutingService, ("build_network",)),
        (SitingService, ("solve", "decide_add_one", "decide_force_site", "decide_outage")),
        (SimulationService, ("generate_task_set", "simulate")),
        (BenchmarkService, ("run_amazon_integrity",)),
        (StorageService, ("create_app",)),
    ):
        for method in methods:
            assert hasattr(protocol, method), f"{protocol.__name__}.{method}"


def test_solution_records_solver_state_honestly():
    solution = Solution(
        solution_id="s1",
        algorithm="milp",
        selected_sites=["site1"],
        assignments=[],
        objective={"coverage_weight": 10.0},
        coverage_metrics={
            "total_weight": 10.0,
            "covered_weight": 10.0,
            "coverage_ratio": 1.0,
        },
        status=0,
        solver_message="ok",
        mip_gap=0.0,
        runtime_ms=1.0,
        input_hash="h",
    )
    assert int(solution.status) == 0
    assert RunKind.SITING.value == "siting"
