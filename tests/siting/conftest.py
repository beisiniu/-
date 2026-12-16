"""siting/decisions 测试共用的路径设置。

夹具目录以唯一模块名加入 sys.path，避免与其他测试目录的 ``fixtures`` 包冲突。
"""

from __future__ import annotations

import sys
from pathlib import Path

_FIXTURES = Path(__file__).resolve().parent / "fixtures"
if str(_FIXTURES) not in sys.path:
    sys.path.insert(0, str(_FIXTURES))
