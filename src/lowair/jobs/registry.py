"""作业处理器注册表。

- 默认处理器在 ``lowair.jobs.handlers`` 中按 RunKind 注册；
- 测试与扩展可通过 ``register()`` 或 ``LOWAIR_EXTRA_HANDLER_MODULES`` 注入。
- 处理器签名：``handler(ctx: JobContext) -> dict | None``，返回值作为运行指标摘要。
"""

from __future__ import annotations

import importlib
from typing import Any, Callable

from lowair.schemas import ErrorCode, LowairError, RunKind

from .context import JobContext

Handler = Callable[[JobContext], dict[str, Any] | None]

_HANDLERS: dict[str, Handler] = {}
_DEFAULTS_LOADED = False


def register(kind: RunKind | str, handler: Handler, *, override: bool = True) -> None:
    """注册处理器；``override=False`` 时保留已有注册（默认处理器不会覆盖测试替身）。"""
    key = str(kind)
    if not override and key in _HANDLERS:
        return
    _HANDLERS[key] = handler


def unregister(kind: RunKind | str) -> None:
    _HANDLERS.pop(str(kind), None)


def is_default(kind: RunKind | str) -> bool:
    """当前处理器是否为 ``lowair.jobs.handlers`` 的默认实现。"""
    from . import handlers as _handlers  # noqa: PLC0415

    return _handlers.is_default_handler(kind)


def known_kinds() -> list[str]:
    return sorted(_HANDLERS)


def get_handler(kind: RunKind | str) -> Handler:
    key = str(kind)
    handler = _HANDLERS.get(key)
    if handler is None:
        raise LowairError(
            ErrorCode.UNSUPPORTED_CAPABILITY,
            f"no handler registered for run kind {key!r}",
            {"kind": key, "registered": known_kinds()},
            retryable=False,
        )
    return handler


def load_default_handlers(force: bool = False) -> None:
    global _DEFAULTS_LOADED
    if _DEFAULTS_LOADED and not force:
        return
    from . import handlers as _handlers  # noqa: PLC0415

    _handlers.register_defaults()
    _DEFAULTS_LOADED = True


def load_extra_modules(names: tuple[str, ...] | list[str]) -> list[str]:
    """导入扩展处理器模块（仅来自受控设置，不接受请求参数）。"""
    loaded: list[str] = []
    for name in names:
        importlib.import_module(name)
        loaded.append(name)
    return loaded


def reset(force: bool = True) -> None:
    global _DEFAULTS_LOADED
    _HANDLERS.clear()
    _DEFAULTS_LOADED = False
    if force:
        load_default_handlers()


__all__ = [
    "Handler",
    "get_handler",
    "is_default",
    "known_kinds",
    "load_default_handlers",
    "load_extra_modules",
    "register",
    "reset",
    "unregister",
]
