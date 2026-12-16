"""案例包 data/case_bundles/amazon_almrrc13_v1 的结构、许可与来源记录。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lowair.hashing import file_sha256, stable_hash
from lowair.schemas import CaseBundle, QualitySummary

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE_DIR = REPO_ROOT / "data" / "case_bundles" / "amazon_almrrc13_v1"
EVIDENCE_DIR = REPO_ROOT / "evidence"
CASE_ID = "amazon_almrrc13_v1"

RAW_FILES = (
    "new_route_data.json",
    "new_package_data.json",
    "new_travel_times.json",
    "new_actual_sequences.json",
)


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads((BUNDLE_DIR / "manifest.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def quality() -> dict:
    return json.loads((BUNDLE_DIR / "quality.json").read_text(encoding="utf-8"))


def test_bundle_layout() -> None:
    assert (BUNDLE_DIR / "manifest.json").is_file()
    assert (BUNDLE_DIR / "quality.json").is_file()
    assert (BUNDLE_DIR / "licenses").is_dir()
    assert (BUNDLE_DIR / "raw").is_dir()
    for name in RAW_FILES:
        assert (BUNDLE_DIR / "raw" / name).is_file()
    assert (BUNDLE_DIR / "raw" / "request_record.json").is_file()


def test_manifest_required_fields(manifest: dict) -> None:
    assert manifest["schema_version"] == "1.0.0"
    assert manifest["case_id"] == CASE_ID
    assert manifest["case_type"] == "amazon_validation"
    assert manifest["capabilities"] == ["business_validation"]
    assert manifest["bbox_rd"] is None
    assert isinstance(manifest["data_identity"], str) and manifest["data_identity"]
    assert isinstance(manifest["bundle_hash"], str) and len(manifest["bundle_hash"]) == 64
    assert "not Delft demand" in manifest["data_identity"]


def test_source_manifests_declare_url_license_digest_and_size(manifest: dict) -> None:
    by_id = {entry["source_id"]: entry for entry in manifest["source_manifests"]}
    for name in RAW_FILES:
        entry = by_id[name]
        assert entry["url"].startswith("https://amazon-last-mile-challenges.s3.us-west-2.amazonaws.com/")
        assert entry["license_id"] == "CC-BY-NC-4.0"
        assert entry["license_url"].startswith("https://creativecommons.org/licenses/by-nc/")
        assert entry["attribution"]
        assert entry["retrieved_utc"] == "2026-12-14"
        assert entry["crs"] == "EPSG:4326"
        assert len(entry["sha256"]) == 64
        assert entry["bytes"] > 0


def test_manifest_digests_match_the_files_on_disk(manifest: dict) -> None:
    by_id = {entry["source_id"]: entry for entry in manifest["source_manifests"]}
    for name in RAW_FILES:
        path = BUNDLE_DIR / "raw" / name
        assert file_sha256(path) == by_id[name]["sha256"]
        assert path.stat().st_size == by_id[name]["bytes"]


def test_bundle_matches_the_research_probe(manifest: dict) -> None:
    probe_path = EVIDENCE_DIR / "amazon_source_probe.json"
    if not probe_path.is_file():
        pytest.skip("research probe not available")
    probe = json.loads(probe_path.read_text(encoding="utf-8"))
    by_id = {entry["source_id"]: entry for entry in manifest["source_manifests"]}
    for entry in probe["results"]:
        assert by_id[entry["file"]]["sha256"] == entry["sha256"]
        assert by_id[entry["file"]]["bytes"] == entry["bytes"]
        assert by_id[entry["file"]]["url"] == entry["url"]


def test_bundle_hash_is_recomputable(manifest: dict) -> None:
    payload = {key: value for key, value in manifest.items() if key != "bundle_hash"}
    assert stable_hash(payload) == manifest["bundle_hash"]
    assert manifest["bundle_hash_algorithm"].startswith("lowair.hashing.stable_hash")


def test_manifest_is_case_bundle_compatible(manifest: dict) -> None:
    fields = {
        "case_id",
        "schema_version",
        "case_type",
        "bbox_rd",
        "source_manifests",
        "quality_summary",
        "capabilities",
        "bundle_hash",
    }
    bundle = CaseBundle.model_validate({key: manifest[key] for key in fields})
    assert bundle.case_type == "amazon_validation"
    assert [str(capability) for capability in bundle.capabilities] == ["business_validation"]
    assert bundle.bbox_rd is None


def test_quality_json_matches_manifest_and_schema(manifest: dict, quality: dict) -> None:
    assert quality == manifest["quality_summary"]
    summary = QualitySummary.model_validate(quality)
    assert summary.partial is False
    assert summary.building_count == 0
    assert summary.demand_cell_count == 0
    assert any("CC BY-NC 4.0" in warning for warning in summary.warnings)
    assert any("NaN" in warning for warning in summary.warnings)


def test_licence_text_is_stored_and_recorded(manifest: dict) -> None:
    entry = manifest["licenses"][0]
    assert entry["license_id"] == "CC-BY-NC-4.0"
    assert "non-commercial" in entry["restriction"]
    path = BUNDLE_DIR / entry["path"]
    assert path.is_file()
    assert file_sha256(path) == entry["sha256"]
    assert path.stat().st_size == entry["bytes"]
    text = path.read_bytes().decode("cp1252")
    assert "Attribution-NonCommercial 4.0 International" in text


def test_request_record_documents_every_download(manifest: dict) -> None:
    record = json.loads((BUNDLE_DIR / "raw" / "request_record.json").read_text(encoding="utf-8"))
    assert record["case_id"] == CASE_ID
    assert record["retrieved_utc_precision"] == "date"
    files = {entry["file"]: entry for entry in record["requests"]}
    assert set(files) == set(RAW_FILES) | {"amazon_license.txt"}
    for name, entry in files.items():
        assert entry["url"].startswith("https://")
        assert entry["http_status"] == 200
        assert entry["retrieved_utc"] == "2026-12-14"
        path = BUNDLE_DIR / entry["local_path"]
        assert file_sha256(path) == entry["sha256"]
        assert path.stat().st_size == entry["bytes"]


def test_no_delft_layers_are_declared(manifest: dict) -> None:
    assert manifest["processing"]["normalized_layers"] == []
    assert manifest["processing"]["computational_layers"] == []
    assert manifest["derived_dependencies"] == []
    assert not (BUNDLE_DIR / "normalized").exists()
    assert not (BUNDLE_DIR / "computational").exists()


def test_bundle_is_the_sample_only(manifest: dict) -> None:
    raw_bytes = sum(
        (BUNDLE_DIR / "raw" / name).stat().st_size for name in RAW_FILES
    )
    assert raw_bytes == 5_229_222
    assert any("3.33 GB" in note for note in manifest["notes"])
