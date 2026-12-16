"""其他模块服务的惰性解析（后端不阻塞于其他角色的实现进度）。

约定：其他角色在 ``lowair/<模块>/service.py``（或包 ``__init__``）中暴露与
``lowair.interfaces`` 同名的**模块级函数**；也接受暴露同名方法的类（无参构造）。

规则：
- 只解析下表固定的模块名，**绝不**使用用户输入拼模块名或执行上传脚本。
- 模块缺失、符号缺失、``NotImplementedError`` 一律转成
  ``LowairError(UNSUPPORTED_CAPABILITY)``，绝不 500、绝不伪造成功。
"""

from __future__ import annotations

import importlib
from typing import Any, Callable

from lowair.schemas import ErrorCode, LowairError

# 方法名 -> 候选模块（按优先级）
SERVICE_MODULES: dict[str, tuple[str, ...]] = {
    # A 数据工程
    "list_cases": ("lowair.case_bundles.service", "lowair.case_bundles"),
    "prepare_case": ("lowair.case_bundles.service", "lowair.case_bundles"),
    "load_bundle": ("lowair.case_bundles.service", "lowair.case_bundles"),
    "load_buildings": ("lowair.case_bundles.service", "lowair.case_bundles"),
    "load_cells": ("lowair.case_bundles.service", "lowair.case_bundles"),
    "load_weather": ("lowair.case_bundles.service", "lowair.case_bundles"),
    "raw_cityjson_paths": ("lowair.case_bundles.service", "lowair.case_bundles"),
    # B 空间
    "extract_roof_faces": ("lowair.roofs.service", "lowair.roofs"),
    "screen_sites": ("lowair.roofs.service", "lowair.roofs"),
    "stratify_candidates": ("lowair.roofs.service", "lowair.roofs"),
    "match_receivers": (
        "lowair.receivers.service",
        "lowair.receivers",
        "lowair.roofs.service",
        "lowair.roofs",
    ),
    "build_network": ("lowair.routing.service", "lowair.routing"),
    # C 选址与决策
    "solve": ("lowair.siting.service", "lowair.siting"),
    "decide_add_one": ("lowair.decisions.service", "lowair.decisions", "lowair.siting.service"),
    "decide_force_site": ("lowair.decisions.service", "lowair.decisions", "lowair.siting.service"),
    "decide_outage": ("lowair.decisions.service", "lowair.decisions", "lowair.siting.service"),
    # D 仿真与业务验证
    "generate_task_set": ("lowair.simulation.service", "lowair.simulation"),
    "simulate": ("lowair.simulation.service", "lowair.simulation"),
    "run_amazon_integrity": ("lowair.benchmark.service", "lowair.benchmark"),
}

# 健康检查用：依赖名 -> (模块, 该模块应提供的代表方法)
DEPENDENCIES: dict[str, tuple[str, str]] = {
    "case_bundles": ("lowair.case_bundles", "load_bundle"),
    "roofs": ("lowair.roofs", "screen_sites"),
    "receivers": ("lowair.receivers", "match_receivers"),
    "routing": ("lowair.routing", "build_network"),
    "siting": ("lowair.siting", "solve"),
    "decisions": ("lowair.decisions", "decide_outage"),
    "simulation": ("lowair.simulation", "simulate"),
    "benchmark": ("lowair.benchmark", "run_amazon_integrity"),
}

_CACHE: dict[str, Callable[..., Any]] = {}


def _import_module(name: str) -> Any:
    """唯一的导入入口（测试通过替换它注入假服务）。"""
    return importlib.import_module(name)


def reset_cache() -> None:
    _CACHE.clear()


def unsupported(method: str, tried: list[str], reason: str) -> LowairError:
    return LowairError(
        ErrorCode.UNSUPPORTED_CAPABILITY,
        f"capability not available: {method}",
        {"method": method, "tried_modules": tried, "reason": reason},
        retryable=False,
    )


def _resolve_from_module(module: Any, method: str) -> Callable[..., Any] | None:
    function = getattr(module, method, None)
    if callable(function) and not isinstance(function, type):
        return function
    for attribute in vars(module).values():
        if not isinstance(attribute, type):
            continue
        if not callable(getattr(attribute, method, None)):
            continue
        try:
            instance = attribute()
        except Exception:  # noqa: BLE001 - 需要参数的类跳过
            continue
        bound = getattr(instance, method, None)
        if callable(bound):
            return bound
    return None


def resolve(method: str) -> Callable[..., Any]:
    """解析服务方法；不可用时抛 UNSUPPORTED_CAPABILITY。"""
    cached = _CACHE.get(method)
    if cached is not None:
        return cached
    modules = SERVICE_MODULES.get(method)
    if not modules:
        raise unsupported(method, [], "unknown service method")
    tried: list[str] = []
    reasons: list[str] = []
    for module_name in modules:
        tried.append(module_name)
        try:
            module = _import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - 缺模块或缺依赖都算能力不可用
            reasons.append(f"{module_name}: {type(exc).__name__}: {exc}")
            continue
        resolved = _resolve_from_module(module, method)
        if resolved is not None:
            _CACHE[method] = resolved
            return resolved
        reasons.append(f"{module_name}: symbol {method!r} not found")
    raise unsupported(method, tried, "; ".join(reasons[-3:]))


def available(method: str) -> bool:
    try:
        resolve(method)
    except LowairError:
        return False
    return True


def invoke(method: str, *args: Any, **kwargs: Any) -> Any:
    """调用服务方法；``NotImplementedError`` 视为能力未实现。"""
    function = resolve(method)
    try:
        return function(*args, **kwargs)
    except NotImplementedError as exc:
        raise unsupported(method, list(SERVICE_MODULES.get(method, ())), str(exc)) from exc


def dependency_status() -> dict[str, str]:
    """健康检查用：每个依赖模块 ready / missing / error。"""
    status: dict[str, str] = {}
    for name, (module_name, method) in DEPENDENCIES.items():
        try:
            resolve(method)
        except LowairError:
            pass
        else:
            status[name] = "ready"
            continue
        try:
            _import_module(module_name)
        except ModuleNotFoundError:
            status[name] = "missing"
        except Exception:  # noqa: BLE001
            status[name] = "error"
        else:
            status[name] = "missing"
    return status


def _Import_optional(method: str) -> bool:  # pragma: no cover - 保留给扩展
    return available(method)


__all__ = [
    "DEPENDENCIES",
    "SERVICE_MODULES",
    "available",
    "dependency_status",
    "invoke",
    "reset_cache",
    "resolve",
    "unsupported",
]
