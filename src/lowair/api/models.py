"""本层新增的响应模型（``schemas/api.py`` 未覆盖的部分）。

冻结文件只定义请求与最基础响应；这里补充列表分页、运行详情、事件分页、
场景与导出响应。所有模型都禁止额外字段并使用冻结枚举/对象。
"""

from __future__ import annotations

from typing import Any, Optional

from pydantic import Field

from lowair.schemas import Event, Run, Scenario, SourceManifest
from lowair.schemas.api import ArtifactResponse, RunSummary
from lowair.schemas.objects import FrozenModel


class ScenarioSummary(FrozenModel):
    scenario_id: str
    case_id: str
    config_hash: str
    created_at: str
    candidate_count: int = 0
    receiver_count: int = 0


class ScenarioDetail(FrozenModel):
    scenario: Scenario
    case_id: str
    created_at: str
    candidate_count: int = 0
    receiver_count: int = 0
    extras: dict[str, Any] = Field(default_factory=dict)


class ScenarioCreateResponse(FrozenModel):
    scenario_id: str
    case_id: str
    config_hash: str
    created_at: str
    candidate_count: int = 0
    receiver_count: int = 0


class ScenarioListResponse(FrozenModel):
    items: list[ScenarioSummary] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class RunListResponse(FrozenModel):
    items: list[RunSummary] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class RunDetail(FrozenModel):
    run: Run
    case_id: Optional[str] = None
    params: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    sources: list[SourceManifest] = Field(default_factory=list)
    artifacts: list[ArtifactResponse] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    job_id: Optional[str] = None
    progress: float = 0.0
    stage: Optional[str] = None
    message: Optional[str] = None


class EventPage(FrozenModel):
    run_id: str
    items: list[Event] = Field(default_factory=list)
    offset: int = 0
    limit: int = 200
    has_more: bool = False
    total: Optional[int] = None


class ExportResponse(FrozenModel):
    export_id: str
    artifact_id: str
    filename: str
    bytes: int
    sha256: str
    run_ids: list[str] = Field(default_factory=list)
    requested_run_ids: list[str] = Field(default_factory=list)
    created_at: str
    file_count: int = 0
    manifest_version: Optional[str] = None
    package_type: Optional[str] = None
    recompute_capable: Optional[bool] = None
    missing_for_recompute: list[str] = Field(default_factory=list)
    report_only_runs: list[str] = Field(default_factory=list)


__all__ = [
    "EventPage",
    "ExportResponse",
    "RunDetail",
    "RunListResponse",
    "ScenarioCreateResponse",
    "ScenarioDetail",
    "ScenarioListResponse",
    "ScenarioSummary",
]
