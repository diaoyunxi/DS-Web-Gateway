"""等待超时后发出的 stop 必须落在正确的会话上。

运行：python3 -m pytest pytests/test_pump_timeout_stop.py -q
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gateway.openai_api as api  # noqa: E402
from common.schemas import StopMessage  # noqa: E402


class FakeWS:
    def __init__(self):
        self.sent: list = []

    async def send(self, msg):
        self.sent.append(msg)

    def unregister(self, request_id):
        pass


@pytest.fixture
def env(monkeypatch):
    fake = FakeWS()
    monkeypatch.setattr(api, "get_settings", lambda: SimpleNamespace(request_timeout=0.01))
    monkeypatch.setattr(api, "get_ws_client", lambda: fake)
    return fake


def stops(fake):
    return [m for m in fake.sent if isinstance(m, StopMessage)]


def test_pump_timeout_targets_request_session(env):
    async def run():
        queue: asyncio.Queue = asyncio.Queue()
        with pytest.raises(api.UpstreamError, match="超时"):
            await api._pump("rid-1", queue, "alice")
    asyncio.run(run())
    assert [s.session_key for s in stops(env)] == ["alice"]


def test_stream_timeout_targets_request_session(env):
    async def run():
        queue: asyncio.Queue = asyncio.Queue()
        return [c async for c in api._stream("rid-2", "bob", queue, "cid", "deepseek-web")]
    chunks = asyncio.run(run())
    assert any("[网关错误]" in c for c in chunks)
    assert [s.session_key for s in stops(env)] == ["bob"]
