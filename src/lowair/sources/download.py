"""可选的在线准备路径：白名单下载器。

对应 02 规范第2/6节与 03 契约第9节，要点：

- 只允许固定公开域名；分页链接必须同源且在白名单内。
- 只跟随响应里的 ``rel=next``，**绝不自行拼 offset**。
- 检测重复 URL（分页环）与重复 ID；页数/字节数达到上限时报告 PARTIAL_DATA，绝不静默截断。
- 代理只是显式可选参数：默认**不读取**系统代理环境变量，只在传入 ``proxy`` 时对该次请求生效。
- 不登录、不带 key/token；URL 中出现凭据直接拒绝。
- 通过 ``opener`` 参数注入，单元测试使用假 opener，不触网。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, urlsplit

from ..schemas.common import ErrorCode, LowairError

ALLOWED_HOSTS = frozenset({"api.3dbag.nl", "api.pdok.nl", "archive-api.open-meteo.com"})
FORBIDDEN_QUERY_KEYS = frozenset(
    {
        "key",
        "api_key",
        "apikey",
        "token",
        "access_token",
        "auth",
        "password",
        "signature",
        "x-amz-signature",
        "x-amz-security-token",
    }
)
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True)
class DownloadLimits:
    max_pages: int = 200
    max_bytes: int = 400_000_000
    max_page_bytes: int = 15_000_000
    timeout_s: float = 40.0
    max_retries: int = 2
    retry_backoff_s: float = 1.0
    # 整组分页下载的总时长预算（秒）；None 表示不限制。达到上限按 PARTIAL_DATA 报告，绝不静默截断。
    max_seconds: float | None = None


@dataclass(frozen=True)
class FetchRecord:
    """单次请求的记录：URL、UTC 时间、HTTP 状态、字节数、SHA256。"""

    url: str
    retrieved_utc: str
    status: int | None
    bytes: int
    sha256: str
    content_type: str | None = None
    page_index: int | None = None


@dataclass(frozen=True)
class PagePayload:
    url: str
    data: dict[str, Any]
    record: FetchRecord
    body: bytes = b""
    file_name: str | None = None


@dataclass(frozen=True)
class PaginatedFetch:
    pages: list[PagePayload]
    records: list[FetchRecord]
    partial: bool = False
    reasons: list[str] = field(default_factory=list)
    duplicate_ids: list[str] = field(default_factory=list)
    total_bytes: int = 0


def assert_allowed_url(url: str, *, allowed_hosts: Iterable[str] = ALLOWED_HOSTS) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise LowairError(ErrorCode.VALIDATION_ERROR, f"unsupported URL scheme: {parts.scheme}", {"url": url})
    if parts.username or parts.password:
        raise LowairError(ErrorCode.VALIDATION_ERROR, "credentials in URL are not allowed", {"url": url})
    host = parts.hostname
    if host not in set(allowed_hosts):
        raise LowairError(
            ErrorCode.VALIDATION_ERROR,
            f"download host not allowed: {host}",
            {"url": url, "allowed_hosts": sorted(allowed_hosts)},
        )
    for key, _value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in FORBIDDEN_QUERY_KEYS:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"query parameter {key!r} looks like a credential; no login/key is allowed",
                {"url": url, "parameter": key},
            )
    return host or ""


def build_opener(proxy: str | None = None) -> Any:
    """构造 opener。

    ``proxy=None`` 时显式安装空的 ProxyHandler：**不读取**系统代理环境变量。
    只有显式传入 ``proxy`` 时才对该 opener 生效，且不影响全局设置。
    """

    import urllib.request

    if proxy is None:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_response(response: Any, max_bytes: int) -> tuple[bytes, int | None, str | None]:
    status = getattr(response, "status", None)
    if status is None and hasattr(response, "getcode"):
        status = response.getcode()
    headers = getattr(response, "headers", {}) or {}
    content_type = None
    try:
        content_type = headers.get("Content-Type")
    except AttributeError:  # pragma: no cover - 兼容极简假响应
        content_type = None
    body = response.read(max_bytes + 1)
    if body is None:
        body = b""
    return bytes(body), (int(status) if status is not None else None), content_type


def fetch_json(
    url: str,
    *,
    opener: Any | None = None,
    proxy: str | None = None,
    limits: DownloadLimits = DownloadLimits(),
    page_index: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> PagePayload:
    """取回单个 JSON 文档并记录请求信息。"""

    assert_allowed_url(url)
    if opener is None:
        opener = build_opener(proxy)
    last_error: LowairError | None = None
    for attempt in range(limits.max_retries + 1):
        try:
            with opener.open(url, timeout=limits.timeout_s) as response:
                body, status, content_type = _read_response(response, limits.max_page_bytes)
        except LowairError:
            raise
        except Exception as error:  # 网络异常统一映射为 SOURCE_UNAVAILABLE
            last_error = LowairError(
                ErrorCode.SOURCE_UNAVAILABLE,
                f"download failed: {error}",
                {"url": url, "attempt": attempt},
            )
            if attempt < limits.max_retries:
                sleep(limits.retry_backoff_s * (attempt + 1))
                continue
            raise last_error from error
        if status is not None and status in RETRY_STATUSES and attempt < limits.max_retries:
            sleep(limits.retry_backoff_s * (attempt + 1))
            continue
        if status is not None and not (200 <= status < 300):
            retryable = status in RETRY_STATUSES
            raise LowairError(
                ErrorCode.SOURCE_UNAVAILABLE,
                f"HTTP {status} for {url}",
                {"url": url, "status": status},
                retryable=retryable,
            )
        if len(body) > limits.max_page_bytes:
            raise LowairError(
                ErrorCode.PARTIAL_DATA,
                "page exceeds the configured byte cap",
                {"url": url, "bytes": len(body), "max_page_bytes": limits.max_page_bytes},
            )
        try:
            data = json.loads(body)
        except json.JSONDecodeError as error:
            raise LowairError(
                ErrorCode.PARTIAL_DATA,
                f"response is not valid JSON: {error}",
                {"url": url},
            ) from error
        record = FetchRecord(
            url=url,
            retrieved_utc=_utc_now(),
            status=status,
            bytes=len(body),
            sha256=hashlib.sha256(body).hexdigest(),
            content_type=content_type,
            page_index=page_index,
        )
        return PagePayload(url=url, data=data, record=record, body=body)
    raise last_error or LowairError(ErrorCode.SOURCE_UNAVAILABLE, "download failed", {"url": url})


def next_link(data: dict[str, Any]) -> str | None:
    for link in data.get("links", []) or []:
        if isinstance(link, dict) and link.get("rel") == "next":
            href = link.get("href")
            return str(href) if href else None
    return None


def default_id_extractor(data: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for feature in data.get("features", []) or []:
        if not isinstance(feature, dict):
            continue
        feature_id = feature.get("id")
        if feature_id:
            ids.append(str(feature_id))
        for object_id in (feature.get("CityObjects") or {}):
            ids.append(str(object_id))
    return ids


def fetch_paginated(
    start_url: str,
    *,
    opener: Any | None = None,
    proxy: str | None = None,
    limits: DownloadLimits = DownloadLimits(),
    id_extractor: Callable[[dict[str, Any]], list[str]] | None = default_id_extractor,
    strict: bool = True,
    sleep: Callable[[float], None] = time.sleep,
) -> PaginatedFetch:
    """跟随 ``rel=next`` 取回整组页面。

    达到页数/字节/时间上限、遇到重复 URL 或重复 ID 时标记 ``partial``；``strict=True`` 时抛
    ``LowairError(PARTIAL_DATA)``，绝不返回被静默截断的结果。
    """

    start_host = assert_allowed_url(start_url)
    if opener is None:
        opener = build_opener(proxy)

    started = time.monotonic()
    pages: list[PagePayload] = []
    records: list[FetchRecord] = []
    reasons: list[str] = []
    duplicates: list[str] = []
    seen_urls: set[str] = {start_url}
    seen_ids: set[str] = set()
    total_bytes = 0
    url: str | None = start_url
    index = 0

    while url is not None:
        if len(pages) >= limits.max_pages:
            reasons.append(f"page cap reached ({limits.max_pages})")
            break
        page_limits = limits
        if limits.max_seconds is not None:
            remaining = limits.max_seconds - (time.monotonic() - started)
            if remaining <= 0.0:
                reasons.append(f"time budget reached ({limits.max_seconds:g}s)")
                break
            if remaining < limits.timeout_s:
                # 剩余时间不足一个完整超时：收紧本页超时且不再重试，避免超支时间预算。
                page_limits = replace(limits, timeout_s=max(1.0, remaining), max_retries=0)
        page = fetch_json(url, opener=opener, limits=page_limits, page_index=index, sleep=sleep)
        total_bytes += page.record.bytes
        pages.append(page)
        records.append(page.record)
        if id_extractor is not None:
            # 同一页内先自去重（Feature id 与 CityObject id 可能相同），只跨页比较。
            for object_id in sorted(set(id_extractor(page.data))):
                if object_id in seen_ids:
                    if object_id not in duplicates:
                        duplicates.append(object_id)
                else:
                    seen_ids.add(object_id)
        if total_bytes > limits.max_bytes:
            reasons.append(f"byte cap reached ({limits.max_bytes})")
            break
        url = next_link(page.data)
        if url is None:
            break
        host = assert_allowed_url(url)
        if host != start_host:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"pagination host {host} differs from start host {start_host}",
                {"next": url, "start": start_url},
            )
        if url in seen_urls:
            reasons.append(f"repeated pagination URL: {url}")
            break
        seen_urls.add(url)
        index += 1

    if duplicates:
        reasons.append(f"duplicate ids detected: {len(duplicates)}")
    partial = bool(reasons)
    result = PaginatedFetch(
        pages=pages,
        records=records,
        partial=partial,
        reasons=reasons,
        duplicate_ids=duplicates,
        total_bytes=total_bytes,
    )
    if partial and strict:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "paginated download is incomplete",
            {"reasons": reasons, "pages": len(pages), "bytes": total_bytes},
        )
    return result


def write_pages(
    fetch: PaginatedFetch,
    cache_dir: Path,
    *,
    prefix: str,
    first_name: str | None = None,
    start_index: int = 0,
) -> list[Path]:
    """把页面原始字节写入缓存目录（只写新文件，不覆盖已有缓存）。

    写入的是下载到的原始字节，不重新序列化，保证与记录的 SHA256 一致。
    ``start_index`` 是第二页起的编号起点（首页可用 ``first_name`` 单独命名）。
    """

    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for index, page in enumerate(fetch.pages):
        name = first_name if (index == 0 and first_name) else f"{prefix}_{index + start_index:02d}.json"
        path = cache_dir / name
        if path.exists():
            raise LowairError(
                ErrorCode.CONFLICT,
                f"cache file already exists: {path}",
                {"path": str(path)},
            )
        path.write_bytes(page.body)
        paths.append(path)
    return paths


# --- 可续传分页下载 --------------------------------------------------------


def read_probe_records(probe_path: Path) -> list[dict[str, Any]]:
    """读取增量 probe 记录（JSON 列表，或 ``{"results": [...]}``）；缺失/损坏返回空列表。"""

    probe_path = Path(probe_path)
    if not probe_path.is_file():
        return []
    try:
        data = json.loads(probe_path.read_bytes())
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        data = data.get("results", [])
    if not isinstance(data, list):
        return []
    return [dict(item) for item in data if isinstance(item, dict) and item.get("file")]


def write_probe_records(probe_path: Path, records: Iterable[dict[str, Any]]) -> None:
    """原子写出 probe 记录（先写临时文件再替换），避免中断留下半截 JSON。"""

    probe_path = Path(probe_path)
    probe_path.parent.mkdir(parents=True, exist_ok=True)
    temp = probe_path.with_name(probe_path.name + ".tmp")
    temp.write_text(json.dumps(list(records), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, probe_path)


def page_file_name(index: int, *, prefix: str, first_name: str | None = None) -> str:
    """第 ``index`` 页（0 起）在缓存目录里的文件名。"""

    if index == 0 and first_name:
        return first_name
    return f"{prefix}_{index:02d}.json"


def _record_payload(page: PagePayload, name: str) -> dict[str, Any]:
    return {
        "file": name,
        "url": page.url,
        "retrieved_utc": page.record.retrieved_utc,
        "status": page.record.status,
        "bytes": page.record.bytes,
        "sha256": page.record.sha256,
    }


def _cached_page(
    path: Path, name: str, url: str, index: int, record: dict[str, Any] | None
) -> PagePayload | None:
    """读取已落盘的缓存页并核对 probe 记录；无记录或记录不匹配时返回 None 或报错。"""

    if not path.is_file():
        return None
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if record is None:
        # 上次在“写页面文件”与“更新 probe”之间中断：交给调用方重新请求并核对。
        return None
    if record.get("url") and str(record["url"]) != url:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            f"cached page {name} was fetched from a different URL than the pagination chain expects",
            {"file": name, "expected_url": url, "recorded_url": record.get("url")},
        )
    if record.get("sha256") and str(record["sha256"]) != digest:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            f"cached page {name} does not match the recorded sha256",
            {"file": name, "expected": record.get("sha256"), "actual": digest},
        )
    if record.get("bytes") is not None and int(record["bytes"]) != len(raw):
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            f"cached page {name} does not match the recorded byte count",
            {"file": name, "expected": record.get("bytes"), "actual": len(raw)},
        )
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            f"cached page {name} is not valid JSON: {error}",
            {"file": name},
        ) from error
    status = record.get("status")
    page_record = FetchRecord(
        url=url,
        retrieved_utc=str(record.get("retrieved_utc") or ""),
        status=int(status) if status is not None else None,
        bytes=len(raw),
        sha256=digest,
        content_type=None,
        page_index=index,
    )
    return PagePayload(url=url, data=data, record=page_record, body=raw, file_name=name)


def fetch_paginated_resumable(
    start_url: str,
    cache_dir: Path,
    *,
    prefix: str,
    progress_path: Path,
    first_name: str | None = None,
    seed_records: Iterable[dict[str, Any]] = (),
    opener: Any | None = None,
    proxy: str | None = None,
    limits: DownloadLimits = DownloadLimits(),
    id_extractor: Callable[[dict[str, Any]], list[str]] | None = default_id_extractor,
    strict: bool = True,
    sleep: Callable[[float], None] = time.sleep,
) -> PaginatedFetch:
    """跟随 ``rel=next`` 取回整组页面，支持断点续传。

    - 每取回一页立即把**原始字节**写入 ``cache_dir``，并原子更新 ``progress_path`` 中的记录
      （file / url / retrieved_utc / status / bytes / sha256）。中途进程退出或达到预算后，
      再次调用会读取已落盘的页面、核对其 sha256/字节数/URL，并沿其 ``links[rel=next]`` 继续，
      不会从第一页重新下载。``seed_records`` 可提供额外的已知记录（如已完成的最终 probe）。
    - 缓存文件存在但缺记录（上次在写文件与写记录之间中断）时，重新请求一次并核对
      sha256：一致则补记，不一致报 CONFLICT。
    - 页数/字节/时间上限对整条分页链生效（含复用页）；达到上限时按 PARTIAL_DATA 报告，
      已下载部分保留在缓存中供续传，绝不静默截断。
    """

    start_host = assert_allowed_url(start_url)
    if opener is None:
        opener = build_opener(proxy)
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    progress_path = Path(progress_path)
    existing: dict[str, dict[str, Any]] = {}
    for item in list(seed_records) + read_probe_records(progress_path):
        if isinstance(item, dict) and item.get("file"):
            existing.setdefault(str(item["file"]), dict(item))

    started = time.monotonic()
    pages: list[PagePayload] = []
    records: list[FetchRecord] = []
    reasons: list[str] = []
    duplicates: list[str] = []
    seen_urls: set[str] = {start_url}
    seen_ids: set[str] = set()
    total_bytes = 0
    url: str | None = start_url
    index = 0

    while url is not None:
        if len(pages) >= limits.max_pages:
            reasons.append(f"page cap reached ({limits.max_pages})")
            break
        name = page_file_name(index, prefix=prefix, first_name=first_name)
        path = cache_dir / name
        page = _cached_page(path, name, url, index, existing.get(name))
        if page is None:
            page_limits = limits
            if limits.max_seconds is not None:
                remaining = limits.max_seconds - (time.monotonic() - started)
                if remaining <= 0.0:
                    reasons.append(f"time budget reached ({limits.max_seconds:g}s)")
                    break
                if remaining < limits.timeout_s:
                    # 剩余时间不足一个完整超时：收紧本页超时且不再重试，避免超支时间预算。
                    page_limits = replace(limits, timeout_s=max(1.0, remaining), max_retries=0)
            fetched = fetch_json(url, opener=opener, limits=page_limits, page_index=index, sleep=sleep)
            if path.is_file():
                # 文件已存在但无记录：核对与本次响应字节完全一致，绝不覆盖已有证据。
                if hashlib.sha256(path.read_bytes()).hexdigest() != fetched.record.sha256:
                    raise LowairError(
                        ErrorCode.CONFLICT,
                        f"cache file {name} exists without a probe record and differs from the server response",
                        {"file": name, "path": str(path)},
                    )
            else:
                path.write_bytes(fetched.body)
            page = replace(fetched, file_name=name)
            existing[name] = _record_payload(page, name)
            write_probe_records(progress_path, existing.values())
        total_bytes += page.record.bytes
        pages.append(page)
        records.append(page.record)
        if id_extractor is not None:
            # 同一页内先自去重（Feature id 与 CityObject id 可能相同），只跨页比较。
            for object_id in sorted(set(id_extractor(page.data))):
                if object_id in seen_ids:
                    if object_id not in duplicates:
                        duplicates.append(object_id)
                else:
                    seen_ids.add(object_id)
        if total_bytes > limits.max_bytes:
            reasons.append(f"byte cap reached ({limits.max_bytes})")
            break
        url = next_link(page.data)
        if url is None:
            break
        host = assert_allowed_url(url)
        if host != start_host:
            raise LowairError(
                ErrorCode.VALIDATION_ERROR,
                f"pagination host {host} differs from start host {start_host}",
                {"next": url, "start": start_url},
            )
        if url in seen_urls:
            reasons.append(f"repeated pagination URL: {url}")
            break
        seen_urls.add(url)
        index += 1

    if duplicates:
        reasons.append(f"duplicate ids detected: {len(duplicates)}")
    partial = bool(reasons)
    result = PaginatedFetch(
        pages=pages,
        records=records,
        partial=partial,
        reasons=reasons,
        duplicate_ids=duplicates,
        total_bytes=total_bytes,
    )
    if partial and strict:
        raise LowairError(
            ErrorCode.PARTIAL_DATA,
            "paginated download is incomplete",
            {
                "reasons": reasons,
                "pages": len(pages),
                "bytes": total_bytes,
                "cache_pages": sum(1 for page in pages if page.file_name and (cache_dir / page.file_name).is_file()),
            },
        )
    return result
