"""PC 端停止按钮的真实延迟：点下去到 UI 恢复。

用户反馈：「因为 HTTP 轮询 所以永远等不到停止请求」。
这句话有两种可能，这里都测：
  A. /api/stop 这个 HTTP 请求**发不出去**（被前面的请求堵住）
  B. 请求发出去了，但**响应迟迟不来**

做法：
  1. 起真实 main.py（HTTP 服务在 18765）
  2. 起一轮真聊天（卡住的假 provider 不行 —— 真实 main 用真 provider，
     所以这里改成直接打 /api/chat 然后立刻打 /api/stop，测 HTTP 层延迟）
  3. 同时开一个 /api/events 轮询，模拟前端

关键指标：
  - /api/stop 的 HTTP 往返耗时
  - 轮询是否把 /api/stop 堵住
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

API = "http://127.0.0.1:18765"


def get(path, timeout=15):
    req = urllib.request.Request(API + path)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def post(path, payload, timeout=15):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(API + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    # 模拟前端的轮询：一直拉 /api/events
    stop_poll = threading.Event()
    poll_stats = {"n": 0, "max": 0.0, "sum": 0.0, "err": 0}

    def _poll():
        while not stop_poll.is_set():
            t0 = time.time()
            try:
                get("/api/events", timeout=10)
                dt = time.time() - t0
                poll_stats["n"] += 1
                poll_stats["sum"] += dt
                poll_stats["max"] = max(poll_stats["max"], dt)
            except Exception:
                poll_stats["err"] += 1
            time.sleep(0.25)

    threading.Thread(target=_poll, daemon=True).start()
    time.sleep(1.0)
    print("轮询已启动")

    print("\n[1] 先测一个普通 GET（/api/version）")
    t0 = time.time()
    get("/api/version")
    print("    /api/version 往返 %.3fs" % (time.time() - t0))

    print("\n[2] 测 /api/stop（没有正在跑的一轮时）")
    t0 = time.time()
    try:
        res = post("/api/stop", {"by": "local"})
        print("    /api/stop 往返 %.3fs -> %s" % (time.time() - t0, res))
    except Exception as exc:
        print("    /api/stop 失败 %.3fs: %r" % (time.time() - t0, exc))

    print("\n[3] 连续打 20 次 /api/stop（看会不会被堵）")
    times = []
    for i in range(20):
        t0 = time.time()
        try:
            post("/api/stop", {"by": "local"})
        except Exception as exc:
            print("    第 %d 次失败: %r" % (i, exc))
        times.append(time.time() - t0)
    times.sort()
    print("    中位 %.3fs  最慢 %.3fs  最快 %.3fs" % (
        times[len(times) // 2], times[-1], times[0]))

    print("\n[4] 轮询统计：%d 次请求，均 %.3fs，最慢 %.3fs，错误 %d 次" % (
        poll_stats["n"], poll_stats["sum"] / max(1, poll_stats["n"]),
        poll_stats["max"], poll_stats["err"]))

    stop_poll.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
