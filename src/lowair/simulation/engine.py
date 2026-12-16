"""一天任务仿真引擎（SimPy 单一离散事件引擎，不做飞控仿真）。

实现要点（03 契约 §4/§6）：
- 每站一个调度器，机队按配置数量生成；同一架机同一时刻只跑一个任务。
- 装载、去程、交接、末端代理、返程、周转全部占用无人机；
  保守默认：无人机在接收端地面等待末端交付完成后再返程，不模拟空中悬停。
- ``service_mode=local`` 走 released → local_handover → delivered：
  不产生任何起飞/返程事件，不占无人机，不做天气/续航检查，只累加固定处理时长，
  并声明“地面交接能力无限”这一假设；local 与 flight 分开统计。
- 事件按 (time_s, sequence) 排序输出，回放只依赖后端事件。
- 停止时刻：``drain_queue=True`` 时运行到 ``horizon_s``；
  ``drain_queue=False`` 时在释放窗口结束时刻停止（仍不超过 ``horizon_s``）。
  停止时刻当刻完成的事件算完成（闭区间），未交付的任务记 unfinished。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Iterator, Sequence

import simpy

from ..hashing import stable_hash
from ..schemas import (
    AircraftConfig,
    Assignment,
    DemandCell,
    Event,
    NetworkResult,
    Route,
    ServiceEdge,
    SimulationConfig,
    SimulationResult,
    Solution,
    Task,
    TaskSet,
)
from ..schemas.common import ErrorCode, EventType, LowairError, ServiceMode, TaskStatus
from .metrics import build_metrics

LOGGER = logging.getLogger(__name__)

ENGINE_ID = "lowair.simulation.engine/1"

#: 运行到 stop_s + HORIZON_EPS，使恰好落在停止时刻的事件也能被处理。
#: 进程内部再用 ``now <= stop_s`` 判定，越界动作一律放弃且不改状态。
HORIZON_EPS = 1e-9

#: D11 逐站机队映射的安全上限（防止明显非法/失控的总机队配置静默进入仿真）
MAX_TOTAL_FLEET = 1000


def validate_fleet_by_site(
    mapping: Any,
    selected_sites: Sequence[str],
    *,
    label: str,
) -> dict[str, int]:
    """D11 校验逐站机队映射：键必须恰好等于被选站点集合，值为非负整数，总和有界。

    非法映射一律 ``LowairError(VALIDATION_ERROR)``；返回规范化后的 dict。
    """

    if not isinstance(mapping, dict):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"{label}.fleet_by_site 必须是 站点ID → 非负整数 的映射",
            {"field": f"{label}.fleet_by_site"},
        )
    selected = set(str(site_id) for site_id in selected_sites)
    keys = set(mapping.keys())
    if keys != selected:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"{label}.fleet_by_site 的键必须恰好等于被选站点集合",
            {
                "field": f"{label}.fleet_by_site",
                "missing_site_ids": sorted(selected - keys),
                "unexpected_site_ids": sorted(str(key) for key in keys - selected),
            },
        )
    cleaned: dict[str, int] = {}
    for site_id in sorted(selected):
        count = mapping[site_id]
        if isinstance(count, bool) or not isinstance(count, int):
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"{label}.fleet_by_site[{site_id}] 必须是非负整数，收到 {count!r}",
                {"field": f"{label}.fleet_by_site", "site_id": site_id, "value": repr(count)},
            )
        if count < 0:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"{label}.fleet_by_site[{site_id}] 必须是非负整数，收到 {count}",
                {"field": f"{label}.fleet_by_site", "site_id": site_id, "value": count},
            )
        cleaned[site_id] = int(count)
    total = sum(cleaned.values())
    if total > MAX_TOTAL_FLEET:
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"{label}.fleet_by_site 总机数 {total} 超过上限 {MAX_TOTAL_FLEET}",
            {
                "field": f"{label}.fleet_by_site",
                "total_drones": total,
                "max_total_fleet": MAX_TOTAL_FLEET,
            },
        )
    return cleaned


class _Record:
    """单个任务在仿真中的运行期状态（不进入对外契约）。"""

    __slots__ = (
        "index",
        "task_id",
        "cell_id",
        "quantity",
        "volume_cm3",
        "mass_kg_assumed",
        "release_s",
        "due_s",
        "priority",
        "site_id",
        "service_mode",
        "drone_id",
        "status",
        "reason",
        "loading_s",
        "outbound_s",
        "handover_s",
        "last_leg_s",
        "return_s",
        "turnaround_s",
        "service_s",
        "sortie_s",
        "lst",
        "reject_reason",
        "released",
        "rejected",
        "delivered",
        "unfinished",
        "overdue_marked",
        "in_queue",
        "dispatched",
        "released_at",
        "assigned_at",
        "queued_at",
        "loading_at",
        "takeoff_at",
        "outbound_at",
        "handover_at",
        "delivered_at",
        "returning_at",
        "landed_at",
        "turnaround_at",
    )

    def __init__(self, index: int, task: Task) -> None:
        self.index = index
        self.task_id = task.task_id
        self.cell_id = task.cell_id
        self.quantity = task.quantity
        self.volume_cm3 = float(task.volume_cm3)
        self.mass_kg_assumed = float(task.mass_kg_assumed)
        self.release_s = float(task.release_s)
        self.due_s = float(task.due_s)
        self.priority = int(task.priority)
        self.site_id: str | None = None
        self.service_mode: ServiceMode | None = None
        self.drone_id: str | None = None
        self.status: TaskStatus = TaskStatus.RELEASED
        self.reason: ErrorCode | None = None
        self.loading_s = 0.0
        self.outbound_s = 0.0
        self.handover_s = 0.0
        self.last_leg_s = 0.0
        self.return_s = 0.0
        self.turnaround_s = 0.0
        self.service_s = 0.0
        self.sortie_s = 0.0
        self.lst = 0.0
        self.reject_reason: ErrorCode | None = None
        self.released = False
        self.rejected = False
        self.delivered = False
        self.unfinished = False
        self.overdue_marked = False
        self.in_queue = False
        self.dispatched = False
        self.released_at: float | None = None
        self.assigned_at: float | None = None
        self.queued_at: float | None = None
        self.loading_at: float | None = None
        self.takeoff_at: float | None = None
        self.outbound_at: float | None = None
        self.handover_at: float | None = None
        self.delivered_at: float | None = None
        self.returning_at: float | None = None
        self.landed_at: float | None = None
        self.turnaround_at: float | None = None


class _SiteDispatcher:
    """单个站点的机队与等待队列。

    调度器只在“当前时刻已排定的事件全部处理完”之后才做派工与过期判定
    （恢复后先让出一个零延时），因此同一时刻的先后顺序完全由引擎决定，可复现。
    """

    def __init__(self, engine: "_Engine", site_id: str, drone_ids: Sequence[str]) -> None:
        self._engine = engine
        self.site_id = site_id
        self._free: list[str] = list(drone_ids)
        self._queue: list[_Record] = []
        self._wake = engine.env.event()

    @property
    def queue(self) -> list[_Record]:
        return self._queue

    @property
    def free_drones(self) -> list[str]:
        return self._free

    def enqueue(self, rec: _Record) -> None:
        self._queue.append(rec)
        rec.in_queue = True
        self._engine.on_queue_change(1)
        self.wake()

    def discard(self, rec: _Record) -> None:
        self._queue = [item for item in self._queue if item is not rec]
        rec.in_queue = False
        self._engine.on_queue_change(-1)

    def release(self, drone_id: str) -> None:
        self._free.append(drone_id)
        self._free.sort()
        self.wake()

    def wake(self) -> None:
        if not self._wake.triggered:
            self._wake.succeed()

    def run(self) -> Iterator[Any]:
        env = self._engine.env
        while True:
            while self._free and self._queue:
                rec = self._pick(env.now)
                if rec is None:
                    break
                self.discard(rec)
                drone_id = self._free.pop(0)
                rec.dispatched = True
                env.process(self._engine.serve(rec, drone_id))
            self._engine.expire(self, env.now)
            self._engine.observe_queue()
            wait = self._engine.next_expiry(self, env.now)
            events: list[Any] = [self._wake]
            if wait is not None:
                events.append(env.timeout(wait))
            yield env.any_of(events)
            self._wake = env.event()
            # 让同一时刻已排定的事件先处理完，再重新派工与判定过期。
            yield env.timeout(0)

    def _pick(self, now: float) -> _Record | None:
        candidates = [rec for rec in self._queue if self._engine.dispatchable(rec, now)]
        if not candidates:
            return None
        return min(candidates, key=self._engine.queue_key)


class _Engine:
    def __init__(
        self,
        scenario_id: str,
        solution: Solution,
        network: NetworkResult,
        task_set: TaskSet,
        config: SimulationConfig,
        aircraft: AircraftConfig,
    ) -> None:
        self.scenario_id = scenario_id
        self.solution = solution
        self.network = network
        self.task_set = task_set
        self.config = config
        self.aircraft = aircraft
        self.result_id = ""
        self.input_hash = ""
        self.env = simpy.Environment()
        self.events: list[Event] = []
        self._sequence = 0
        self.queue_total = 0
        self.peak_queue = 0
        self.warnings: list[str] = []
        self.late_policy = config.late_policy
        self.records = [_Record(index, task) for index, task in enumerate(task_set.tasks)]
        self.dispatchers: dict[str, _SiteDispatcher] = {}
        self.cells: dict[str, DemandCell] = {}
        self.routes: dict[str, Route] = {}
        self.edges_by_pair: dict[tuple[str, str], ServiceEdge] = {}
        self.edges_by_cell: dict[str, list[ServiceEdge]] = {}
        self.assignments: dict[str, Assignment] = {}
        self.selected_sites: list[str] = []
        self.fleet_by_site: dict[str, int] | None = None
        self.total_drones = 0
        self.stop_s = self._stop_time()

    # ------------------------------------------------------------------ 准备

    def _warn(self, message: str, *args: Any) -> None:
        LOGGER.warning(message, *args)
        self.warnings.append(message % args if args else message)

    def _stop_time(self) -> float:
        horizon = float(self.config.horizon_s)
        if self.config.drain_queue:
            return horizon
        return min(horizon, float(self.config.release_window_s))

    def _prepare(self) -> None:
        if self.config.fleet_per_site < 0:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "fleet_per_site must be >= 0")
        if self.config.horizon_s < 0:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "horizon_s must be >= 0")
        if self.config.release_window_s <= 0:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "release_window_s must be > 0")
        if self.aircraft.fleet_per_site < 0:
            raise LowairError(ErrorCode.VALIDATION_ERROR, "aircraft fleet_per_site must be >= 0")

        for cell in self.network.cells:
            if cell.cell_id in self.cells:
                raise LowairError(ErrorCode.VALIDATION_ERROR, f"duplicate cell_id: {cell.cell_id}")
            self.cells[cell.cell_id] = cell
        for route in self.network.routes:
            if route.route_id in self.routes:
                raise LowairError(ErrorCode.VALIDATION_ERROR, f"duplicate route_id: {route.route_id}")
            self.routes[route.route_id] = route
        for edge in self.network.edges:
            key = (edge.candidate_id, edge.cell_id)
            if key in self.edges_by_pair:
                raise LowairError(ErrorCode.VALIDATION_ERROR, f"duplicate service edge: {key}")
            self.edges_by_pair[key] = edge
            self.edges_by_cell.setdefault(edge.cell_id, []).append(edge)
        for cell_id in self.edges_by_cell:
            self.edges_by_cell[cell_id].sort(key=lambda edge: edge.candidate_id)

        for assignment in self.solution.assignments:
            if assignment.cell_id in self.assignments:
                raise LowairError(
                    ErrorCode.VALIDATION_ERROR,
                    f"duplicate assignment for cell {assignment.cell_id}",
                )
            self.assignments[assignment.cell_id] = assignment

        self.selected_sites = list(self.solution.selected_sites)
        if len(set(self.selected_sites)) != len(self.selected_sites):
            raise LowairError(ErrorCode.VALIDATION_ERROR, "duplicate site in selected_sites")
        candidate_ids = {site.site_id for site in self.network.candidates}
        for site_id in self.selected_sites:
            if site_id not in candidate_ids:
                raise LowairError(
                    ErrorCode.VALIDATION_ERROR,
                    f"selected site {site_id} is not a network candidate",
                )
        for assignment in self.solution.assignments:
            if assignment.site_id not in self.selected_sites:
                raise LowairError(
                    ErrorCode.VALIDATION_ERROR,
                    f"assignment of cell {assignment.cell_id} uses unselected site {assignment.site_id}",
                )

        config_mapping = self.config.fleet_by_site
        aircraft_mapping = self.aircraft.fleet_by_site
        validated_config = (
            validate_fleet_by_site(
                config_mapping, self.selected_sites, label="simulation_config"
            )
            if config_mapping is not None
            else None
        )
        validated_aircraft = (
            validate_fleet_by_site(
                aircraft_mapping, self.selected_sites, label="aircraft_config"
            )
            if aircraft_mapping is not None
            else None
        )
        if (
            validated_config is not None
            and validated_aircraft is not None
            and validated_config != validated_aircraft
        ):
            self._warn(
                "simulation_config.fleet_by_site 与 aircraft_config.fleet_by_site 不一致，"
                "仿真按 simulation_config 的逐站机队映射执行"
            )
        self.fleet_by_site = (
            validated_config
            if validated_config is not None
            else validated_aircraft
        )
        if self.fleet_by_site is None:
            if self.aircraft.fleet_per_site != self.config.fleet_per_site:
                self._warn(
                    "simulation_config.fleet_per_site=%s 与 aircraft_config.fleet_per_site=%s 不一致，"
                    "仿真按 simulation_config 执行",
                    self.config.fleet_per_site,
                    self.aircraft.fleet_per_site,
                )
            self.total_drones = self.config.fleet_per_site * len(self.selected_sites)
        else:
            self.total_drones = sum(self.fleet_by_site.values())
        if self.total_drones > MAX_TOTAL_FLEET:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"总机数 {self.total_drones} 超过仿真安全上限 {MAX_TOTAL_FLEET}",
                {"total_drones": self.total_drones, "max_total_fleet": MAX_TOTAL_FLEET},
            )

        for site_id in sorted(self.selected_sites):
            per_site = (
                self.fleet_by_site[site_id]
                if self.fleet_by_site is not None
                else self.config.fleet_per_site
            )
            drone_ids = [f"{site_id}-D{index:02d}" for index in range(per_site)]
            self.dispatchers[site_id] = _SiteDispatcher(self, site_id, drone_ids)

        # 分配解析与约束核对必须在进入事件循环之前完成：
        # 输入不合法时直接抛出统一错误对象，而不是在 SimPy 进程里被吞掉。
        seen_task_ids: set[str] = set()
        for rec in self.records:
            if rec.task_id in seen_task_ids:
                raise LowairError(ErrorCode.VALIDATION_ERROR, f"duplicate task_id: {rec.task_id}")
            seen_task_ids.add(rec.task_id)
            if rec.release_s < 0:
                raise LowairError(
                    ErrorCode.VALIDATION_ERROR, f"task {rec.task_id} has negative release_s"
                )
            rec.reject_reason = self._resolve(rec)

        self.input_hash = self._compute_input_hash()
        self.result_id = f"SIM-{self.input_hash[:16]}"

    def _consumed_digest(self) -> list[Any]:
        """本次仿真真正消费的网络数据摘要。

        只覆盖选中站点的服务边、其引用的航线飞行时间以及需求格的接收点，
        避免对整份网络（含全部航线折线）做哈希——真实案例下那要几百毫秒。
        """
        parts: list[Any] = [("site", site_id) for site_id in sorted(self.selected_sites)]
        for (candidate_id, cell_id), edge in sorted(self.edges_by_pair.items()):
            if candidate_id not in self.selected_sites:
                continue
            parts.append(
                (
                    "edge",
                    candidate_id,
                    cell_id,
                    str(edge.service_mode),
                    edge.outbound_id,
                    edge.return_id,
                    edge.delivery_s_without_queue,
                    edge.sortie_flight_s,
                    edge.eligible,
                    [str(code) for code in edge.reason_codes],
                )
            )
            for route_id in (edge.outbound_id, edge.return_id):
                route = self.routes.get(route_id) if route_id else None
                if route is not None:
                    parts.append(("route", route_id, route.flight_s))
        for cell_id in sorted(self.cells):
            parts.append(("cell", cell_id, self.cells[cell_id].receiver_id))
        return parts

    def _compute_input_hash(self) -> str:
        return stable_hash(
            ENGINE_ID,
            self.scenario_id,
            _hashable(self.solution),
            self.network.input_hash,
            self.task_set.hash,
            self.config.model_dump(mode="json"),
            self.aircraft.model_dump(mode="json"),
            self._consumed_digest(),
        )

    # ------------------------------------------------------------ 事件与队列

    def _emit(
        self,
        event_type: EventType,
        *,
        rec: _Record | None = None,
        time_s: float | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        moment = float(self.env.now if time_s is None else time_s)
        if moment > self.stop_s:
            self._warn("事件 %s 超出停止时刻，已丢弃", event_type)
            return
        self._sequence += 1
        self.events.append(
            Event(
                event_id=f"{self.result_id}-E{self._sequence:06d}",
                time_s=moment,
                sequence=self._sequence,
                type=event_type,
                task_id=rec.task_id if rec is not None else None,
                drone_id=rec.drone_id if rec is not None else None,
                site_id=rec.site_id if rec is not None else None,
                payload=payload or {},
            )
        )

    def on_queue_change(self, delta: int) -> None:
        self.queue_total += delta

    def observe_queue(self) -> None:
        """在派工与过期判定之后记录等待任务数。

        peak_queue 取“每个时刻派工决策之后仍在等待的任务数”的最大值，
        因此同一时刻入队并立即被派工的任务不计入峰值（它没有真正等待）。
        """
        waiting = sum(len(dispatcher.queue) for dispatcher in self.dispatchers.values())
        if waiting > self.peak_queue:
            self.peak_queue = waiting

    def queue_key(self, rec: _Record) -> tuple[Any, ...]:
        if self.config.queue_policy == "priority":
            return (-rec.priority, rec.release_s, rec.task_id)
        return (rec.release_s, rec.task_id)

    def dispatchable(self, rec: _Record, now: float) -> bool:
        if self.late_policy == "reject" and now > rec.lst:
            return False
        return True

    def next_expiry(self, dispatcher: _SiteDispatcher, now: float) -> float | None:
        if self.late_policy != "reject" or not dispatcher.queue:
            return None
        return max(0.0, min(rec.lst for rec in dispatcher.queue) - now)

    def expire(self, dispatcher: _SiteDispatcher, now: float) -> None:
        """晚到策略=reject：到达最晚可行开始时刻仍未派工的任务立即拒绝。"""
        if self.late_policy != "reject":
            return
        expired = [rec for rec in dispatcher.queue if now >= rec.lst]
        for rec in sorted(expired, key=self.queue_key):
            self._reject(rec, ErrorCode.SLA_LIMIT)

    # ------------------------------------------------------------------ 任务

    def _sleep(self, delay: float) -> Iterator[Any]:
        """等待 delay 秒；返回 False 表示已越过停止时刻，调用方必须放弃后续动作。"""
        wait = float(delay)
        if wait < 0.0:
            wait = 0.0
        if wait > 0.0:
            yield self.env.timeout(wait)
        return self.env.now <= self.stop_s

    def _reject(self, rec: _Record, reason: ErrorCode) -> None:
        if rec.rejected or rec.delivered:
            return
        if rec.in_queue:
            self.dispatchers[rec.site_id].discard(rec)  # type: ignore[index]
        rec.rejected = True
        rec.reason = reason
        rec.status = TaskStatus.REJECTED
        self._emit(EventType.REJECTED, rec=rec, payload={"reason": str(reason)})

    def _mark_delivered(self, rec: _Record) -> None:
        now = float(self.env.now)
        rec.delivered = True
        rec.delivered_at = now
        rec.status = TaskStatus.DELIVERED
        self._emit(
            EventType.DELIVERED,
            rec=rec,
            payload={
                "service_mode": str(rec.service_mode),
                "delivery_s": now - rec.release_s,
                "due_s": rec.due_s,
                "on_time": now <= rec.due_s,
                "late_s": max(0.0, now - rec.due_s),
                "synthetic": True,
            },
        )

    def _resolve(self, rec: _Record) -> ErrorCode | None:
        """解析分配、核对服务边并计算时间构成；返回拒绝原因或 None。"""
        cell = self.cells.get(rec.cell_id)
        if cell is None:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"task {rec.task_id} references cell {rec.cell_id} which is not in the network",
            )
        assignment = self.assignments.get(rec.cell_id)
        if assignment is None:
            return self._reason_without_assignment(cell)
        rec.site_id = assignment.site_id
        edge = self.edges_by_pair.get((assignment.site_id, rec.cell_id))
        if edge is None:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"assignment of cell {rec.cell_id} has no service edge for site {assignment.site_id}",
            )
        if edge.service_mode != assignment.service_mode:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"assignment of cell {rec.cell_id} disagrees with service edge mode",
            )
        if not edge.eligible:
            return edge.reason_codes[0] if edge.reason_codes else ErrorCode.NO_PATH
        rec.service_mode = edge.service_mode
        planned = float(assignment.delivery_s_without_queue)

        if edge.service_mode is ServiceMode.LOCAL:
            # 同址地面交接：不占无人机、不做飞行检查，只累加固定处理时长。
            handling = planned if planned > 0.0 else float(self.aircraft.handover_s)
            if planned <= 0.0:
                self._warn(
                    "cell %s 的 local 规划交付时间为 %s，改用 aircraft.handover_s=%s",
                    rec.cell_id,
                    planned,
                    handling,
                )
            rec.handover_s = handling
            rec.service_s = handling
            return None

        outbound = self.routes.get(edge.outbound_id) if edge.outbound_id else None
        inbound = self.routes.get(edge.return_id) if edge.return_id else None
        if outbound is None or inbound is None:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"flight service edge for cell {rec.cell_id} lacks outbound/return route",
            )
        rec.loading_s = float(self.aircraft.loading_s)
        rec.outbound_s = float(outbound.flight_s)
        rec.return_s = float(inbound.flight_s)
        rec.handover_s = float(self.aircraft.handover_s)
        rec.turnaround_s = float(self.aircraft.turnaround_s)
        last_leg = planned - (rec.loading_s + rec.outbound_s + rec.handover_s)
        if last_leg < 0.0:
            self._warn(
                "cell %s 的规划交付时间小于装载+去程+交接，末端代理时间按 0 处理",
                rec.cell_id,
            )
            last_leg = 0.0
        rec.last_leg_s = last_leg
        rec.service_s = rec.loading_s + rec.outbound_s + rec.handover_s + rec.last_leg_s
        rec.sortie_s = (
            float(edge.sortie_flight_s)
            if edge.sortie_flight_s is not None
            else rec.outbound_s + rec.return_s
        )
        if rec.mass_kg_assumed > float(self.aircraft.max_payload_kg):
            return ErrorCode.PAYLOAD_LIMIT
        if rec.sortie_s > float(self.aircraft.endurance_s) * (1.0 - float(self.aircraft.reserve_ratio)):
            return ErrorCode.ENDURANCE_LIMIT
        return None

    def _reason_without_assignment(self, cell: DemandCell) -> ErrorCode:
        if cell.receiver_id is None:
            return ErrorCode.NO_RECEIVER
        edges = self.edges_by_cell.get(cell.cell_id, [])
        if not edges:
            return ErrorCode.NO_PATH
        eligible = [edge for edge in edges if edge.eligible]
        if not eligible:
            first = edges[0]
            return first.reason_codes[0] if first.reason_codes else ErrorCode.NO_PATH
        if not any(edge.candidate_id in self.selected_sites for edge in eligible):
            return ErrorCode.NO_PATH
        return ErrorCode.NO_PATH

    def _on_release(self, rec: _Record) -> None:
        now = float(self.env.now)
        rec.released = True
        rec.released_at = now
        rec.status = TaskStatus.RELEASED
        self._emit(
            EventType.RELEASED,
            rec=rec,
            payload={
                "cell_id": rec.cell_id,
                "release_s": rec.release_s,
                "due_s": rec.due_s,
                "priority": rec.priority,
                "quantity": rec.quantity,
                "mass_kg_assumed": rec.mass_kg_assumed,
                "volume_cm3": rec.volume_cm3,
                "synthetic": True,
            },
        )

        reason = rec.reject_reason
        if reason is not None:
            self._reject(rec, reason)
            return

        rec.assigned_at = now
        rec.status = TaskStatus.ASSIGNED
        self._emit(
            EventType.ASSIGNED,
            rec=rec,
            payload={
                "service_mode": str(rec.service_mode),
                "delivery_s_without_queue": rec.service_s,
                "loading_s": rec.loading_s,
                "outbound_s": rec.outbound_s,
                "handover_s": rec.handover_s,
                "last_leg_s": rec.last_leg_s,
                "return_s": rec.return_s,
                "turnaround_s": rec.turnaround_s,
                "ground_handover_capacity": (
                    "unlimited_assumed" if rec.service_mode is ServiceMode.LOCAL else None
                ),
            },
        )

        if self.late_policy == "reject":
            rec.lst = rec.due_s - rec.service_s
            if rec.lst < rec.release_s:
                self._reject(rec, ErrorCode.SLA_LIMIT)
                return

        if rec.service_mode is ServiceMode.LOCAL:
            rec.status = TaskStatus.LOCAL_HANDOVER
            rec.handover_at = now
            self._emit(
                EventType.LOCAL_HANDOVER,
                rec=rec,
                payload={"handling_s": rec.handover_s, "drone_consumed": False},
            )
            self.env.process(self._local_delivery(rec))
            return

        rec.status = TaskStatus.QUEUED
        rec.queued_at = now
        dispatcher = self.dispatchers[rec.site_id]  # type: ignore[index]
        dispatcher.enqueue(rec)
        self._emit(
            EventType.QUEUED,
            rec=rec,
            payload={
                "queue_length": len(dispatcher.queue),
                "queue_total": self.queue_total,
                "free_drones": len(dispatcher.free_drones),
            },
        )
        if self.late_policy != "reject":
            self.env.process(self._overdue_watcher(rec))

    def _release_process(self, rec: _Record) -> Iterator[Any]:
        yield self.env.timeout(rec.release_s)
        if self.env.now > self.stop_s:
            return
        self._on_release(rec)

    def _local_delivery(self, rec: _Record) -> Iterator[Any]:
        ok = yield from self._sleep(rec.handover_s)
        if not ok:
            return
        self._mark_delivered(rec)

    def _overdue_watcher(self, rec: _Record) -> Iterator[Any]:
        """deliver_late 策略下，截止时刻仍未交付则标记逾时（任务继续执行）。"""
        yield self.env.timeout(max(0.0, rec.due_s - float(self.env.now)))
        yield self.env.timeout(0)
        if self.env.now > self.stop_s:
            return
        if rec.delivered or rec.rejected:
            return
        rec.overdue_marked = True
        rec.status = TaskStatus.OVERDUE
        self._emit(EventType.OVERDUE, rec=rec, payload={"due_s": rec.due_s})

    def serve(self, rec: _Record, drone_id: str) -> Iterator[Any]:
        """一架无人机完整执行一个 flight 任务：装载→去程→交接→末端→返程→周转。"""
        rec.drone_id = drone_id
        rec.status = TaskStatus.LOADING
        rec.loading_at = float(self.env.now)
        self._emit(EventType.LOADING, rec=rec, payload={"loading_s": rec.loading_s})
        if not (yield from self._sleep(rec.loading_s)):
            return

        rec.status = TaskStatus.OUTBOUND
        rec.takeoff_at = float(self.env.now)
        self._emit(EventType.TAKEOFF, rec=rec, payload={"outbound_s": rec.outbound_s})
        climb_s = min(float(self.aircraft.takeoff_s), rec.outbound_s)
        if not (yield from self._sleep(climb_s)):
            return
        rec.outbound_at = float(self.env.now)
        self._emit(EventType.OUTBOUND, rec=rec, payload={"remaining_s": rec.outbound_s - climb_s})
        if not (yield from self._sleep(rec.outbound_s - climb_s)):
            return

        rec.status = TaskStatus.HANDOVER
        rec.handover_at = float(self.env.now)
        self._emit(
            EventType.HANDOVER,
            rec=rec,
            payload={"handover_s": rec.handover_s, "last_leg_s": rec.last_leg_s},
        )
        if not (yield from self._sleep(rec.handover_s)):
            return
        # 保守默认：无人机在地面等待末端交付完成，不模拟空中悬停。
        if not (yield from self._sleep(rec.last_leg_s)):
            return

        self._mark_delivered(rec)
        rec.status = TaskStatus.RETURNING
        rec.returning_at = float(self.env.now)
        self._emit(EventType.RETURNING, rec=rec, payload={"return_s": rec.return_s})
        if not (yield from self._sleep(rec.return_s)):
            return

        rec.landed_at = float(self.env.now)
        self._emit(EventType.LANDED, rec=rec, payload={})
        if not (yield from self._sleep(rec.turnaround_s)):
            return

        rec.status = TaskStatus.TURNAROUND_COMPLETE
        rec.turnaround_at = float(self.env.now)
        self._emit(
            EventType.TURNAROUND_COMPLETE,
            rec=rec,
            payload={"turnaround_s": rec.turnaround_s},
        )
        self.dispatchers[rec.site_id].release(drone_id)  # type: ignore[index]

    # ------------------------------------------------------------------ 收尾

    def _finalize(self) -> None:
        self.observe_queue()
        for rec in self.records:
            if rec.delivered or rec.rejected:
                continue
            if rec.released:
                rec.unfinished = True
                state = str(rec.status)
            else:
                # D12：未释放任务不进入 unfinished 口径，但仍记录终态事件说明未释放。
                state = "not_released"
            rec.status = TaskStatus.UNFINISHED
            self._emit(
                EventType.UNFINISHED,
                rec=rec,
                time_s=self.stop_s,
                payload={"state": state, "overdue": rec.overdue_marked},
            )

    def run(self) -> SimulationResult:
        self._prepare()
        for rec in self.records:
            self.env.process(self._release_process(rec))
        for site_id in sorted(self.dispatchers):
            self.env.process(self.dispatchers[site_id].run())
        self.env.run(until=self.stop_s + HORIZON_EPS)
        self._finalize()

        self.events.sort(key=lambda event: (event.time_s, event.sequence))

        delivered = [rec for rec in self.records if rec.delivered]
        on_time = [rec for rec in delivered if rec.delivered_at is not None and rec.delivered_at <= rec.due_s]
        local_delivered = [rec for rec in delivered if rec.service_mode is ServiceMode.LOCAL]
        flight_delivered = [rec for rec in delivered if rec.service_mode is ServiceMode.FLIGHT]
        released_records = [rec for rec in self.records if rec.released]
        unfinished_records = [
            rec
            for rec in released_records
            if not rec.delivered and not rec.rejected
        ]
        not_released_count = sum(1 for rec in self.records if not rec.released)
        released_count = len(released_records)
        if released_count == 0:
            self._warn(
                "released=0：停止时刻前没有任务被释放，completion_rate 与 on_time_rate 记为 0.0"
            )
        metrics = build_metrics(
            released=released_count,
            not_released=not_released_count,
            delivered=len(delivered),
            on_time=len(on_time),
            rejected=sum(1 for rec in self.records if rec.rejected),
            unfinished=len(unfinished_records),
            local_delivered=len(local_delivered),
            flight_delivered=len(flight_delivered),
            delivery_times=[
                float(rec.delivered_at) - rec.release_s
                for rec in delivered
                if rec.delivered_at is not None
            ],
            total_drones=self.total_drones,
            peak_queue=self.peak_queue,
        )

        task_states = [rec_task(rec) for rec in self.records]
        return SimulationResult(
            result_id=self.result_id,
            solution_id=self.solution.solution_id,
            task_set_id=self.task_set.task_set_id,
            scenario_id=self.scenario_id,
            events=self.events,
            task_states=task_states,
            metrics=metrics,
            config=self.config,
            input_hash=self.input_hash,
            runtime_ms=0.0,
            warnings=list(self.warnings),
        )


def rec_task(rec: _Record) -> Task:
    """把运行期状态写回冻结 Task 对象。"""
    return Task(
        task_id=rec.task_id,
        cell_id=rec.cell_id,
        quantity=rec.quantity,
        volume_cm3=rec.volume_cm3,
        mass_kg_assumed=rec.mass_kg_assumed,
        release_s=rec.release_s,
        due_s=rec.due_s,
        priority=rec.priority,
        assigned_site=rec.site_id,
        drone_id=rec.drone_id,
        status=rec.status,
        reason=rec.reason,
    )


def _hashable(model: Any) -> Any:
    """去掉运行耗时等非确定性字段后的稳定表示。"""
    data = model.model_dump(mode="json")
    if isinstance(data, dict):
        data.pop("runtime_ms", None)
    return data


def run_simulation(
    scenario_id: str,
    solution: Solution,
    network: NetworkResult,
    task_set: TaskSet,
    config: SimulationConfig,
    aircraft_config: AircraftConfig,
) -> SimulationResult:
    """执行一次一天任务仿真，返回事件、任务终态与指标。"""
    started = time.perf_counter()

    if network.scenario_id != scenario_id:
        raise LowairError(
            ErrorCode.STALE_INPUT,
            f"network belongs to scenario {network.scenario_id}, not {scenario_id}",
        )
    if task_set.scenario_id != scenario_id:
        # 任务文件按任务内容哈希标识，跨情景复用同一文件是允许的（例如天气敏感性）。
        LOGGER.warning(
            "task set %s 属于情景 %s，本次仿真情景为 %s",
            task_set.task_set_id,
            task_set.scenario_id,
            scenario_id,
        )
    if config.task_set_hash is not None and config.task_set_hash != task_set.hash:
        raise LowairError(
            ErrorCode.STALE_INPUT,
            "simulation_config.task_set_hash 与任务文件哈希不一致",
        )

    engine = _Engine(scenario_id, solution, network, task_set, config, aircraft_config)
    result = engine.run()
    runtime_ms = (time.perf_counter() - started) * 1000.0
    return result.model_copy(update={"runtime_ms": runtime_ms})
