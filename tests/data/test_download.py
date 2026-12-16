"""下载器测试：全部使用假 opener，不触网。"""

from __future__ import annotations

import json
import urllib.request

import pytest

from lowair.schemas.common import ErrorCode, LowairError
from lowair.sources import download


class FakeResponse:
    def __init__(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.status = status
        self._body = body
        self.headers = {"Content-Type": content_type}

    def read(self, amount: int | None = None) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


class FakeOpener:
    """url → (status, body) 或 [(status, body), ...]（按调用顺序消费）。"""

    def __init__(self, routes: dict[str, object], *, errors: dict[str, Exception] | None = None) -> None:
        self.routes = {url: list(value) if isinstance(value, list) else [value] for url, value in routes.items()}
        self.errors = errors or {}
        self.requested: list[str] = []

    def open(self, url: str, timeout: float | None = None) -> FakeResponse:
        self.requested.append(url)
        if url in self.errors:
            raise self.errors[url]
        queue = self.routes[url]
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        return FakeResponse(status, body)


def _json(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


START = "https://api.3dbag.nl/collections/pand/items?bbox=84000,446750,84500,447250&limit=1000"
NEXT_1 = "https://api.3dbag.nl/collections/pand/items?bbox=84000,446750,84500,447250&offset=101&limit=100"
NEXT_2 = "https://api.3dbag.nl/collections/pand/items?bbox=84000,446750,84500,447250&offset=201&limit=100"


def _page(features: list[str], next_url: str | None) -> bytes:
    payload = {
        "metadata": {"transform": {"scale": [0.001] * 3, "translate": [0.0, 0.0, 0.0]}},
        "features": [{"id": name, "vertices": [[0, 0, 0]], "CityObjects": {name: {"type": "Building"}}} for name in features],
        "links": [{"rel": "next", "href": next_url}] if next_url else [],
    }
    return _json(payload)


def test_fetch_json_records_url_status_bytes_and_sha256():
    opener = FakeOpener({START: (200, _page(["b1"], None))})
    page = download.fetch_json(START, opener=opener)

    assert page.record.url == START
    assert page.record.status == 200
    assert page.record.bytes == len(page.body)
    assert len(page.record.sha256) == 64
    assert page.record.retrieved_utc.endswith("Z")
    assert opener.requested == [START]


def test_host_allowlist_blocks_foreign_hosts():
    opener = FakeOpener({})
    with pytest.raises(LowairError) as error:
        download.fetch_json("https://evil.example.com/collections/pand/items", opener=opener)
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    assert opener.requested == []


def test_credentials_are_rejected():
    opener = FakeOpener({})
    with pytest.raises(LowairError) as error:
        download.fetch_json("https://user:secret@api.3dbag.nl/collections/pand/items", opener=opener)
    assert error.value.code == ErrorCode.VALIDATION_ERROR

    with pytest.raises(LowairError) as error:
        download.fetch_json("https://api.3dbag.nl/collections/pand/items?api_key=abc", opener=opener)
    assert error.value.code == ErrorCode.VALIDATION_ERROR
    assert opener.requested == []


def test_pagination_follows_next_links_only():
    opener = FakeOpener(
        {
            START: (200, _page(["b1"], NEXT_1)),
            NEXT_1: (200, _page(["b2"], NEXT_2)),
            NEXT_2: (200, _page(["b3"], None)),
        }
    )
    result = download.fetch_paginated(START, opener=opener)

    assert opener.requested == [START, NEXT_1, NEXT_2]
    assert len(result.pages) == 3
    assert result.partial is False
    assert result.total_bytes > 0


def test_repeated_pagination_url_is_partial_data():
    opener = FakeOpener({START: (200, _page(["b1"], START))})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated(START, opener=opener)
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert any("repeated pagination URL" in reason for reason in error.value.details["reasons"])


def test_duplicate_ids_are_partial_data():
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b1"], None))})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated(START, opener=opener)
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert error.value.details["reasons"]


def test_page_cap_reports_partial_data():
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b2"], None))})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated(START, opener=opener, limits=download.DownloadLimits(max_pages=1))
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert opener.requested == [START]


def test_byte_cap_reports_partial_data():
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b2"], None))})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated(START, opener=opener, limits=download.DownloadLimits(max_bytes=10))
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_page_byte_cap_reports_partial_data():
    opener = FakeOpener({START: (200, _page(["b1"], None))})
    with pytest.raises(LowairError) as error:
        download.fetch_json(START, opener=opener, limits=download.DownloadLimits(max_page_bytes=10))
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_non_strict_mode_returns_partial_result():
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1))})
    result = download.fetch_paginated(
        START, opener=opener, limits=download.DownloadLimits(max_pages=1), strict=False
    )
    assert result.partial is True
    assert result.reasons


