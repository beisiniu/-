"""隔离性：适配器不得导入或调用城市路径/选址/仿真模块。"""

from __future__ import annotations

import ast
import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest

from lowair.benchmark import BenchmarkService

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = REPO_ROOT / "src" / "lowair" / "benchmark"
REAL_CASE_ID = "amazon_almrrc13_v1"

FORBIDDEN_MODULE_PREFIXES = (
    "lowair.routing",
    "lowair.siting",
    "lowair.simulation",
    "lowair.roofs",
    "lowair.receivers",
    "lowair.risk",
    "lowair.decisions",
    "lowair.normalize",
    "lowair.case_bundles",
    "lowair.sources",
    "lowair.jobs",
    "lowair.storage",
    "lowair.api",
    "lowair.exports",
    "pyproj",
    "shapely",
    "scipy",
    "simpy",
    "fastapi",
)

FORBIDDEN_ENTRY_POINTS = frozenset(
    {
        "build_network",
        "screen_sites",
        "stratify_candidates",
        "match_receivers",
        "extract_roof_faces",
        "solve",
        "decide_add_one",
        "decide_force_site",
        "decide_outage",
        "generate_task_set",
        "simulate",
        "prepare_case",
        "load_bundle",
        "load_buildings",
        "load_cells",
        "load_weather",
        "raw_cityjson_paths",
    }
)

FORBIDDEN_IDENTIFIERS = frozenset({"bbox_rd", "cell_id", "solution_id", "scenario_id"})


def _module_files() -> list[Path]:
    return sorted(PACKAGE_DIR.glob("*.py"))


def _resolve_import(module_path: Path, node: ast.ImportFrom) -> str:
    parts = module_path.relative_to(REPO_ROOT / "src").with_suffix("").parts
    package_parts = list(parts[:-1])
    if node.level:
        base = package_parts[: len(package_parts) - (node.level - 1)]
    else:
        base = []
    if node.module:
        base = base + node.module.split(".")
    return ".".join(base)


def test_benchmark_sources_do_not_import_city_modules() -> None:
    files = _module_files()
    assert files, "benchmark package sources not found"
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(FORBIDDEN_MODULE_PREFIXES), (
                        f"{path.name} imports {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                module = _resolve_import(path, node)
                assert not module.startswith(FORBIDDEN_MODULE_PREFIXES), (
                    f"{path.name} imports from {module}"
                )


def test_benchmark_sources_do_not_reference_city_entry_points() -> None:
    for path in _module_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id not in FORBIDDEN_ENTRY_POINTS, f"{path.name}: {node.id}"
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_ENTRY_POINTS, f"{path.name}: {node.attr}"
            elif isinstance(node, ast.arg):
                assert node.arg not in FORBIDDEN_IDENTIFIERS, f"{path.name}: {node.arg}"


def test_no_rd_bbox_or_delft_ids_are_required() -> None:
    for path in _module_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id not in FORBIDDEN_IDENTIFIERS, f"{path.name}: {node.id}"
            elif isinstance(node, ast.Attribute):
                assert node.attr not in FORBIDDEN_IDENTIFIERS, f"{path.name}: {node.attr}"


def test_signature_matches_the_frozen_protocol() -> None:
    signature = inspect.signature(BenchmarkService.run_amazon_integrity)
    assert list(signature.parameters) == ["self", "case_id"]
    assert signature.parameters["case_id"].default is inspect.Parameter.empty


def test_running_the_service_does_not_import_city_modules() -> None:
    before = set(sys.modules)
    BenchmarkService().run_amazon_integrity(REAL_CASE_ID)
    added = {
        name
        for name in set(sys.modules) - before
        if name.startswith(("lowair.", "pyproj", "shapely", "scipy", "simpy", "fastapi"))
    }
    assert added == set(), f"unexpected modules imported: {sorted(added)}"


def test_isolation_in_a_clean_subprocess() -> None:
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT / 'src')!r})\n"
        "from lowair.benchmark import BenchmarkService\n"
        f"result = BenchmarkService().run_amazon_integrity({REAL_CASE_ID!r})\n"
        "names = sorted(n for n in sys.modules if n.startswith('lowair'))\n"
        "print(json.dumps({'modules': names, 'routes': result.route_count}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["routes"] == 13
    for name in payload["modules"]:
        assert not name.startswith(FORBIDDEN_MODULE_PREFIXES), name


def test_delft_case_type_is_rejected(bundle_factory, service_factory) -> None:
    from lowair.schemas import ErrorCode, LowairError

    bundle_factory("delft_like", case_type="delft_urban")
    with pytest.raises(LowairError) as excinfo:
        service_factory().run_amazon_integrity("delft_like")
    assert excinfo.value.code == ErrorCode.UNSUPPORTED_CAPABILITY


def test_extra_capability_is_rejected(bundle_factory, service_factory) -> None:
    from lowair.schemas import ErrorCode, LowairError

    bundle_factory(
        "mixed_caps", capabilities=("business_validation", "urban_routing")
    )
    with pytest.raises(LowairError) as excinfo:
        service_factory().run_amazon_integrity("mixed_caps")
    assert excinfo.value.code == ErrorCode.UNSUPPORTED_CAPABILITY
