"""停止必须能打断**真的在阻塞的地方**，不只是设个标志。

用户反馈：「因为 HTTP 轮询 所以永远等不到停止请求」，
实测下来：
  - HTTP 层 /api/stop 往返只要 6 毫秒（不堵）
  - token.cancel() 也能立刻让线程醒（如果它正好在等某个事件）
  - **但真 provider 阻塞在 socket 上时，cancel 没有任何东西能接收它**

Requests 的模块级 `requests.post` 在拿到 response 对象之前**没有句柄**：
DNS / TCP / TLS / 发请求 / 等首字节，这整段都拦不住。
慢网络下 TLS 握手能卡满 connect timeout（30 秒），期间点停止毫无反应。

所以流式路径必须用 Session（有 close()，close 掉就拆 socket）。
本文件锁住这个行为。
"""
import threading
import time

import pytest

from agent.cancel import CancelledError, CancelToken


class _FakeSession:
    """模拟 requests.Session。

    post() 会一直卡着，直到 close() 被调用（另一个线程）——
    这正是 TLS 握手中途被取消的样子。
    """

    instances = []

    def __init__(self):
        self.closed = threading.Event()
        self.posted = threading.Event()
        _FakeSession.instances.append(self)

    def post(self, url, **kwargs):
        self.posted.set()
        # 卡住，直到有人 close()
        self.closed.wait(60)
        raise OSError("session closed")

    def close(self):
        self.closed.set()


@pytest.fixture
def fake_session(monkeypatch):
    import requests as _requests

    _FakeSession.instances = []
    monkeypatch.setattr(_requests, "Session", _FakeSession)
    return _FakeSession


def _provider():
    from agent.providers.openai_provider import OpenAIProvider

    return OpenAIProvider(
        api_key="sk-test", base_url="https://example.invalid/v1",
        model="m", protocol="chat",
    )


class TestStreamChatCancel:
    """流式请求：cancel 必须能把卡在连接阶段的请求打断。"""

    def test_cancel_during_connect_raises_cancelled(self, fake_session):
        provider = _provider()
        token = CancelToken()
        result = {}

        def _run():
            try:
                provider.stream_chat(
                    [{"role": "user", "content": "hi"}],
                    on_delta=lambda p, k: None, cancel=token,
                )
                result["ok"] = True
            except CancelledError:
                result["cancelled"] = True
            except Exception as exc:  # noqa: BLE001
                result["error"] = repr(exc)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()

        # 等请求真的发出去（卡在 connect 上）
        deadline = time.time() + 5
        while time.time() < deadline and not fake_session.instances:
            time.sleep(0.01)
        assert fake_session.instances, "没建 Session"
        session = fake_session.instances[0]
        assert session.posted.wait(5), "请求没发出去"

        # 取消 —— Session.close() 会被调用，post() 立刻抛
        token.cancel("user")
        thread.join(timeout=10)
        assert not thread.is_alive(), "cancel 之后请求没被打断"
        assert result.get("cancelled"), result

    def test_cancel_before_request_raises(self, fake_session):
        provider = _provider()
        token = CancelToken()
        token.cancel("user")
        with pytest.raises(CancelledError):
            provider.stream_chat(
                [{"role": "user", "content": "hi"}],
                on_delta=lambda p, k: None, cancel=token,
            )

    def test_session_is_closed_after_normal_end(self, fake_session):
        """正常跑完也要把 Session 关掉，别漏连接。"""
        provider = _provider()

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                pass

            def iter_lines(self, decode_unicode=False):
                yield b'data: {"choices":[{"delta":{"content":"ok"}}]}'
                yield b'data: [DONE]'

            def close(self):
                pass

        class _OkSession(_FakeSession):
            def post(self, url, **kwargs):
                self.posted.set()
                return _Resp()

        fake_session.instances = []
        import requests as _requests
        original = _requests.Session
        _requests.Session = _OkSession
        try:
            out = provider.stream_chat(
                [{"role": "user", "content": "hi"}],
                on_delta=lambda p, k: None, cancel=CancelToken(),
            )
        finally:
            _requests.Session = original
        assert out["content"] == "ok"
        assert fake_session.instances[0].closed.is_set(), "Session 没关"


class TestNonStreamCancel:
    """非流式路径也一样（睡眠整理等地方走它）。"""

    def test_cancel_during_post(self, fake_session):
        provider = _provider()
        token = CancelToken()
        result = {}

        def _run():
            try:
                provider.chat([{"role": "user", "content": "hi"}], cancel=token)
                result["ok"] = True
            except CancelledError:
                result["cancelled"] = True
            except Exception as exc:  # noqa: BLE001
                result["error"] = repr(exc)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        deadline = time.time() + 5
        while time.time() < deadline and not fake_session.instances:
            time.sleep(0.01)
        assert fake_session.instances
        assert fake_session.instances[0].posted.wait(5)

        token.cancel("user")
        thread.join(timeout=10)
        assert not thread.is_alive(), "cancel 之后请求没被打断"
        assert result.get("cancelled"), result


class TestResponsesProtocolCancel:
    """responses 协议路径也要能被打断。"""

    def test_cancel_during_connect(self, fake_session):
        provider = _provider()
        provider.protocol = "responses"
        token = CancelToken()
        result = {}

        def _run():
            try:
                provider.stream_chat(
                    [{"role": "user", "content": "hi"}],
                    on_delta=lambda p, k: None, cancel=token,
                )
                result["ok"] = True
            except CancelledError:
                result["cancelled"] = True
            except Exception as exc:  # noqa: BLE001
                result["error"] = repr(exc)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        deadline = time.time() + 5
        while time.time() < deadline and not fake_session.instances:
            time.sleep(0.01)
        assert fake_session.instances
        assert fake_session.instances[0].posted.wait(5)

        token.cancel("user")
        thread.join(timeout=10)
        assert not thread.is_alive(), "cancel 之后请求没被打断"
        assert result.get("cancelled"), result
