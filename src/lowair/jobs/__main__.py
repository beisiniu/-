"""计算 worker 进程入口：``python -m lowair.jobs``。"""

from __future__ import annotations

import sys

from .worker import main

if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