def test_zero_time_budget_reports_partial_data_without_requests():
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1))})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated(START, opener=opener, limits=download.DownloadLimits(max_seconds=0.0))
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert any("time budget reached" in reason for reason in error.value.details["reasons"])
    assert opener.requested == []


def test_time_budget_that_is_not_reached_does_not_change_results():
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b2"], None))})
    result = download.fetch_paginated(START, opener=opener, limits=download.DownloadLimits(max_seconds=600.0))
    assert result.partial is False
    assert len(result.pages) == 2


def test_time_budget_truncation_is_partial_in_non_strict_mode(monkeypatch):
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b2"], None))})
    clock = {"now": 0.0}

    def _fake_monotonic() -> float:
        return clock["now"]

    def _fake_sleep(seconds: float) -> None:
        clock["now"] += seconds

    real_open = opener.open

    def _advancing_open(url: str, timeout: float | None = None):
        clock["now"] += 20.0
        return real_open(url, timeout=timeout)

    opener.open = _advancing_open  # type: ignore[method-assign]
    monkeypatch.setattr(download.time, "monotonic", _fake_monotonic)
    result = download.fetch_paginated(
        START,
        opener=opener,
        limits=download.DownloadLimits(max_pages=10, max_seconds=15.0),
        strict=False,
        sleep=_fake_sleep,
    )
    assert result.partial is True
    assert len(result.pages) == 1
    assert any("time budget reached" in reason for reason in result.reasons)


def test_cross_host_next_link_is_rejected():
    foreign = "https://api.pdok.nl/collections/pand/items?offset=1"
    opener = FakeOpener({START: (200, _page(["b1"], foreign))})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated(START, opener=opener)
    assert error.value.code == ErrorCode.VALIDATION_ERROR


def test_forbidden_status_stops_without_retrying():
    opener = FakeOpener({START: (403, b"{}")})
    with pytest.raises(LowairError) as error:
        download.fetch_json(START, opener=opener, limits=download.DownloadLimits(max_retries=3), sleep=lambda _: None)
    assert error.value.code == ErrorCode.SOURCE_UNAVAILABLE
    assert error.value.retryable is False
    assert opener.requested == [START]


def test_retryable_status_is_retried_then_succeeds():
    opener = FakeOpener({START: [(503, b"{}"), (200, _page(["b1"], None))]})
    page = download.fetch_json(
        START, opener=opener, limits=download.DownloadLimits(max_retries=2), sleep=lambda _: None
    )
    assert page.record.status == 200
    assert opener.requested == [START, START]


def test_network_error_maps_to_source_unavailable():
    opener = FakeOpener({}, errors={START: OSError("connection reset")})
    with pytest.raises(LowairError) as error:
        download.fetch_json(START, opener=opener, limits=download.DownloadLimits(max_retries=1), sleep=lambda _: None)
    assert error.value.code == ErrorCode.SOURCE_UNAVAILABLE


