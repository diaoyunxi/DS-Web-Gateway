"""审查回归用例：守卫风控告警、重放渲染工具调用、WS 停止语义与生产构造路径。

运行：pytest pytests/test_audit_regressions.py -q
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("DATA_DIR", "data-test")

import pytest

from gateway.render import render_full
from gateway.ws_client import GatewayWSClient
from server.browser import DeepSeekDriver, ThreadSuspended
from server.config import SELECTORS


# ---------------------------------------------------------------- 风控告警

class _Page:
    def __init__(self, present: set[str]) -> None:
        self.present = present

    def locator(self, selector: str):
        present = self.present

        class _Loc:
            @property
            def first(self):
                return self

            async def count(self) -> int:
                return 1 if selector in present else 0

            async def get_attribute(self, name: str):
                return None

        return _Loc()


class _Engine:
    def __init__(self) -> None:
        self.shots: list[str] = []

    async def screenshot(self, page, name: str) -> str:
        self.shots.append(name)
        return f"/tmp/{name}.png"


class _Alerts:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def alert(self, kind: str, subject: str, body: str) -> bool:
        self.calls.append((kind, subject, body))
        return True


def _driver(page, alerts=None):
    settings = SimpleNamespace(
        deepseek_url="https://chat.deepseek.com/",
        typing_max_chars=100,
        typing_delay_min_ms=0,
        typing_delay_max_ms=0,
        human_pause_probability=0.0,
        generation_start_timeout=0.2,
        generation_done_timeout=1.0,
        upload_wait_timeout=1.0,
    )
    return DeepSeekDriver(_Engine(), settings, page, alerts), settings


def test_risk_captcha_alerts_screenshots_and_suspends():
    """验证码命中时必须"截图 + 告警 + 挂起"，而不是 AttributeError。"""
    async def scenario():
        alerts = _Alerts()
        page = _Page({SELECTORS["risk_captcha"][0]})
        driver, _ = _driver(page, alerts)
        with pytest.raises(ThreadSuspended, match="验证码"):
            await driver._check_risk()
        assert alerts.calls[0][0] == "risk-captcha"
        assert "/tmp/risk-captcha.png" in alerts.calls[0][2]
        assert driver._engine.shots == ["risk-captcha"]

    asyncio.run(scenario())


def test_risk_without_alert_manager_still_suspends():
    """未注入告警器时降级为日志，风控检测本身不能崩。"""
    async def scenario():
        page = _Page({SELECTORS["risk_captcha"][0]})
        driver, _ = _driver(page)  # alerts 缺省
        with pytest.raises(ThreadSuspended, match="验证码"):
            await driver._check_risk()

    asyncio.run(scenario())


def test_login_wall_alert_uses_injected_manager():
    async def scenario():
        alerts = _Alerts()
        page = _Page({SELECTORS["login_wall"][0]})  # 输入框消失
        driver, _ = _driver(page, alerts)
        with pytest.raises(ThreadSuspended, match="登录墙"):
            await driver._check_risk(force=True)
        assert alerts.calls[0][0] == "login-wall"

    asyncio.run(scenario())


# ---------------------------------------------------------------- 重放渲染

def test_render_full_keeps_tool_calls_with_empty_content():
    """assistant 的 tool_calls 消息常无 content，不能被空文本判断提前丢弃。"""
    msgs = [
        {"role": "user", "content": "问题"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"function": {"name": "get_weather"}},
                {"function": {"name": "search"}},
            ],
        },
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "f"}}]},
    ]
    text = render_full(msgs)
    assert "assistant: （调用了工具：get_weather, search）" in text
    assert "assistant: （调用了工具：f）" in text
    assert text.count("assistant: （调用了工具") == 2


def test_render_full_skips_truly_empty_assistant():
    text = render_full([{"role": "assistant", "content": ""}])
    assert "assistant:" not in text


def test_render_full_includes_tool_call_id_and_arguments():
    """重放时模型要能把 [工具结果] 关联回调用并知道入参。"""
    msgs = [
        {"role": "user", "content": "查天气"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_1",
            "function": {"name": "get_weather", "arguments": '{"city":"成都"}'},
        }]},
        {"role": "tool", "tool_call_id": "call_1", "content": "晴 18℃"},
    ]
    text = render_full(msgs)
    assert "[工具调用 call_1] get_weather" in text
    assert '{"city":"成都"}' in text
    assert "[工具结果 call_1] 晴 18℃" in text


# ---------------------------------------------------------------- WS 停止语义

def _client() -> GatewayWSClient:
    return GatewayWSClient(
        SimpleNamespace(
            resolved_ws_url="ws://127.0.0.1:1/{token}/ws",
            path_token="tok", ws_secret="s", ws_heartbeat=30,
        )
    )


def test_stop_awaits_cancelled_run_task():
    """stop() 返回后连接循环任务必须已结束，不能停在 cancelling。"""
    async def scenario():
        client = _client()
        await client.start()
        await client.stop()
        assert client._closing
        assert client._task.cancelled() or client._task.done()

    asyncio.run(scenario())


def test_run_awaits_heartbeat_after_cancel(monkeypatch):
    """连接循环退出时心跳任务必须已结束，不能在 stop() 后残留 in-flight send。"""
    import gateway.ws_client as ws_mod

    hb_started = asyncio.Event()

    class _WS:
        def __init__(self):
            self._q: asyncio.Queue = asyncio.Queue()

        async def send(self, data):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self._q.get()

        async def close(self):
            self._q.put_nowait(_SENTINEL)

    _SENTINEL = object()

    class _Connect:
        def __init__(self, ws):
            self.ws = ws

        async def __aenter__(self):
            return self.ws

        async def __aexit__(self, *args):
            return False

    async def scenario():
        client = _client()
        client._settings.ws_heartbeat = 0.01
        ws = _WS()
        monkeypatch.setattr(ws_mod.websockets, "connect", lambda *a, **k: _Connect(ws))
        orig_hb = client._heartbeat

        async def tracked_hb(conn):
            hb_started.set()
            return await orig_hb(conn)

        monkeypatch.setattr(client, "_heartbeat", tracked_hb)
        await client.start()
        await client.wait_connected(2.0)
        await hb_started.wait()
        await client.stop()
        # 若 _run 只在 finally 里 cancel 而不 await，stop() 返回时任务仍可能存活
        alive = [t for t in asyncio.all_tasks()
                 if t is not asyncio.current_task() and not t.done()
                 and "heartbeat" in str(t.get_coro())]
        assert not alive, f"心跳任务未在 stop 前结束: {alive}"

    asyncio.run(scenario())


# ---------------------------------------------------------------- 生产构造路径

def test_session_manager_passes_alerts_to_driver(monkeypatch, tmp_path):
    """SessionManager 创建会话时必须把 AlertManager 传给 DeepSeekDriver。"""
    import server.sessions as sessions_mod

    class _Ctx:
        def __init__(self):
            self.page = object()

        async def new_page(self):
            return self.page

    class _Engine:
        async def new_context(self, cookies):
            return _Ctx()

    created: list[tuple] = []

    class _FakeDriver:
        def __init__(self, engine, settings, page, alerts=None):
            created.append((engine, settings, page, alerts))

        async def goto_home(self):
            return None

    monkeypatch.setattr(sessions_mod, "DeepSeekDriver", _FakeDriver)
    monkeypatch.setattr(sessions_mod, "load_cookies", lambda _s: [])
    monkeypatch.setattr(sessions_mod, "Path", lambda p: Path(tmp_path) / "images")

    settings = SimpleNamespace(max_contexts=3, acquire_timeout=1.0, data_dir=str(tmp_path))
    alerts = _Alerts()
    manager = sessions_mod.SessionManager(_Engine(), settings, alerts, object(), object())

    async def scenario():
        session, is_new = await manager.get_or_create("key-1", [])
        assert is_new
        assert session.driver is not None

    asyncio.run(scenario())
    assert len(created) == 1
    assert created[0][3] is alerts, "driver 必须收到 alerts，否则风控检测会抛 AttributeError"
