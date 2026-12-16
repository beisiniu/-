"""本地安全护栏：Host/Origin 白名单、请求体上限、安全响应头。

- 只允许回环 Host；测试用的 ``testserver`` 仅在 ``allow_test_host`` 打开时放行。
- 携带不允许 Origin 的请求一律 403（防止本机其他网页跨站调用本地接口）。
- 不提供任何上传接口；请求体超过上限直接 413。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from .errors import error_body

MAX_BODY_BYTES = 4 * 1024 * 1024

CSP = (
    "default-src 'self'; "
    "img-src 'self' data: blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline'; "
    "connect-src 'self' ws://127.0.0.1:* ws://localhost:*; "
    "worker-src 'self' blob:; "
    "font-src 'self' data:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
}


def _normalize_host(host: str) -> str:
    value = host.strip().lower()
    if value.startswith("["):
        end = value.find("]")
        if end != -1:
            return value[1:end]
    if value.count(":") == 1:
        return value.split(":", 1)[0]
    return value


class SecurityMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: Iterable[str],
        allowed_origins: Iterable[str],
        enable_csp: bool = True,
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> None:
        self.app = app
        self.allowed_hosts = {item.lower() for item in allowed_hosts}
        self.allowed_origins = {item.lower() for item in allowed_origins}
        self.enable_csp = enable_csp
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host = headers.get("host", "")
        if host and _normalize_host(host) not in self.allowed_hosts:
            await self._reject(send, 403, "host_not_allowed", f"host not allowed: {host}")
            return
        origin = headers.get("origin")
        if origin and origin.lower() not in self.allowed_origins:
            await self._reject(send, 403, "origin_not_allowed", f"origin not allowed: {origin}")
            return
        content_length = headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > self.max_body_bytes:
                    await self._reject(send, 413, "body_too_large", "request body too large")
                    return
            except ValueError:
                await self._reject(send, 422, "bad_content_length", "invalid content-length")
                return

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                raw_headers = message.setdefault("headers", [])
                existing = {key.decode("latin-1").lower() for key, _ in raw_headers}
                for key, value in SECURITY_HEADERS.items():
                    if key not in existing:
                        raw_headers.append((key.encode("latin-1"), value.encode("latin-1")))
                if self.enable_csp and "content-security-policy" not in existing:
                    raw_headers.append(
                        (b"content-security-policy", CSP.encode("latin-1"))
                    )
                if scope.get("path", "").startswith("/api/") and "cache-control" not in existing:
                    raw_headers.append((b"cache-control", b"no-store"))
            await send(message)

        await self.app(scope, receive, send_with_headers)

    async def _reject(self, send: Send, status: int, reason: str, message: str) -> None:
        import json

        body = json.dumps(
            error_body("VALIDATION_ERROR", message, {"reason": reason}, False),
            ensure_ascii=False,
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("latin-1")),
                    *[(k.encode("latin-1"), v.encode("latin-1")) for k, v in SECURITY_HEADERS.items()],
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def install_security(app: Any, *, allowed_hosts: Iterable[str], allowed_origins: Iterable[str], enable_csp: bool = True) -> None:
    app.add_middleware(
        SecurityMiddleware,
        allowed_hosts=tuple(allowed_hosts),
        allowed_origins=tuple(allowed_origins),
        enable_csp=enable_csp,
    )


__all__ = ["CSP", "MAX_BODY_BYTES", "SECURITY_HEADERS", "SecurityMiddleware", "install_security"]
