"""前端产物：存在则由后端提供，缺失则给出明确提示而不是崩溃。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from lowair.storage.settings import Settings


def test_missing_bundle_returns_clear_message(settings: Settings, make_app, tmp_path: Path) -> None:
    app = make_app(settings.with_overrides(frontend_dist=tmp_path / "no-dist"))
    with TestClient(app) as client:
        response = client.get("/")
        assert response.status_code == 503
        assert "frontend/dist/index.html" in response.text
        assert "npm run build" in response.text

        # API 仍然可用
        assert client.get("/api/v1/health").status_code == 200
        # 未知 API 路径仍然是 JSON 错误对象
        unknown = client.get("/api/v1/nope")
        assert unknown.status_code == 404
        assert unknown.json()["code"] == "NOT_FOUND"


def test_existing_bundle_is_served(settings: Settings, make_app, tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>app</title>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")

    app = make_app(settings.with_overrides(frontend_dist=dist))
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "<title>app</title>" in index.text

        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "console.log" in asset.text

        # API 路由优先于静态挂载
        assert client.get("/api/v1/health").status_code == 200
