# -*- coding: utf-8 -*-
"""MCP 进程懒启动 + 空闲回收（Skill 驱动）。

解决的问题：MCP 服务如果全靠「开着别关」，工具一多就会常驻一堆进程；
如果全都塞进 context，工具定义又会把上下文吃光。这里把两件事拆开——

  Skill 注册表（skill_registry）：只常驻 name + description，正文按需读盘；
  McpProcessManager（本文件）：进程按需拉起，空闲超过 idle_ttl 就回收。

口径（面试要说准）：
  cold_start_ms = 从 spawn 到 /health 200
  首个业务请求另计 —— 端口通了不代表能查票。
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from skill_registry import Skill, SkillRegistry

logger = logging.getLogger(__name__)

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))


@dataclass
class _Running:
    proc: subprocess.Popen
    skill: Skill
    started_at: float
    cold_start_ms: float
    last_used: float
    pid: int


class McpProcessManager:
    """一个 Skill 对应一个可懒启动的进程；同一进程被多次调用复用。"""

    def __init__(
        self,
        registry: Optional[SkillRegistry] = None,
        default_ttl: float = 600.0,
        python_exe: Optional[str] = None,
    ) -> None:
        self.registry = registry or SkillRegistry()
        self.default_ttl = default_ttl
        self.python_exe = (
            python_exe
            or os.getenv("MCP_SERVER_PYTHON")
            or sys.executable
        )
        self._running: Dict[str, _Running] = {}
        self._lock = threading.RLock()
        self._reaper: Optional[threading.Thread] = None
        self._stop = threading.Event()
        # 统计口径: 供 /metrics 或探针读取
        self.stats: Dict[str, Any] = {"cold_starts": 0, "reclaims": 0, "reuses": 0}

    # ── 健康检查 ───────────────────────────────────────────────
    @staticmethod
    def _healthy(url: str, timeout: float = 1.0) -> bool:
        if not url:
            return False
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return resp.status == 200
        except Exception:
            return False

    def is_up(self, name: str) -> bool:
        skill = self.registry.get(name)
        return bool(skill and self._healthy(skill.health_url))

    # ── 懒启动 ─────────────────────────────────────────────────
    def ensure_ready(self, name: str, timeout: float = 30.0) -> Dict[str, Any]:
        """确保 Skill 对应的 MCP 可用；已经活着就直接复用。

        返回 {"ok", "started", "cold_start_ms", "reused"}，调用方据此打点。
        """
        skill = self.registry.get(name)
        if skill is None:
            return {"ok": False, "started": False, "error": "skill_not_found", "reused": False}

        # in_process 的 Skill（如高德 HTTP API）不需要进程
        if skill.mode == "in_process":
            return {"ok": True, "started": False, "cold_start_ms": 0.0, "reused": True}

        with self._lock:
            run = self._running.get(name)
            # 本地进程还活着就复用, 不再 ping 健康检查 —— 热路径上每多一次 HTTP 都是纯开销
            if run and run.proc.poll() is None:
                run.last_used = time.time()
                self.stats["reuses"] += 1
                return {"ok": True, "started": False, "cold_start_ms": 0.0, "reused": True}

            # 进程不存在 / 已退出 / 活着但健康检查不过 —— 起一个新的
            if run:
                self._kill(name)
            # 端口上可能已经有别人起的服务（例如手动开的），先复用
            if self._healthy(skill.health_url):
                self.stats["reuses"] += 1
                return {"ok": True, "started": False, "cold_start_ms": 0.0, "reused": True}

            t0 = time.perf_counter()
            try:
                proc = self._spawn(skill)
            except Exception as exc:
                logger.warning("mcp_spawn_failed skill=%s err=%s", name, exc)
                return {"ok": False, "started": False, "error": str(exc), "reused": False}

            ready = self._wait_health(skill.health_url, timeout, proc)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            if not ready:
                logger.warning("mcp_start_timeout skill=%s elapsed_ms=%s", name, elapsed_ms)
                try:
                    proc.kill()
                except Exception:
                    pass
                return {"ok": False, "started": True, "cold_start_ms": elapsed_ms,
                        "error": "health_timeout", "reused": False}

            self._running[name] = _Running(
                proc=proc, skill=skill, started_at=time.time(),
                cold_start_ms=elapsed_ms, last_used=time.time(), pid=proc.pid,
            )
            self.stats["cold_starts"] += 1
            logger.info("mcp_cold_start skill=%s cold_start_ms=%s pid=%s", name, elapsed_ms, proc.pid)
            return {"ok": True, "started": True, "cold_start_ms": elapsed_ms, "reused": False}

    def _spawn(self, skill: Skill) -> subprocess.Popen:
        cmd = [str(x).replace("{python}", self.python_exe) for x in (skill.meta.get("launch_cmd") or [])]
        if not cmd:
            raise RuntimeError("launch_cmd_missing")
        cwd = skill.meta.get("launch_cwd") or PROJECT_DIR
        if not os.path.isabs(cwd):
            cwd = os.path.join(PROJECT_DIR, cwd)
        env = {**os.environ}
        env.update({str(k): str(v) for k, v in (skill.meta.get("launch_env") or {}).items()})
        return subprocess.Popen(
            cmd, cwd=cwd, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    @staticmethod
    def _wait_health(url: str, timeout: float, proc: Optional[subprocess.Popen] = None) -> bool:
        """等 /health 200。子进程提前退出(依赖缺失/端口占用)就立刻失败, 别干等满 timeout。"""
        start = time.perf_counter()
        while time.perf_counter() - start < timeout:
            if proc is not None and proc.poll() is not None:
                logger.warning("mcp_process_exited_early returncode=%s", proc.returncode)
                return False
            try:
                with urllib.request.urlopen(url, timeout=1) as resp:
                    if resp.status == 200:
                        return True
            except Exception:
                pass
            time.sleep(0.05)
        return False

    # ── 回收 ───────────────────────────────────────────────────
    def touch(self, name: str) -> None:
        with self._lock:
            run = self._running.get(name)
            if run:
                run.last_used = time.time()

    def _kill(self, name: str) -> None:
        run = self._running.pop(name, None)
        if not run:
            return
        try:
            if run.proc.poll() is None:
                run.proc.terminate()
                try:
                    run.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    run.proc.kill()
                    run.proc.wait(timeout=5)
        except Exception:
            logger.warning("mcp_kill_failed skill=%s pid=%s", name, run.pid)

    def reap_idle(self, now: Optional[float] = None) -> List[str]:
        """回收空闲超过 idle_ttl 的进程，返回被回收的 Skill 名。"""
        now = now or time.time()
        reclaimed: List[str] = []
        with self._lock:
            for name, run in list(self._running.items()):
                ttl = run.skill.idle_ttl or self.default_ttl
                if ttl <= 0:
                    continue
                if now - run.last_used >= ttl:
                    logger.info("mcp_idle_reclaim skill=%s idle_s=%.1f", name, now - run.last_used)
                    self._kill(name)
                    self.stats["reclaims"] += 1
                    reclaimed.append(name)
        return reclaimed

    def start_reaper(self, interval: float = 5.0) -> None:
        if self._reaper and self._reaper.is_alive():
            return
        self._stop.clear()

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.reap_idle()
                except Exception:
                    logger.exception("reaper_error")

        self._reaper = threading.Thread(target=loop, name="mcp-reaper", daemon=True)
        self._reaper.start()

    def shutdown(self) -> None:
        self._stop.set()
        with self._lock:
            for name in list(self._running):
                self._kill(name)

    # ── 观测 ───────────────────────────────────────────────────
    def process_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._running.values() if r.proc.poll() is None)

    def status(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {
                    "skill": name,
                    "pid": run.pid,
                    "alive": run.proc.poll() is None,
                    "cold_start_ms": run.cold_start_ms,
                    "idle_s": round(time.time() - run.last_used, 1),
                }
                for name, run in self._running.items()
            ]
