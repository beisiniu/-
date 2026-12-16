"""共享枚举、错误码与基础类型。本目录由总协调者冻结，其他模块只读不改。"""

from __future__ import annotations

import math
from enum import IntEnum, StrEnum
from typing import Annotated, Any, Optional

from pydantic import Field

SCHEMA_VERSION = "1.0.0"

FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
OptFiniteFloat = Optional[FiniteFloat]


class CaseType(StrEnum):
    DELFT_URBAN = "delft_urban"
    AMAZON_VALIDATION = "amazon_validation"


class Capability(StrEnum):
    URBAN_ROUTING = "urban_routing"
    SITING = "siting"
    SIMULATION = "simulation"
    BUSINESS_VALIDATION = "business_validation"


class ServiceMode(StrEnum):
    LOCAL = "local"
    FLIGHT = "flight"


class RoutePolicy(StrEnum):
    SHORTEST = "shortest"
    LOW_EXPOSURE = "low_exposure"


class EvidenceStatus(StrEnum):
    OBSERVED = "observed"
    DERIVED = "derived"
    ASSUMED = "assumed"
    UNKNOWN = "unknown"
    NOT_ASSESSED = "not_assessed"
    NOT_APPLICABLE = "not_applicable"


class GeometryScreenStatus(StrEnum):
    PASSED = "passed"
    REJECTED = "rejected"


class PermissionStatus(StrEnum):
    UNKNOWN = "unknown"


class ModelStatus(StrEnum):
    FEASIBLE = "feasible"
    INFEASIBLE = "infeasible"
    NOT_EVALUATED = "not_evaluated"


class SitingAlgorithm(StrEnum):
    RANDOM = "random"
    GREEDY = "greedy"
    MILP = "milp"


class SolverStatus(IntEnum):
    OPTIMAL = 0
    LIMIT_REACHED = 1
    INFEASIBLE = 2
    UNBOUNDED = 3
    ERROR = 4


class DecisionKind(StrEnum):
    ADD_ONE = "add_one"
    FORCE_SITE = "force_site"
    OUTAGE = "outage"


class TaskStatus(StrEnum):
    RELEASED = "released"
    ASSIGNED = "assigned"
    QUEUED = "queued"
    LOADING = "loading"
    OUTBOUND = "outbound"
    HANDOVER = "handover"
    LOCAL_HANDOVER = "local_handover"
    DELIVERED = "delivered"
    RETURNING = "returning"
    TURNAROUND_COMPLETE = "turnaround_complete"
    REJECTED = "rejected"
    OVERDUE = "overdue"
    UNFINISHED = "unfinished"


class EventType(StrEnum):
    RELEASED = "released"
    ASSIGNED = "assigned"
    QUEUED = "queued"
    LOADING = "loading"
    TAKEOFF = "takeoff"
    OUTBOUND = "outbound"
    HANDOVER = "handover"
    LOCAL_HANDOVER = "local_handover"
    DELIVERED = "delivered"
    RETURNING = "returning"
    LANDED = "landed"
    TURNAROUND_COMPLETE = "turnaround_complete"
    REJECTED = "rejected"
    OVERDUE = "overdue"
    UNFINISHED = "unfinished"


class RunKind(StrEnum):
    PREPARE = "prepare"
    NETWORK = "network"
    SITING = "siting"
    DECISION = "decision"
    TASK_SET = "task_set"
    BENCHMARK = "benchmark"
    SIMULATION = "simulation"
    EXPERIMENT = "experiment"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class ErrorCode(StrEnum):
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    PARTIAL_DATA = "PARTIAL_DATA"
    CRS_MISMATCH = "CRS_MISMATCH"
    MISSING_HEIGHT = "MISSING_HEIGHT"
    UNKNOWN_POPULATION = "UNKNOWN_POPULATION"
    NO_RECEIVER = "NO_RECEIVER"
    NO_PATH = "NO_PATH"
    WEATHER_LIMIT = "WEATHER_LIMIT"
    PAYLOAD_LIMIT = "PAYLOAD_LIMIT"
    ENDURANCE_LIMIT = "ENDURANCE_LIMIT"
    SLA_LIMIT = "SLA_LIMIT"
    STALE_INPUT = "STALE_INPUT"
    SOLVER_LIMIT = "SOLVER_LIMIT"
    JOB_INTERRUPTED = "JOB_INTERRUPTED"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


RETRYABLE_CODES = frozenset(
    {ErrorCode.SOURCE_UNAVAILABLE, ErrorCode.JOB_INTERRUPTED, ErrorCode.SOLVER_LIMIT}
)


class LowairError(Exception):
    """统一错误对象；API 层直接序列化为 code/message/details/retryable。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        details: dict[str, Any] | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.retryable = RETRYABLE_CODES.__contains__(code) if retryable is None else retryable

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": str(self.code),
            "message": self.message,
            "details": self.details,
            "retryable": self.retryable,
        }


def ensure_finite(value: Any, path: str = "value") -> Any:
    """NaN/Infinity 不允许进入对象、缓存或 API。"""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite number at {path}")
        return value
    if isinstance(value, (list, tuple)):
        return [ensure_finite(v, f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, dict):
        return {k: ensure_finite(v, f"{path}.{k}") for k, v in value.items()}
    return value
