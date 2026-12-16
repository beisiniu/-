"""api：/api/v1 精简接口、统一错误、本地安全护栏与启动器。"""

from __future__ import annotations

from .app import API_PREFIX, StorageService, create_app

__all__ = ["API_PREFIX", "StorageService", "create_app"]
