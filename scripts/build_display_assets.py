#!/usr/bin/env python
"""构建真实 LoD2.2 显示派生包（D14 / 任务书 11.5）。

用法（Git Bash，仓库根）::

    PYTHONPATH=src ./.venv/Scripts/python.exe scripts/build_display_assets.py --case delft_500m_v1
    PYTHONPATH=src ./.venv/Scripts/python.exe scripts/build_display_assets.py --all
    PYTHONPATH=src ./.venv/Scripts/python.exe scripts/build_display_assets.py --case delft_500m_v1 --force

输出：``<data_root>/display/<case_id>/lod22-v1/manifest.json`` 与 ``tiles/<tile_id>.json``。
幂等：case_hash + render_version 匹配时复用已有包（不重写瓦片）；--force 强制重建。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from lowair.case_bundles import paths as bundle_paths  # noqa: E402
from lowair.display import RENDER_VERSION, display_root  # noqa: E402
from lowair.schemas import LowairError  # noqa: E402


def _discover_cases(data_root: Path | None) -> list[str]:
    root = Path(data_root).resolve() if data_root is not None else (ROOT / "data")
    bundles = bundle_paths.bundle_root(root / "case_bundles")
    case_ids: list[str] = []
    for directory in bundle_paths.list_case_dirs(bundles):
        try:
            manifest = json.loads((directory / "manifest.json").read_bytes())
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(manifest, dict):
            continue
        raw_files = manifest.get("raw_files")
        has_pages = isinstance(raw_files, list) and any(
            isinstance(entry, dict) and entry.get("role") == "cityjson_page" for entry in raw_files
        )
        if has_pages:
            case_ids.append(directory.name)
    return case_ids


def _format_summary(manifest: dict[str, Any], elapsed_s: float, data_root: Path | None) -> str:
    counts = manifest.get("counts", {})
    modes = manifest.get("render_modes", {})
    quality = manifest.get("quality", {})
    lines = [
        f"case={manifest.get('case_id')} render_version={manifest.get('render_version')} "
        f"case_hash={str(manifest.get('case_hash'))[:16]}... elapsed_s={elapsed_s:.2f}",
        "  buildings={buildings} lod22={lod22} lower_lod={lower} extruded={extruded} "
        "missing_height={missing} decode_failed={failed}".format(
            buildings=counts.get("buildings"),
            lod22=modes.get("source_lod22"),
            lower=modes.get("source_lower_lod"),
            extruded=modes.get("extruded_footprint"),
            missing=modes.get("missing_height"),
            failed=modes.get("decode_failed"),
        ),
        "  tiles={tiles} faces={faces} vertices={vertices} triangles={triangles} "
        "roof_ids={roof_ids} failed_faces={failed_faces}".format(
            tiles=counts.get("tiles"),
            faces=counts.get("faces"),
            vertices=counts.get("vertices"),
            triangles=counts.get("triangles"),
            roof_ids=counts.get("unique_roof_ids"),
            failed_faces=counts.get("failed_faces"),
        ),
        "  max_coordinate_error_m={coord:.8f} max_area_error_m2={area:.3e} "
        "max_planarity_deviation_m={plan:.4f} warnings={warnings}".format(
            coord=float(quality.get("max_coordinate_error_m") or 0.0),
            area=float(quality.get("max_area_error_m2") or 0.0),
            plan=float(quality.get("max_planarity_deviation_m") or 0.0),
            warnings=len(manifest.get("warnings") or []),
        ),
    ]
    root = Path(data_root).resolve() if data_root is not None else (ROOT / "data")
    out_dir = (display_root(root) / str(manifest.get("case_id")) / RENDER_VERSION)
    manifest_file = out_dir / "manifest.json"
    if manifest_file.is_file():
        total_bytes = manifest_file.stat().st_size + sum(
            int(entry.get("bytes") or 0) for entry in manifest.get("tiles") or []
        )
        lines.append(
            f"  output={out_dir} manifest_bytes={manifest_file.stat().st_size} "
            f"package_bytes={total_bytes} ({total_bytes / (1024 * 1024):.2f} MiB)"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build LoD2.2 display asset packages from frozen case bundles.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--case", dest="case_id", help="case_id, e.g. delft_500m_v1")
    group.add_argument("--all", action="store_true", help="build every case bundle that has CityJSON pages")
    parser.add_argument("--force", action="store_true", help="rebuild even if case_hash+render_version match")
    parser.add_argument("--data-root", default=None, help="data root containing case_bundles/ (default: <repo>/data)")
    args = parser.parse_args(argv)

    from lowair.display import build_display_package

    data_root = Path(args.data_root).resolve() if args.data_root else None
    if args.all:
        case_ids = _discover_cases(data_root)
        if not case_ids:
            print("no case bundles with CityJSON pages found", file=sys.stderr)
            return 1
    else:
        case_ids = [args.case_id]

    exit_code = 0
    for case_id in case_ids:
        started = time.perf_counter()
        try:
            manifest = build_display_package(case_id, data_root=data_root, force=args.force)
        except LowairError as exc:
            print(f"case={case_id} FAILED: {exc.code}: {exc.message} details={exc.details}", file=sys.stderr)
            exit_code = 1
            continue
        except Exception as exc:  # noqa: BLE001
            print(f"case={case_id} FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
            exit_code = 1
            continue
        elapsed = time.perf_counter() - started
        print(_format_summary(manifest, elapsed, data_root))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
