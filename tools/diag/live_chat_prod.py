"""真·能不能聊：手机端发一条消息，看能不能收到回复。

和 live_pair_prod.py 的区别：那一个只验"配对 + server.ping"，
证明**通道**通了；这个验的是 **chat.send → agent → chat.delta → 回复**，
也就是用户真正在意的"能不能聊"。

用假 provider（不打真实模型），但走的是**完全真实**的链路：
RelayManager → 生产中继 → 加解密 → RelayBridge → AgentCore.chat
→ 广播 chat.delta → 手机收到。

用法：
    python tools/diag/live_chat_prod.py
    python tools/diag/live_chat_prod.py --proxy direct
"""
import argparse
import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

PROD_URL = "wss://mollypaw-online.pages.dev/server"


def wait_until(pred, timeout=15, interval=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(interval)
    return False


class FakeProvider:
    """能流式说话、能调工具的假 provider。

    故意让它**调一次工具**，这样能验证：
      - chat.tool_call 事件推不推得到手机
      - 工具结果回来后 agent 能不能继续聊完
    """

    def __init__(self):
        self.api_key = "sk-fake"
        self.model = "fake-model"
        self.base_url = ""
        self.protocol = "chat"
        self.thinking_level = "none"
        self.supports_temperature = True
        self.temperature = 0.7
        self.calls = 0

    def chat(self, messages, tools=None, cancel=None, max_tokens=None):
        self.calls += 1
        if self.calls == 1:
            return {
                "content": "",
                "tool_calls": [{
                    "id": "tc-1",
                    "function": {
                        "name": "list_memories",
                        "arguments": json.dumps({"limit": 3}),
                    },
                }],
                "usage": {},
            }
        return {"content": "收到，这条链路是通的。", "usage": {}}

    def stream_chat(self, messages, tools=None, on_delta=None, cancel=None,
                   max_tokens=None):
        print("    [provider] stream_chat 被调用, messages=%d" % len(messages))
        if on_delta:
            on_delta("收到，", "content")
            on_delta("这条链路是通的。", "content")
        return {"content": "收到，这条链路是通的。", "usage": {}}


class FakeService:
    """RelayManager 需要的服务替身。

    关键点：_m_chat_send 会调 `self.service.with_agent(_work)`，
    所以这里必须提供真的 AgentCore —— 否则"聊天"这一段根本没被验证到。
    """

    def __init__(self, tmpdir):
        from agent.core import AgentCore
        from agent.service import _FallbackController

        self.controller = _FallbackController()
        self.agent = AgentCore()
        self.agent.provider = FakeProvider()
        self.agent.set_tool_call_callback(lambda info: None)
        self.agent.set_tool_result_callback(lambda info: None)
        self.agent.set_approval_callback(lambda info: True)   # 全放行
        self._conv = None

    def with_agent(self, fn):
        return fn(self.agent)

    def current_conversation_id(self):
        return self.agent.conversation_id

    def list_conversations(self):
        return self.agent.list_conversations()

    def new_conversation(self):
        return self.agent.new_conversation()

    def load_conversation(self, conv_id):
        return self.agent.load_conversation(conv_id)

    def delete_conversation(self, conv_id):
        return self.agent.delete_conversation(conv_id)

    def get_config_public(self, redact_connection=False):
        return self.agent.get_config_public(redact_connection=redact_connection)

    def save_config(self, cfg):
        return self.agent.save_config(cfg)

    def status(self):
        return {"pet_state": "idle", "busy": self.controller.busy,
                "conversation_id": self.current_conversation_id()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=PROD_URL)
    ap.add_argument("--proxy", default="auto")
    ap.add_argument("--text", default="在吗？测试一下能不能聊")
    args = ap.parse_args()

    from agent.relay import crypto as C
    from agent.relay.devices import DeviceStore
    from agent.relay.manager import RelayManager
    import mp_phone

    psk = "MollyPawChatDiag" + str(int(time.time()))[-6:] + "Xy"

    tmpdir = tempfile.mkdtemp(prefix="mp-chat-")
    svc = FakeService(tmpdir)

    mgr = RelayManager(
        svc,
        config={"url": args.url, "psk": psk, "proxy": args.proxy},
        logger=lambda m: print("    [pc]", m),
    )
    mgr.devices = DeviceStore(path=os.path.join(tmpdir, "devices.json"))
    mgr.bridge.devices = mgr.devices

    print("[1] PC 连中继")
    mgr.start()
    if not wait_until(lambda: mgr.status().get("connected"), timeout=40):
        print("!!! 连不上中继：", json.dumps(mgr.status(), ensure_ascii=False))
        mgr.stop()
        return 2
    print("    connected, proxy=%r" % mgr.status().get("proxy_active"))

    print("[2] 生成配对码")
    pin = mgr.new_pairing(role="app")
    if not pin.get("ok"):
        print("!!! 配对码生成失败:", pin)
        mgr.stop()
        return 3
    code = pin["code"]

    print("[3] 手机配对")
    phone = mp_phone.PhoneClient(
        url=args.url, psk="", dev_id="diag-phone",
        dev_name="诊断手机", role="app",
    )
    phone.proxy_mode = args.proxy
    room = C.derive_room(psk)
    phone.connect(room, timeout=20)
    if not phone.wait_key(timeout=15):
        print("!!! 手机端握手失败")
        mgr.stop()
        phone.close()
        return 4
    res = phone.pair_and_reconnect(code, timeout=30)
    if not res or not res[0]:
        print("!!! 配对失败:", res)
        mgr.stop()
        phone.close()
        return 5
    print("    配对成功 role=%s" % res[1].get("role"))

    print("[4] 手机发消息，等回复")
    tool_calls = []
    t0 = time.time()
    ok, text = phone.chat(
        args.text, stream=False, timeout=90,
        on_delta=lambda p: tool_calls.append(p)
        if p.get("name") == "chat.tool_call" else None,
    )
    print("    耗时 %.1fs" % (time.time() - t0))
    print("    ok=%s  reply=%r" % (ok, text))
    print("    收到工具事件: %d 个 %s"
          % (len(tool_calls), [t.get("name") for t in tool_calls]))
    print("    provider 实际被调用 %d 次" % svc.agent.provider.calls)

    phone.close()
    mgr.stop()
    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)

    if ok and text.strip():
        print("[done] 能聊 ✓")
        return 0
    print("[done] 不能聊 ✗ —— 这就是用户说的那个问题")
    return 6


if __name__ == "__main__":
    sys.exit(main())
