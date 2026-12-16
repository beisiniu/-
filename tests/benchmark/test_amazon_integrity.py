"""真实 13 条 Amazon 样本的完整性校验结果。"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from lowair.benchmark import BenchmarkService
from lowair.schemas import BenchmarkResult, ensure_finite

REPO_ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = REPO_ROOT / "evidence"
REAL_CASE_ID = "amazon_almrrc13_v1"


def test_thirteen_routes_all_pass(real_result: BenchmarkResult) -> None:
    assert real_result.case_id == REAL_CASE_ID
    assert real_result.route_count == 13
    assert len(real_result.routes) == 13
    assert real_result.all_passed is True
    assert [route.errors for route in real_result.routes] == [[] for _ in range(13)]


def test_route_records_are_structurally_consistent(real_result: BenchmarkResult) -> None:
    for route in real_result.routes:
        assert route.route_id.startswith("RouteID_")
        assert route.station_code
        assert route.date and route.date.startswith("2018-")
        assert route.stop_count > 0
        assert route.package_count > 0
        assert route.matrix_shape == [route.stop_count, route.stop_count]
        assert route.matrix_complete is True
        assert route.sequence_complete is True
        assert route.mass_observed is False
        assert len(route.source_hash) == 64
        assert route.nan_fields == sorted(route.nan_fields)


def test_totals(real_result: BenchmarkResult) -> None:
    assert real_result.total_stops == sum(r.stop_count for r in real_result.routes) == 2051
    assert real_result.total_packages == sum(r.package_count for r in real_result.routes) == 3129


def test_run_kind_and_isolation_are_recorded(real_result: BenchmarkResult) -> None:
    notes = "\n".join(real_result.notes)
    assert "run_kind=benchmark" in notes
    assert "task=amazon_integrity" in notes
    assert "no city routing, siting or Delft simulation entry point is called" in notes
    assert "RD bbox, cell_id and solution_id are not required" in notes


def test_real_routes_have_no_negative_travel_times(real_result: BenchmarkResult) -> None:
    for route in real_result.routes:
        assert not any(error.startswith("negative_travel_time:") for error in route.errors)
    assert real_result.all_passed is True
    assert any(note.startswith("negative travel times: 0 entries kept as-is") for note in real_result.notes)
    assert any(note.startswith("all_passed semantics:") for note in real_result.notes)


def test_license_is_non_commercial(real_result: BenchmarkResult) -> None:
    assert real_result.license_id == "CC-BY-NC-4.0"
    assert any("non-commercial" in note for note in real_result.notes)


def test_no_non_finite_number_reaches_the_result(real_result: BenchmarkResult) -> None:
    def reject(constant: str) -> None:
        raise AssertionError(f"non-finite constant in serialised result: {constant}")

    payload = json.loads(real_result.model_dump_json(), parse_constant=reject)
    ensure_finite(payload, "result")
    assert math.isfinite(real_result.runtime_ms)
    assert real_result.runtime_ms >= 0.0


def test_result_is_reproducible(real_service: BenchmarkService) -> None:
    first = real_service.run_amazon_integrity(REAL_CASE_ID)
    second = real_service.run_amazon_integrity(REAL_CASE_ID)
    assert first.input_hash == second.input_hash
    assert [route.model_dump() for route in first.routes] == [
        route.model_dump() for route in second.routes
    ]
    assert first.total_packages == second.total_packages
    assert first.total_stops == second.total_stops
    assert first.all_passed == second.all_passed
    assert first.notes == second.notes


def test_input_hash_is_content_derived(real_result: BenchmarkResult) -> None:
    assert len(real_result.input_hash) == 64
    assert real_result.input_hash == real_result.input_hash.lower()


def test_cross_check_with_research_evidence(real_result: BenchmarkResult) -> None:
    """与 evidence/amazon_integrity_result.json 逐条对照（研究证据只作交叉核对）。"""

    path: Path = EVIDENCE_DIR / "amazon_integrity_result.json"
    if not path.is_file():
        pytest.skip("research evidence not available")
    evidence = json.loads(path.read_text(encoding="utf-8"))

    assert evidence["route_count"] == real_result.route_count
    assert evidence["id_sets_equal"] is True
    assert evidence["all_matrices_complete"] is True
    assert evidence["all_sequences_complete"] is True

    by_key = {
        (route.station_code, route.date, route.stop_count, route.package_count): route
        for route in real_result.routes
    }
    assert len(by_key) == 13

    nan_by_route: dict[str, dict[str, int]] = {}
    for note in real_result.notes:
        if note.startswith("nan "):
            route_id, _, detail = note[len("nan ") :].partition(": ")
            nan_by_route[route_id] = {
                key: int(value) for key, value in (item.split("=") for item in detail.split(", "))
            }

    for entry in evidence["summary"]:
        key = (entry["station"], entry["date"], entry["stops"], entry["packages"])
        route = by_key[key]
        assert route.matrix_complete is entry["matrix_complete"]
        assert route.sequence_complete is entry["sequence_complete"]
        assert entry["dropoffs"] == route.stop_count - 1
        counts = nan_by_route[route.route_id]
        assert counts["package.*.time_window.start_time_utc"] == entry["sparse_time_windows"]
        assert counts["package.*.time_window.end_time_utc"] == entry["sparse_time_windows"]
