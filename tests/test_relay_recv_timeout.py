"""中继连接不能把"暂时没有下行帧"误判为断线。"""

import threading
from contextlib import nullcontext

import agent.relay.client as client_mod
from agent.relay import crypto as C
from agent.relay.client import RelayLink


class FakeWS:
    def __init__(self):
        self.timeout = None
        self.sent = []
        self.closed = threading.Event()

    def settimeout(self, timeout):
        self.timeout = timeout

    def send(self, text):
        self.sent.append(text)
        return len(text)

    def recv(self):
        self.closed.wait(2.0)
        raise OSError("closed")

    def close(self):
        self.closed.set()


def test_connect_sets_recv_timeout_longer_than_heartbeat(monkeypatch):
    link = RelayLink(
        url="ws://relay.invalid/server",
        room="0" * 32,
        role="pc",
        psk="x" * C.PSK_MIN_LEN,
        dev_id="pc",
    )
    fake = FakeWS()
    monkeypatch.setattr(client_mod, "prefer_ipv4", lambda: nullcontext())
    monkeypatch.setattr(link, "_open_ws", lambda full, timeout: fake)

    try:
        assert link.connect(timeout=1) is True
        assert fake.timeout == C.HEARTBEAT_TIMEOUT + C.HEARTBEAT_SECONDS
        assert fake.timeout > C.HEARTBEAT_SECONDS
    finally:
        link.close("test done")