def test_invalid_json_is_partial_data():
    opener = FakeOpener({START: (200, b"not json")})
    with pytest.raises(LowairError) as error:
        download.fetch_json(START, opener=opener)
    assert error.value.code == ErrorCode.PARTIAL_DATA


def test_default_opener_does_not_read_system_proxy(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:7897")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:7897")

    def _forbidden(*args, **kwargs):  # pragma: no cover - 只在被调用时触发
        raise AssertionError("不得读取系统代理设置")

    monkeypatch.setattr(urllib.request, "getproxies", _forbidden)
    monkeypatch.setattr(urllib.request, "getproxies_environment", _forbidden, raising=False)
    opener = download.build_opener(None)
    assert opener is not None
    assert not any(isinstance(handler, urllib.request.ProxyHandler) for handler in opener.handlers)


def test_explicit_proxy_only_affects_the_returned_opener(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    opener = download.build_opener("http://127.0.0.1:7897")
    proxy_handlers = [handler for handler in opener.handlers if isinstance(handler, urllib.request.ProxyHandler)]
    assert len(proxy_handlers) == 1
    assert proxy_handlers[0].proxies == {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}


def test_write_pages_keeps_raw_bytes_and_refuses_to_overwrite(tmp_path):
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b2"], None))})
    result = download.fetch_paginated(START, opener=opener)
    paths = download.write_pages(result, tmp_path, prefix="page", first_name="first.json")
    assert [path.name for path in paths] == ["first.json", "page_01.json"]
    for path, page in zip(paths, result.pages):
        assert path.read_bytes() == page.body

    with pytest.raises(LowairError) as error:
        download.write_pages(result, tmp_path, prefix="page", first_name="first.json")
    assert error.value.code == ErrorCode.CONFLICT


def test_next_link_and_default_id_extractor():
    payload = json.loads(_page(["b1"], NEXT_1))
    assert download.next_link(payload) == NEXT_1
    assert download.next_link({"links": []}) is None
    assert download.default_id_extractor(payload) == ["b1", "b1"]


# --- 可续传分页下载 --------------------------------------------------------


def test_resumable_fetch_skips_cached_pages_and_continues_from_next_link(tmp_path):
    progress = tmp_path / "progress.json"
    opener = FakeOpener(
        {
            START: (200, _page(["b1"], NEXT_1)),
            NEXT_1: (200, _page(["b2"], NEXT_2)),
            NEXT_2: (200, _page(["b3"], None)),
        }
    )
    first = download.fetch_paginated_resumable(
        START,
        tmp_path,
        prefix="p",
        first_name="first.json",
        progress_path=progress,
        opener=opener,
        limits=download.DownloadLimits(max_pages=2),
        strict=False,
    )
    assert first.partial is True
    assert len(first.pages) == 2
    assert [page.file_name for page in first.pages] == ["first.json", "p_01.json"]
    assert opener.requested == [START, NEXT_1]
    assert [record["file"] for record in download.read_probe_records(progress)] == ["first.json", "p_01.json"]
    first_retrieved = first.records[0].retrieved_utc

    # 续传：假 opener 只认识第 3 页；已落盘的 1、2 页（含其 next 链接）直接复用，不再请求
    resume_opener = FakeOpener({NEXT_2: (200, _page(["b3"], None))})
    second = download.fetch_paginated_resumable(
        START,
        tmp_path,
        prefix="p",
        first_name="first.json",
        progress_path=progress,
        opener=resume_opener,
        limits=download.DownloadLimits(max_pages=10),
    )
    assert second.partial is False
    assert len(second.pages) == 3
    assert resume_opener.requested == [NEXT_2]
    assert second.records[0].retrieved_utc == first_retrieved  # 复用页保留原始取回时间
    assert [record["file"] for record in download.read_probe_records(progress)] == [
        "first.json",
        "p_01.json",
        "p_02.json",
    ]

    # 全部命中缓存时，即使时间预算为 0 也不再发请求
    idle_opener = FakeOpener({})
    third = download.fetch_paginated_resumable(
        START,
        tmp_path,
        prefix="p",
        first_name="first.json",
        progress_path=progress,
        opener=idle_opener,
        limits=download.DownloadLimits(max_seconds=0.0),
    )
    assert third.partial is False
    assert len(third.pages) == 3
    assert idle_opener.requested == []


def test_resumable_fetch_rejects_tampered_cached_page(tmp_path):
    progress = tmp_path / "progress.json"
    opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b2"], None))})
    download.fetch_paginated_resumable(
        START,
        tmp_path,
        prefix="p",
        first_name="first.json",
        progress_path=progress,
        opener=opener,
        limits=download.DownloadLimits(max_pages=1),
        strict=False,
    )
    (tmp_path / "first.json").write_bytes(_page(["b1"], NEXT_1) + b" ")
    resume_opener = FakeOpener({NEXT_1: (200, _page(["b2"], None))})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated_resumable(
            START, tmp_path, prefix="p", first_name="first.json", progress_path=progress, opener=resume_opener
        )
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert error.value.details["file"] == "first.json"
    assert resume_opener.requested == []


def test_resumable_fetch_redownloads_page_without_progress_record(tmp_path):
    progress = tmp_path / "progress.json"
    first_opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b2"], None))})
    download.fetch_paginated_resumable(
        START,
        tmp_path,
        prefix="p",
        first_name="first.json",
        progress_path=progress,
        opener=first_opener,
        limits=download.DownloadLimits(max_pages=1),
        strict=False,
    )
    # 模拟“页面文件已写出、进度记录尚未更新”就中断
    progress.unlink()

    # 服务端返回与已落盘文件一致：补记后继续，不覆盖已有文件
    same_opener = FakeOpener({START: (200, _page(["b1"], NEXT_1)), NEXT_1: (200, _page(["b2"], None))})
    healed = download.fetch_paginated_resumable(
        START, tmp_path, prefix="p", first_name="first.json", progress_path=progress, opener=same_opener
    )
    assert healed.partial is False
    assert len(healed.pages) == 2
    assert same_opener.requested == [START, NEXT_1]
    assert [record["file"] for record in download.read_probe_records(progress)] == ["first.json", "p_01.json"]

    # 服务端返回与已落盘文件不同：报 CONFLICT，保留原文件不覆盖
    progress.unlink()
    before = (tmp_path / "first.json").read_bytes()
    conflict_opener = FakeOpener({START: (200, _page(["b1-changed"], NEXT_1))})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated_resumable(
            START, tmp_path, prefix="p", first_name="first.json", progress_path=progress, opener=conflict_opener
        )
    assert error.value.code == ErrorCode.CONFLICT
    assert (tmp_path / "first.json").read_bytes() == before


def test_resumable_fetch_page_cap_counts_cached_pages(tmp_path):
    progress = tmp_path / "progress.json"
    routes = {
        START: (200, _page(["b1"], NEXT_1)),
        NEXT_1: (200, _page(["b2"], NEXT_2)),
        NEXT_2: (200, _page(["b3"], None)),
    }
    download.fetch_paginated_resumable(
        START,
        tmp_path,
        prefix="p",
        first_name="first.json",
        progress_path=progress,
        opener=FakeOpener(routes),
        limits=download.DownloadLimits(max_pages=2),
        strict=False,
    )
    idle_opener = FakeOpener({})
    with pytest.raises(LowairError) as error:
        download.fetch_paginated_resumable(
            START,
            tmp_path,
            prefix="p",
            first_name="first.json",
            progress_path=progress,
            opener=idle_opener,
            limits=download.DownloadLimits(max_pages=2),
        )
    assert error.value.code == ErrorCode.PARTIAL_DATA
    assert any("page cap reached" in reason for reason in error.value.details["reasons"])
    assert error.value.details["pages"] == 2
    assert idle_opener.requested == []
