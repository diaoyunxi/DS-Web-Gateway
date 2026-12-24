"""图片代下载必须在流式读取时即时限额，不能先缓冲整个响应体。"""

from __future__ import annotations

import asyncio
import base64
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gateway.openai_api as api  # noqa: E402


class FakeStreamResponse:
    def __init__(self, chunks, status_code=200, headers=None):
        self.chunks = list(chunks)
        self.status_code = status_code
        self.headers = headers or {"content-type": "image/png"}
        self.reads = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aiter_bytes(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.streams = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def stream(self, method, url, timeout=None):
        assert method == "GET"
        resp = self.responses.pop(0)
        self.streams.append((url, resp))
        return resp


def _install(monkeypatch, responses):
    client = FakeClient(responses)
    checked = []

    def fake_assert(url):
        checked.append(url)

    monkeypatch.setattr(api.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(api, "assert_public_image_url", fake_assert)
    return client, checked


def test_oversized_image_stops_reading_immediately(monkeypatch):
    monkeypatch.setattr(api, "_MAX_IMAGE_DOWNLOAD", 10)
    resp = FakeStreamResponse([b"a" * 6, b"b" * 6, b"c" * 1000])
    client, _ = _install(monkeypatch, [resp])
    assert asyncio.run(api._to_data_uri("https://example.com/a.png")) is None
    assert resp.reads == 2, "超过限额后不应继续读取剩余响应体"


def test_small_image_returns_data_uri(monkeypatch):
    resp = FakeStreamResponse([b"ab", b"cd"])
    client, _ = _install(monkeypatch, [resp])
    uri = asyncio.run(api._to_data_uri("https://example.com/a.png"))
    assert uri == "data:image/png;base64," + base64.b64encode(b"abcd").decode("ascii")


def test_redirect_hop_is_rechecked_and_streamed(monkeypatch):
    first = FakeStreamResponse([], status_code=302, headers={"location": "/b.png"})
    second = FakeStreamResponse([b"ok"])
    client, checked = _install(monkeypatch, [first, second])
    uri = asyncio.run(api._to_data_uri("https://example.com/a.png"))
    assert uri == "data:image/png;base64," + base64.b64encode(b"ok").decode("ascii")
    assert checked == [
        "https://example.com/a.png",
        "https://example.com/b.png",
    ], "重定向后的每一跳都要重新做公网校验"
    assert first.reads == 0, "重定向响应不应读取响应体"
