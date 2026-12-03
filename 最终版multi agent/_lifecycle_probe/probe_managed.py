# -*- coding: utf-8 -*-
"""Skill 驱动按需拉起的实测探针。

对照组: probe_baseline.py —— 人工常驻 MCP 时, 冷启动 1.86s / 温启动 1.47s / 热调用 0.67s / 驻留 54–62MB。
本探针: 同一台机器, 改成 McpProcessManager 按需拉起 + 空闲回收, 量四个数:
  1. 冷启动(ensure_ready + 首次查票)
  2. 热调用
  3. 空闲回收后的进程数/内存
  4. 回收后再次冷启动
"""
import os
import socket
import subprocess
import sys
import time

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)

from skill_registry import SkillRegistry          # noqa: E402
from mcp_manager import McpProcessManager         # noqa: E402
from skills import Mcp12306HttpClient, TicketSkill, TripQuery  # noqa: E402

PORT = 8000
MCP_PY = r"D:\yang\travel_eval_env\Scripts\python.exe"
TTL = 6.0  # 探针里把空闲回收压到 6 秒, 免得等 10 分钟


def free_port(timeout=30.0):
    start = time.perf_counter()
    while time.perf_counter() - start < timeout:
        s = socket.socket(); s.settimeout(0.2)
        try:
            s.connect(("127.0.0.1", PORT)); s.close(); time.sleep(0.3)
        except OSError:
            return True
    return False


def listening_pid():
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                             text=True, encoding="gbk", errors="replace", timeout=10).stdout
        for line in out.splitlines():
            p = line.split()
            if len(p) >= 5 and p[1].endswith(":%d" % PORT) and p[3] == "LISTENING":
                return int(p[4])
    except Exception:
        pass
    return None


def rss_mb(pid):
    if not pid:
        return None
    try:
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, encoding="gbk",
                             errors="replace", timeout=10).stdout.strip().splitlines()
        if not out:
            return None
        mem = out[0].split('","')[-1].strip().strip('"')
        if mem.endswith("K"):
            return round(float(mem[:-1].replace(",", "").strip()) / 1024, 1)
    except Exception:
        return None
    return None


def main():
    free_port()
    reg = SkillRegistry()
    for skill in reg._skills.values():
        skill.meta["idle_ttl"] = TTL

    print("=== Skill 注册表(只常驻元数据) ===")
    for item in reg.catalog():
        body = reg.load_body(item["name"])
        print("  %-13s 元数据 %2d 字 | 正文 %3d 字(按需加载) | %s"
              % (item["name"], len(item["description"]), len(body), item["description"][:28]))

    print("\n=== 路由(只读元数据即可决策) ===")
    for q in ["明天从上海到杭州的高铁", "到长沙住哪里比较好", "帮我查一下后天的火车票"]:
        s = reg.select(q)
        print("  %-18s -> %s" % (q, s.name if s else "(未命中)"))

    mgr = McpProcessManager(reg, python_exe=MCP_PY)
    date = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))

    def ask():
        ts = TicketSkill(Mcp12306HttpClient(base_url="http://127.0.0.1:%d/mcp" % PORT,
                                            ensure_hook=lambda: mgr.ensure_ready("train_ticket")))
        t = time.perf_counter()
        trains = ts.search(TripQuery(origin="上海", destination="杭州", depart_date=date))
        return (time.perf_counter() - t) * 1000, len(trains), ts.last_source

    print("\n=== 1) 冷启动: 进程不存在, 第一次查票 ===")
    t0 = time.perf_counter()
    ensure = mgr.ensure_ready("train_ticket")
    cold_ms = (time.perf_counter() - t0) * 1000
    q_ms, n, src = ask()
    print("  ensure_ready 冷启动 %.0f ms (spawn→/health 200) | 首个业务查票 %.0f ms (n=%d, %s)"
          % (cold_ms, q_ms, n, src))
    print("  进程数=%d 驻留=%.0f MB" % (mgr.process_count(), rss_mb(listening_pid()) or -1))

    print("\n=== 2) 热调用(进程已活) ===")
    hot = []
    for i in range(3):
        ms, n, _ = ask()
        hot.append(ms)
        print("  热调用%d: %.0f ms (n=%d)" % (i + 1, ms, n))
    print("  热调用均值 %.0f ms | 进程数=%d" % (sum(hot) / len(hot), mgr.process_count()))

    print("\n=== 3) 空闲回收 (ttl=%.0fs) ===" % TTL)
    time.sleep(TTL + 2)
    reclaimed = mgr.reap_idle()
    after_reclaim_count = mgr.process_count()
    print("  回收: %s | 进程数=%d | 端口监听=%s"
          % (reclaimed or "无", after_reclaim_count, listening_pid() is not None))
    print("  回收后驻留: %.0f MB" % (rss_mb(listening_pid()) or 0))

    print("\n=== 4) 回收后再次冷启动 ===")
    t0 = time.perf_counter()
    info = mgr.ensure_ready("train_ticket")
    cold2 = info.get("cold_start_ms")
    q2, n2, _ = ask()
    print("  再次冷启动 %.0f ms | 首个业务查票 %.0f ms (n=%d)" % (cold2, q2, n2))

    print("\n=== 汇总 ===")
    print("  冷启动(spawn→health) %.0f ms | 冷启动(含首个查票) %.0f ms"
          % (cold_ms, cold_ms + q_ms))
    print("  热调用均值 %.0f ms" % (sum(hot) / len(hot)))
    print("  空闲 %.0fs 回收: 进程 1 → %d（回收后）, 再次调用回到 %d"
          % (TTL, after_reclaim_count, mgr.process_count()))
    print("  统计: %s" % mgr.stats)
    mgr.shutdown()


if __name__ == "__main__":
    main()
