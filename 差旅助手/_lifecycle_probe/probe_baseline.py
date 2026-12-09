# -*- coding: utf-8 -*-
"""基线测量: 12306 MCP 进程「冷启动 / 温启动 / 热调用」三段耗时 + 驻留内存。

口径（写清楚，面试要用）:
  t_spawn   -> 发出启动命令
  t_ready   -> 端口可连接（服务在跑，但还没接过业务请求）
  t_first   -> 第一个真实 query-tickets 成功返回（用户真正拿到车次）
  冷启动    = t_first - t_spawn      （不是 t_ready - t_spawn）
"""
import os
import socket
import subprocess
import sys
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_DIR = os.path.join(PROJECT, "mcp-server-12306")
PY = r"D:\yang\travel_eval_env\Scripts\python.exe"
PORT = 8000
sys.path.insert(0, PROJECT)

from skills import Mcp12306HttpClient, TicketSkill, TripQuery  # noqa: E402

ENV = {**os.environ, "PYTHONPATH": "src", "PYTHONUTF8": "1"}


def port_ready(timeout=90.0):
    """返回从调用时刻到 /health 返回 200 的秒数(端口连上不等于服务可用)。"""
    import urllib.request
    start = time.perf_counter()
    while time.perf_counter() - start < timeout:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % PORT, timeout=1) as r:
                if r.status == 200:
                    return time.perf_counter() - start
        except Exception:
            pass
        time.sleep(0.05)
    return None


def wait_port_free(timeout=30.0):
    start = time.perf_counter()
    while time.perf_counter() - start < timeout:
        s = socket.socket()
        s.settimeout(0.2)
        try:
            s.connect(("127.0.0.1", PORT))
            s.close()
            time.sleep(0.3)
        except OSError:
            return time.perf_counter() - start
    return None


def listening_pid():
    """找到真正在监听 8000 的 PID(启动器与工作进程可能不是同一个)。"""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                             capture_output=True, text=True,
                             encoding="gbk", errors="replace", timeout=10).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(":%d" % PORT) and parts[3] == "LISTENING":
                return int(parts[4])
    except Exception:
        pass
    return None


def rss_mb(pid):
    """Windows 下取进程工作集内存(MB); 取不到返回 None。"""
    if not pid:
        return None
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
            capture_output=True, text=True,
            encoding="gbk", errors="replace", timeout=10,
        ).stdout.strip().splitlines()
        if not out:
            return None
        cols = [c.strip().strip('"') for c in out[0].split('","')]
        mem = cols[-1]  # 形如 "54,400 K"
        if mem.endswith("K"):
            return round(float(mem[:-1].replace(",", "").strip()) / 1024, 1)
    except Exception:
        return None
    return None


def spawn():
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [PY, "-m", "mcp_12306.server"],
        cwd=MCP_DIR, env=ENV,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return proc, t0


def first_query(date=None):
    from datetime import datetime, timedelta
    if date is None:
        # 用「明天」: 当天车次到晚上就开完了, 写死日期过一天就失效
        date = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    ts = TicketSkill(Mcp12306HttpClient(base_url="http://127.0.0.1:%d/mcp" % PORT))
    q = TripQuery(origin="上海", destination="杭州", depart_date=date)
    t = time.perf_counter()
    trains = ts.search(q)
    return time.perf_counter() - t, len(trains), ts.last_source, ts.last_price_source


def run_once(label):
    wait_port_free()
    proc, t0 = spawn()
    t_ready = port_ready()
    if t_ready is None:
        print("%s: 启动失败(端口未就绪)" % label)
        proc.kill()
        return None
    q_ms, n, src, price_src = first_query()
    total = time.perf_counter() - t0
    mem = rss_mb(listening_pid())
    print(
        "%s | 端口就绪 %.2fs | 首个真实查票 %.2fs (n=%d, %s/%s) | 冷启动合计 %.2fs | 驻留 %.0f MB"
        % (label, t_ready, q_ms, n, src, price_src, total, mem or -1)
    )
    return {"label": label, "ready": t_ready, "first_query": q_ms,
            "cold_total": total, "rss_mb": mem, "trains": n, "proc": proc}


def main():
    print("=== 阶段1: 反复启动 (第1次偏『真冷』, 之后是温启动) ===")
    runs = []
    for i in range(1, 4):
        r = run_once("run%d" % i)
        if r:
            runs.append(r)
            r["proc"].kill()
            r["proc"].wait()

    print("\n=== 阶段2: 保持常驻, 连打 3 次(热调用) ===")
    wait_port_free()
    proc, t0 = spawn()
    t_ready = port_ready()
    print("常驻启动: 端口就绪 %.2fs | 驻留 %.0f MB" % (t_ready, rss_mb(listening_pid()) or -1))
    hot = []
    for i in range(1, 4):
        q_s, n, src, _ = first_query()
        hot.append(q_s)
        print("  热调用%d: %.2fs (n=%d, %s)" % (i, q_s, n, src))
    hot_sorted = sorted(hot[1:])  # 第一次含 MCP 握手, 单列
    print("  握手后热调用均值: %.2fs" % (sum(hot_sorted) / len(hot_sorted)))
    print("  常驻内存: %.0f MB" % (rss_mb(listening_pid()) or -1))
    proc.kill()
    proc.wait()

    print("\n=== 汇总 ===")
    if runs:
        stops = [r["cold_total"] for r in runs]
        print("启动合计(秒): " + ", ".join("%.2f" % s for s in stops))
        print("  第1次(近似真冷) %.2fs | 后续温启动均值 %.2fs"
              % (stops[0], sum(stops[1:]) / max(1, len(stops[1:]))))


if __name__ == "__main__":
    main()
