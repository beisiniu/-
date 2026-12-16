"""benchmark 模块：Amazon 独立业务验证（case_type=amazon_validation）。

只暴露业务验证能力，不进入 Delft 城市链路。
"""

from .adapter import (
    PACKAGE_FILE,
    RAW_FILES,
    ROUTE_FILE,
    SEQUENCE_FILE,
    TRAVEL_FILE,
    AmazonDataset,
    AmazonRawFormatError,
    AmazonValidationAdapter,
    RouteAudit,
)
from .service import ADAPTER_VERSION, BENCHMARK_TASK, RUN_KIND, BenchmarkService

__all__ = [
    "ADAPTER_VERSION",
    "BENCHMARK_TASK",
    "PACKAGE_FILE",
    "RAW_FILES",
    "ROUTE_FILE",
    "RUN_KIND",
    "SEQUENCE_FILE",
    "TRAVEL_FILE",
    "AmazonDataset",
    "AmazonRawFormatError",
    "AmazonValidationAdapter",
    "BenchmarkService",
    "RouteAudit",
]
