"""跨端联调的服务端 —— 等 Android 的真实 Kotlin 代码来连。

为什么需要这个（血泪）：
  之前的诊断 tools/diag/live_chat_prod.py 用 **Python 模拟手机**，
  走的是和 PC 端同一份 Python 加密代码。它只证明了
  「Python 跟 Python 能通」—— 两边一起写错了也自洽。
  用户反馈「实际上手机端什么都没发给电脑」，而 Python 侧一切正常，
  说明问题在 **Kotlin 实现与 Python 实现对不上**。

所以必须让**真的 Kotlin 代码**来连**真的 Python 服务端**。

本脚本：
  1. 起真实 RelayManager（PC 端，接生产中继）
  2. 生成配对码
  3. 把 room / 配对码 / PSK 写进 cross_end.env，供 Kotlin 探针读
  4. 等探针跑完，把探针的输出和 PC 端日志对照

用法：
    python tools/diag/cross_end_server.py            # 起服务端，等探针
    python tools/diag/cross_end_server.py --auto     # 自动跑 Kotlin 探针

配合：
    cd D:\\MollyPaw-Android
    gradle :app:testDebugUnitTest --tests '*CrossEndProbe*'
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

PROD_URL = "wss://mollypaw-online.pages.dev/server"
ANDROID_DIR = r"D:\MollyPaw-Android"


def wait_until(pred, timeout=20, interval=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(interval)
    return False


class FakeProvider:
    """假 provider：回一句固定的话，不打真模型。"""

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
        return {"content": "收到，这是 PC 端的回复。", "usage": {}}

    def stream_chat(self, messages, tools=None, on_delta=None, cancel=None,
                   max_tokens=None):
        self.calls += 1
        if on_delta:
            on_delta("收到，", "content")
            on_delta("这是 PC 端的回复。", "content")
        return {"content": "收到，这是 PC 端的回复。", "usage": {}}


class FakeService:
    def __init__(self):
        from agent.core import AgentCore
        from agent.service import _FallbackController

        self.controller = _FallbackController()
        self.agent = AgentCore()
        self.agent.provider = FakeProvider()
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


def run_probe(env, timeout=300):
    """跑 Kotlin 探针。"""
    gradle = r"D:\小A记\work\tools\gradle-8.9\bin\gradle.bat"
    cmd = [gradle, ":app:testDebugUnitTest", "--tests", "*CrossEndProbe*",
           "--offline", "-i"]
    print("[probe] %s" % " ".join(cmd))
    proc = subprocess.Popen(
        cmd, cwd=ANDROID_DIR, env={**os.environ, **env},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        print("[probe] 超时")
    # 只打跟探针有关的行
    for line in out.splitlines():
        if any(k in line for k in ("[1]", "[2]", "[3]", "[4]", "[5]", "[6]",
                                   "[7]", "[8]", "[9]", "[OK]", "[FAIL]",
                                   "CrossEndProbe", "pair", "chat.send",
                                   "room=", "会话密钥", "PSK")):
            print("  " + line.rstrip())
    return proc.returncode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=PROD_URL)
    ap.add_argument("--proxy", default="auto")
    ap.add_argument("--auto", action="store_true", help="自动跑 Kotlin 探针")
    args = ap.parse_args()

    from agent.relay import crypto as C
    from agent.relay.devices import DeviceStore
    from agent.relay.manager import RelayManager

    psk = "MollyPawCross" + str(int(time.time()))[-6:] + "Xy"
    tmpdir = tempfile.mkdtemp(prefix="mp-cross-")
    svc = FakeService()

    mgr = RelayManager(
        svc, config={"url": args.url, "psk": psk, "proxy": args.proxy},
        logger=lambda m: print("    [pc]", m),
    )
    mgr.devices = DeviceStore(path=os.path.join(tmpdir, "devices.json"))
    mgr.bridge.devices = mgr.devices

    print("[1] PC 连中继")
    mgr.start()
    if not wait_until(lambda: mgr.status().get("connected"), timeout=40):
        print("!!! 连不上中继:", json.dumps(mgr.status(), ensure_ascii=False))
        mgr.stop()
        return 2
    room = mgr.room()
    print("    connected, room=%s" % room)

    print("[2] 生成配对码")
    pin = mgr.new_pairing(role="app")
    if not pin.get("ok"):
        print("!!! 配对码生成失败:", pin)
        mgr.stop()
        return 3
    code = pin["code"]
    print("    code=%s" % code)

    env = {
        "MOLLYPAW_RELAY_URL": args.url,
        "MOLLYPAW_ROOM": room,
        "MOLLYPAW_PAIR_CODE": code,
        "MOLLYPAW_PSK": psk,
        "MOLLYPAW_PROXY": "127.0.0.1:7897",
    }
    env_file = os.path.join(tmpdir, "cross_end.env")
    with open(env_file, "w", encoding="utf-8") as f:
        for k, v in env.items():
            f.write("%s=%s\n" % (k, v))
    print("    环境变量写到 %s" % env_file)

    rc = 0
    if args.auto:
        print("\n[3] 跑 Kotlin 探针（Android 的真实加密代码）")
        rc = run_probe(env)
        print("\n[probe] 退出码 %s" % rc)
    else:
        print("\n[3] 等探针来连…")
        print("    另开一个终端：")
        print("      cd %s" % ANDROID_DIR)
        print("      $env:MOLLYPAW_RELAY_URL='%s'" % args.url)
        print("      $env:MOLLYPAW_ROOM='%s'" % room)
        print("      $env:MOLLYPAW_PAIR_CODE='%s'" % code)
        print("      $env:MOLLYPAW_PSK='%s'" % psk)
        print("      gradle :app:testDebugUnitTest --tests '*CrossEndProbe*' --offline -i")
        deadline = time.time() + 300
        while time.time() < deadline:
            time.sleep(1)

    mgr.stop()
    import shutil
    shutil.rmtree(tmpdir, ignore_errors=True)
    return rc


if __name__ == "__main__":
    sys.exit(main())
