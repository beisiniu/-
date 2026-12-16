"""离线复算入口脚本（等价于 ``python -m lowair.exports.replay``，自动加入 src 路径）。

用法（仓库根目录）：
    ./.venv/Scripts/python.exe -X utf8 scripts/verify_export_replay.py <export.zip> \
        --case-bundle data/case_bundles/delft_500m_v1 [--out replay_report.json]

只读导出包与案例包；解包与中间结果只写系统临时目录；退出码 0/1。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from lowair.exports.replay import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
