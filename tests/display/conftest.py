"""tests/display 共用夹具：每个测试一个临时 data_root 与合成案例包。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lowair.display import build_display_package
from synthetic_case import CASE_ID, write_synthetic_case


@pytest.fixture()
def synthetic_root(tmp_path: Path) -> Path:
    data_root = tmp_path / "data"
    write_synthetic_case(data_root, CASE_ID)
    return data_root


@pytest.fixture()
def synthetic_manifest(synthetic_root: Path) -> dict[str, Any]:
    return build_display_package(CASE_ID, data_root=synthetic_root)
