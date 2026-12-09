# -*- coding: utf-8 -*-
"""从真实 12306 查询结果生成快照文件（不手写、不由模型生成）。

用法：
    python tools/capture_snapshot.py --date 2026-12-06 \
        --routes "上海:杭州,南京:长沙,深圳:长沙"

产物：snapshots/{出发}_{到达}_{乘车日}.json
字段：from_station / to_station / train_date / captured_at / source / trains[]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from skills import Mcp12306HttpClient, TicketSkill, TripQuery  # noqa: E402

OUT_DIR = Path(os.getenv("SNAPSHOT_DIR") or (PROJECT / "snapshots"))


def parse_routes(text: str):
    out = []
    for item in (text or "").split(","):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            raise SystemExit(f"线路格式应为 出发:到达，收到：{item}")
        a, b = item.split(":", 1)
        out.append((a.strip(), b.strip()))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7, help="从今天起连续抓多少天（滚动窗口）")
    ap.add_argument("--start-offset", type=int, default=0, help="从今天往后第几天开始，默认 0=今天")
    ap.add_argument("--routes", default="上海:杭州,南京:长沙,深圳:长沙")
    ap.add_argument("--date", default=None, help="只抓单日（调试用），给了就忽略 --days")
    args = ap.parse_args()

    OUT_DIR.mkdir(exist_ok=True)
    client = Mcp12306HttpClient()
    if not client.enabled():
        print("MCP 未配置，无法抓取", file=sys.stderr)
        return 2

    routes = parse_routes(args.routes)
    today = datetime.now().date()
    if args.date:
        dates = [args.date]
    else:
        dates = [(today + timedelta(days=args.start_offset + i)).isoformat() for i in range(args.days)]

    captured_at = datetime.now().astimezone().isoformat(timespec="seconds")
    ok = failed = 0
    for date in dates:
        for origin, dest in routes:
            skill = TicketSkill(client)
            trains = skill.search(TripQuery(origin=origin, destination=dest, depart_date=date))
            if not trains or skill.last_source != "12306-mcp":
                print(f"[skip] {origin}->{dest} {date}: 未拿到真实数据（{skill.last_source}）")
                failed += 1
                continue
            payload = {
                "from_station": origin,
                "to_station": dest,
                "train_date": date,
                "captured_at": captured_at,
                "source": "12306-mcp",
                "trains": [t.model_dump() for t in trains],
            }
            path = OUT_DIR / f"{origin}_{dest}_{date}.json"
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[ok] {origin}->{dest} {date}: {len(trains)} 趟 -> {path.name}")
            ok += 1
            time.sleep(0.3)  # 对上游保持克制，避免触发限流

    print(f"完成：{ok} 条成功 / {failed} 条跳过，窗口 {dates[0]} ~ {dates[-1]}，captured_at={captured_at}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
