"""进程存活判断与终止（仅用于本程序自己登记的进程）。

- 不依赖 psutil；Windows 用 kernel32，POSIX 用 os.kill + /proc。
- 记录进程创建时间，终止前比对，避免 PID 复用误杀其他程序。
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

if sys.platform == "win32":  # pragma: no cover - 平台相关
    import ctypes
    from ctypes import wintypes
    import msvcrt

    def _os_lock(handle: Any) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _os_unlock(handle: Any) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_TERMINATE = 0x0001
    _SYNCHRONIZE = 0x00100000
    _STILL_ACTIVE = 259

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    def _open(pid: int, access: int) -> int | None:
        handle = _kernel32.OpenProcess(access, False, int(pid))
        return int(handle) if handle else None

    def _close(handle: int) -> None:
        _kernel32.CloseHandle(wintypes.HANDLE(handle))

    def process_creation_time(pid: int) -> int | None:
        handle = _open(pid, _PROCESS_QUERY_LIMITED_INFORMATION)
        if not handle:
            return None
        try:
            creation = _FILETIME()
            exit_time = _FILETIME()
            kernel_time = _FILETIME()
            user_time = _FILETIME()
            ok = _kernel32.GetProcessTimes(
                wintypes.HANDLE(handle),
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            )
            if not ok:
                return None
            return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        finally:
            _close(handle)

    def is_alive(pid: int, creation_time: int | None = None) -> bool:
        handle = _open(pid, _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE)
        if not handle:
            return False
        try:
            if creation_time is not None:
                current = process_creation_time(pid)
                if current is not None and current != creation_time:
                    return False
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code)):
                return False
            return int(code.value) == _STILL_ACTIVE
        finally:
            _close(handle)

    def terminate(pid: int) -> bool:
        handle = _open(pid, _PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION)
        if not handle:
            return False
        try:
            return bool(_kernel32.TerminateProcess(wintypes.HANDLE(handle), 1))
        finally:
            _close(handle)

else:  # pragma: no cover - 平台相关
    import fcntl

    def _os_lock(handle: Any) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _os_unlock(handle: Any) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def process_creation_time(pid: int) -> int | None:
        stat_path = Path(f"/proc/{pid}/stat")
        try:
            content = stat_path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            fields = content.rsplit(")", 1)[1].split()
            return int(fields[19])
        except (IndexError, ValueError):
            return None

    def is_alive(pid: int, creation_time: int | None = None) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        if creation_time is not None:
            current = process_creation_time(pid)
            if current is not None and current != creation_time:
                return False
        return True

    def terminate(pid: int) -> bool:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return False
        for _ in range(20):
            if not is_alive(pid):
                return True
            time.sleep(0.1)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return False
        return True


_HELD_LOCKS: set[str] = set()
_HELD_LOCK_GUARD = threading.Lock()


class WorkerInstanceLock:
    """同一数据根的单实例计算锁：OS 文件锁（进程退出自动释放）+ 进程内登记。

    只用于串行计算阶段（认领/执行作业时持有），不做分布式协调；
    同一进程内重复获取也会被拒绝，便于测试两个 worker 不会同时执行。
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._handle: Any | None = None
        self._key: str | None = None

    def _lock_key(self) -> str:
        return os.path.normcase(str(self.path.resolve()))

    def acquire(self) -> bool:
        if self._handle is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = self._lock_key()
        with _HELD_LOCK_GUARD:
            if key in _HELD_LOCKS:
                return False
            handle = open(self.path, "a+b")
            try:
                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"\0")
                    handle.flush()
                _os_lock(handle)
            except OSError:
                handle.close()
                return False
            _HELD_LOCKS.add(key)
            self._handle = handle
            self._key = key
        return True

    def release(self) -> None:
        handle = self._handle
        key = self._key
        self._handle = None
        self._key = None
        if handle is None:
            return
        try:
            _os_unlock(handle)
        except OSError:
            pass
        try:
            handle.close()
        except OSError:
            pass
        if key is not None:
            with _HELD_LOCK_GUARD:
                _HELD_LOCKS.discard(key)

    @property
    def held(self) -> bool:
        return self._handle is not None


def write_registry(path: Path, payload: dict[str, Any]) -> None:
    """登记本程序启动的进程（供停止器使用），原子写入。"""
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def read_registry(path: Path) -> dict[str, Any] | None:
    import json

    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def stop_registered(path: Path) -> dict[str, Any]:
    """只终止登记文件里记录且创建时间吻合的进程。"""
    record = read_registry(path)
    if not record:
        return {"path": str(path), "stopped": False, "reason": "no registry"}
    pid = record.get("pid")
    creation = record.get("creation_time")
    if not isinstance(pid, int):
        return {"path": str(path), "stopped": False, "reason": "invalid pid"}
    if not is_alive(pid, creation if isinstance(creation, int) else None):
        try:
            path.unlink()
        except OSError:
            pass
        return {"path": str(path), "stopped": False, "reason": "process not running", "pid": pid}
    ok = terminate(pid)
    try:
        path.unlink()
    except OSError:
        pass
    return {"path": str(path), "stopped": bool(ok), "pid": pid}


__all__ = [
    "WorkerInstanceLock",
    "is_alive",
    "process_creation_time",
    "read_registry",
    "stop_registered",
    "terminate",
    "write_registry",
]
