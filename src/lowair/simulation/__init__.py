"""simulation 模块：合成任务集生成与一天任务事件仿真。

对外入口是 :class:`SimulationService`（签名冻结于 lowair.interfaces）。
"""

from .engine import run_simulation
from .metrics import build_metrics, percentile_linear
from .service import SimulationService
from .tasks import compute_task_set_hash, generate_task_set

__all__ = [
    "SimulationService",
    "build_metrics",
    "compute_task_set_hash",
    "generate_task_set",
    "percentile_linear",
    "run_simulation",
]
