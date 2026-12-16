"""tests/api 共用夹具：临时数据根、线程 worker、假服务注入。

这些测试不需要真实求解器、不需要网络：计算阶段用注册表里的假处理器，
其他模块的服务用 ``lowair.jobs.services._import_module`` 的替身注入。
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest
from fastapi.testclient import TestClient

from api_test_support import FakeModule  # noqa: F401 - 供其他测试模块复用
from lowair.jobs import registry, services
from lowair.storage.repository import Repository
from lowair.storage.settings import Settings


@pytest.fixture(autouse=True)
def _reset_registry_and_services() -> Iterator[None]:
    services.reset_cache()
    registry.reset()
    yield
    services.reset_cache()
    registry.reset()


@pytest.fixture()
def data_root(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture()
def settings(data_root: Path) -> Settings:
    return Settings.for_tests(data_root)


@pytest.fixture()
def make_app() -> Callable[[Settings], Any]:
    from lowair.api.app import create_app

    def factory(current: Settings) -> Any:
        return create_app(current)

    return factory


@pytest.fixture()
def app(settings: Settings, make_app: Callable[[Settings], Any]) -> Any:
    return make_app(settings)


@pytest.fixture()
def client(app: Any) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def repo(app: Any) -> Repository:
    return app.state.lowair.repo


@pytest.fixture()
def paths(app: Any) -> Any:
    return app.state.lowair.paths


@pytest.fixture()
def patch_services(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """注入假服务模块，或把某些模块伪装成尚未实现（missing）。

    测试不依赖其他角色模块的真实存在：缺失时接口必须返回 UNSUPPORTED_CAPABILITY。
    """

    def install(mapping: dict[str, Any] | None = None, missing: tuple[str, ...] = ()) -> None:
        real_import = importlib.import_module
        fakes = dict(mapping or {})

        def fake_import(name: str) -> Any:
            for blocked in missing:
                if name == blocked or name.startswith(blocked + "."):
                    raise ModuleNotFoundError(f"No module named {name!r}")
            if name in fakes:
                return fakes[name]
            return real_import(name)

        monkeypatch.setattr(services, "_import_module", fake_import)
        services.reset_cache()

    return install
