"""会话隔离回归：pending 注册表全局共享，call_id 必须绑定其登记会话。

运行：pytest pytests/test_pending_isolation.py -q
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.pending import PendingCallRegistry


def _registry_with_two_calls():
    reg = PendingCallRegistry(ttl=600)
    a, _ = asyncio.run(reg.register("code-A", "search", {"q": "a"}))
    b, _ = asyncio.run(reg.register("code-B", "search", {"q": "b"}))
    return reg, a, b


def test_set_result_rejects_foreign_session():
    """②用自己的 session_key 不能给别人的 call_id 回传工具结果。"""
    reg, a, b = _registry_with_two_calls()

    async def scenario():
        assert await reg.set_result(a.call_id, "stolen", code="code-B") is False
        assert a.event.is_set() is False
        assert await reg.set_result(b.call_id, "ok", code="code-B") is True
        assert await reg.wait_result(b.call_id, 0.01) == "ok"

    asyncio.run(scenario())


def test_set_result_without_code_keeps_legacy_behavior():
    """未传 code 的旧调用点仍按 call_id 直达（兼容内部调用）。"""
    reg, a, _ = _registry_with_two_calls()

    async def scenario():
        assert await reg.set_result(a.call_id, "ok") is True

    asyncio.run(scenario())
    assert a.result == "ok"


def test_result_endpoint_rejects_foreign_call_id():
    """/result?code=A&call_id=B 不能读取并消费 B 会话的工具结果。"""
    import pytest

    pytest.importorskip("fastapi")
    from server.public_api import result as result_endpoint

    reg, a, b = _registry_with_two_calls()

    async def scenario():
        assert await reg.set_result(b.call_id, "secret-of-B", code="code-B") is True

        session_a = SimpleNamespace(code="code-A", pending=reg, last_active=0.0)
        ctx = SimpleNamespace(
            settings=SimpleNamespace(
                valid_tokens={"tok"},
                result_url=lambda token: f"https://s/{token}/result",
                result_max_bytes=65536,
                poll_timeout=0.01,
                trust_forwarded_for=False,
            ),
            audit=SimpleNamespace(record=lambda **kw: None),
            manager=SimpleNamespace(get_by_code=lambda code: session_a if code == "code-A" else None),
        )
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)),
            headers={},
            url=SimpleNamespace(path="/tok/result"),
            client=SimpleNamespace(host="127.0.0.1"),
        )
        resp = await result_endpoint(request, "tok", "code-A", b.call_id)
        assert "call_id 不存在或已过期" in resp.body.decode("utf-8")
        # B 的结果没有被 A 消费掉
        assert b.consumed is False
        assert await reg.consume(b.call_id) == "secret-of-B"

    asyncio.run(scenario())
