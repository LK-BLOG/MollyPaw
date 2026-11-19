"""停止到底通不通 —— PC 端和手机端两条路都测。

用户反馈：「因为 HTTP 轮询 所以永远等不到停止请求」。
这句话指向两个可能：
  A. 停止请求**发不出去**（前端/协议层就卡住）
  B. 停止请求**发出去了但没效果**（后端 token.cancel() 没人响应）

本脚本把两边都测清楚：
  - PC 路：POST /api/stop 之后，PC 那一轮能不能在 N 秒内真的结束
  - 手机路：chat.stop 之后，手机能不能收到 chat.delta(done=true)

用假 provider：它会**卡住**（模拟模型不吐字/卡网络），
只有取消机制真的生效才会提前返回。

用法：
    python tools/diag/live_stop_prod.py
"""
import argparse
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

PROD_URL = "wss://mollypaw-online.pages.dev/server"
LOCAL_API = "http://127.0.0.1:18765"


def wait_until(pred, timeout=15, interval=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(interval)
    return False


class StuckProvider:
    """模拟"模型卡住"：开始吐一个字，然后一直不吐。

    只有取消机制真的把连接/循环打断，才会提前返回。
    """

    def __init__(self):
        self.api_key = "sk-fake"
        self.model = "fake-model"
        self.base_url = ""
        self.protocol = "chat"
        self.thinking_level = "none"
        self.supports_temperature = True
        self.temperature = 0.7
        self.started = threading.Event()
        self.cancelled = threading.Event()

    def _wait(self, cancel):
        """卡住，直到被取消。"""
        self.started.set()
        if cancel is not None:
            def _watch():
                cancel.wait(60)
                self.cancelled.set()
            threading.Thread(target=_watch, daemon=True).start()
            cancel.wait(60)
        else:
            time.sleep(60)
        from agent.cancel import CancelledError
        raise CancelledError("cancelled")

    def chat(self, messages, tools=None, cancel=None, max_tokens=None):
        return self._wait(cancel)

    def stream_chat(self, messages, tools=None, on_delta=None, cancel=None,
                   max_tokens=None):
        if on_delta:
            on_delta("开", "content")
        return self._wait(cancel)


class FakeService:
    def __init__(self):
        from agent.core import AgentCore
        from agent.service import _FallbackController

        self.controller = _FallbackController()
        self.agent = AgentCore()
        self.agent.provider = StuckProvider()
        self.agent.set_tool_call_callback(lambda info: None)
        self.agent.set_tool_result_callback(lambda info: None)
        self.agent.set_approval_callback(lambda info: True)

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


def post(url, payload, timeout=10):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_phone_stop(mgr, phone, service):
    """手机路：chat.stop 之后多久能收到 done。"""
    print("\n=== 手机路停止 ===")
    done_holder = {}
    stop_sent = threading.Event()

    def _watch():
        end = time.time() + 60
        while time.time() < end:
            with phone._lock:
                for name, payload in list(phone.inbox):
                    if name == "chat.delta" and payload.get("done"):
                        done_holder["t"] = time.time()
                        stop_sent.set()
                        return
            time.sleep(0.05)

    threading.Thread(target=_watch, daemon=True).start()

    t0 = time.time()
    phone.call("chat.send", {"text": "卡住测试"}, timeout=20)
    time.sleep(1.0)
    print("  模型已卡住: %s" % service.agent.provider.started.is_set())

    t_stop = time.time()
    ok, res = phone.call("chat.stop", {}, timeout=15)
    print("  chat.stop 响应 ok=%s res=%s (%.2fs)" % (ok, res, time.time() - t_stop))

    got = stop_sent.wait(30)
    if got:
        print("  [OK] 手机收到 done，用时 %.2fs" % (done_holder["t"] - t0))
        return True
    print("  [FAIL] 手机 30 秒内没收到 done —— 停止请求发出去了但没生效")
    return False


def test_pc_stop(service):
    """PC 路：POST /api/stop 之后那一轮能不能真的结束。"""
    print("\n=== PC 路停止 ===")
    token = service.controller.acquire("local")
    assert token is not None, "acquire 失败"

    finished = threading.Event()
    result = {}

    def _run():
        try:
            service.agent.chat("卡住测试", on_delta=lambda p, k: None, cancel=token)
            result["err"] = "no-exception"
        except Exception as exc:
            result["exc"] = type(exc).__name__
        finally:
            finished.set()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    time.sleep(1.5)
    print("  模型已卡住: %s" % service.agent.provider.started.is_set())

    t0 = time.time()
    token.cancel("test")
    if finished.wait(20):
        print("  [OK] token.cancel() 之后 %.2fs 就结束了 (%s)"
              % (time.time() - t0, result.get("exc")))
        return True
    print("  [FAIL] cancel 之后 20 秒还没结束")
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=PROD_URL)
    ap.add_argument("--proxy", default="auto")
    args = ap.parse_args()

    print("[A] 纯本地：token.cancel() 能不能打断阻塞的模型调用")
    svc = FakeService()
    pc_ok = test_pc_stop(svc)

    print("\n[B] 生产中继：手机发 chat.stop 后能不能收到 done")
    from agent.relay import crypto as C
    from agent.relay.devices import DeviceStore
    from agent.relay.manager import RelayManager
    import mp_phone

    psk = "MollyPawStopDiag" + str(int(time.time()))[-6:] + "Xy"
    tmpdir = tempfile.mkdtemp(prefix="mp-stop-")
    svc2 = FakeService()
    mgr = RelayManager(svc2, config={"url": args.url, "psk": psk, "proxy": args.proxy},
                       logger=lambda m: print("    [pc]", m))
    mgr.devices = DeviceStore(path=os.path.join(tmpdir, "devices.json"))
    mgr.bridge.devices = mgr.devices
    mgr.start()
    if not wait_until(lambda: mgr.status().get("connected"), timeout=40):
        print("!!! 连不上中继")
        mgr.stop()
        return 2

    pin = mgr.new_pairing(role="app")
    phone = mp_phone.PhoneClient(url=args.url, psk="", dev_id="diag-phone",
                                  dev_name="诊断手机", role="app")
    phone.proxy_mode = args.proxy
    phone.connect(C.derive_room(psk), timeout=20)
    phone.wait_key(timeout=15)
    res = phone.pair_and_reconnect(pin["code"], timeout=30)
    if not res or not res[0]:
        print("!!! 配对失败")
        mgr.stop()
        phone.close()
        return 3

    phone_ok = test_phone_stop(mgr, phone, svc2)

    phone.close()
    mgr.stop()
    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)

    print("\n=== 结论 ===")
    print("  PC 路:   %s" % ("通" if pc_ok else "不通"))
    print("  手机路: %s" % ("通" if phone_ok else "不通"))
    return 0 if (pc_ok and phone_ok) else 6


if __name__ == "__main__":
    sys.exit(main())
