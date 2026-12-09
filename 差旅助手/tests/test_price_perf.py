# -*- coding: utf-8 -*-
"""票价合并性能与缓存联动。"""
from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from skills import TicketSkill, TrainItem, TripQuery  # noqa: E402


class _PriceClient:
    def __init__(self, rows):
        self.rows = rows
        self.price_calls = 0

    def query_ticket_price(self, from_station=None, to_station=None, date=None):
        self.price_calls += 1
        return {"data": self.rows}


def _price_rows(n: int):
    return [
        {
            "train_code": f"G{i}",
            "from_station": "上海虹桥",
            "to_station": "杭州东",
            "start_time": "08:00",
            "prices": {"二等座": "87.0", "一等座": "140.0"},
        }
        for i in range(n)
    ]


def test_attach_prices_343_rows_under_100ms():
    rows = _price_rows(358)
    trains = [
        TrainItem(
            train_code=f"G{i}", from_station="上海虹桥", to_station="杭州东",
            start_time="08:00", arrive_time="09:00", duration="01:00",
        )
        for i in range(343)
    ]
    skill = TicketSkill(_PriceClient(rows))
    t0 = time.perf_counter()
    skill._attach_prices(trains, TripQuery(origin="上海", destination="杭州", depart_date="2026-12-10"))
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert elapsed_ms < 100, f"_attach_prices 耗时 {elapsed_ms:.1f} ms"
    assert trains[0].price == "87.0"
    assert trains[-1].price == "87.0"


class _CountingClient:
    def __init__(self):
        self.ticket_calls = 0
        self.price_calls = 0

    def query_tickets(self, from_station=None, to_station=None, date=None):
        self.ticket_calls += 1
        return {"data": [{
            "train_no": "G8888", "from_station": from_station, "to_station": to_station,
            "start_time": "08:00", "arrive_time": "09:00", "duration": "01:00",
            "seats": {"second_class": "有", "first_class": "无", "no_seat": "无"},
        }]}

    def query_ticket_price(self, from_station=None, to_station=None, date=None):
        self.price_calls += 1
        return {"data": [{
            "train_code": "G8888", "from_station": from_station, "to_station": to_station,
            "start_time": "08:00", "prices": {"二等座": "88.0"},
        }]}


def test_cache_hit_skips_price_fetch():
    client = _CountingClient()
    skill = TicketSkill(client)
    origin, dest = f"上海{uuid.uuid4().hex[:4]}", f"杭州{uuid.uuid4().hex[:4]}"
    q = lambda: TripQuery(origin=origin, destination=dest, depart_date="2026-12-15")

    first = skill.search(q())
    second = skill.search(q())

    assert client.ticket_calls == 1
    assert client.price_calls == 1, "缓存命中不应再拉一次票价"
    assert first[0].price == "88.0"
    assert second[0].price == "88.0"
    assert skill.last_price_source == "12306-mcp"
