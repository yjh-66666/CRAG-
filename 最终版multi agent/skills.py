"""multi agent 项目的 Skills 层。

该文件聚合了：
1. 会话管理（SessionSkill，支持内存 + Redis）
2. 12306 MCP HTTP 调用（Mcp12306HttpClient）
3. 票务查询（TicketSkill）
4. POI 检索（MapSkill）
5. 规则打分（AnalyzeSkill）
6. 大模型封装（LlmSkill）
7. 意图抽取（IntentAgent）

详细说明请参考同目录 `SKILLS_GUIDE.md`。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

from settings import settings

try:
    import redis  # type: ignore[import-not-found]
except Exception:  # pragma: no cover
    redis = None


logger = logging.getLogger(__name__)
# 历史命名, MapSkill 里在用; 与 logger 指向同一个 logger, 保留以免改动既有调用点
logger_map = logger


class TripQuery(BaseModel):
    origin: str
    destination: str
    depart_date: Optional[str] = None
    people_count: int = 1
    preference: str = "fast"


class TrainItem(BaseModel):
    train_code: str
    from_station: str = ""
    to_station: str = ""
    start_time: str
    arrive_time: str
    duration: str
    # price / *_price 全部来自官方票价接口; "-" 表示没取到, 不是 0 元
    price: str = "-"
    second_class_price: str = "-"
    first_class_price: str = "-"
    business_class_price: str = "-"
    # 余票状态: 有 / 无 / 具体张数
    second_class: str = "-"
    first_class: str = "-"
    score: float = 0.0


class PoiItem(BaseModel):
    name: str
    address: str = ""
    category: str = ""
    amap_url: str = ""


class SessionState(BaseModel):
    origin: Optional[str] = None
    destination: Optional[str] = None
    depart_date: Optional[str] = None
    intent: Optional[str] = None
    people_count: int = 1
    preference: str = "fast"
    history: List[Dict[str, str]] = Field(default_factory=list)


# ═══════════════════════════════════════════════════════════════
# SessionSkill — 会话状态管理 (双写策略)
# 内存dict + Redis可选双写: 快速读写 + 持久化
# Redis连接失败静默降级到纯内存, 不影响服务可用性
# ═══════════════════════════════════════════════════════════════
class SessionSkill:
    def __init__(self) -> None:
        self._store: Dict[str, SessionState] = {}
        self.redis_url = settings.redis_url
        self.redis_prefix = settings.redis_prefix
        self._redis_client = self._build_redis_client()

    def _build_redis_client(self) -> Optional[Any]:
        if not self.redis_url or redis is None:
            return None
        try:
            return redis.from_url(self.redis_url, decode_responses=True)
        except Exception:
            return None

    def _redis_enabled(self) -> bool:
        return self._redis_client is not None

    def _redis_key(self, sid: str) -> str:
        return f"{self.redis_prefix}{sid}"

    def _redis_get(self, sid: str) -> Optional[SessionState]:
        if not self._redis_enabled():
            return None
        try:
            raw = self._redis_client.get(self._redis_key(sid))
            if isinstance(raw, str) and raw:
                return SessionState.model_validate_json(raw)
        except Exception:
            return None
        return None

    def _redis_set(self, sid: str, state: SessionState) -> None:
        if not self._redis_enabled():
            return
        try:
            self._redis_client.set(self._redis_key(sid), state.model_dump_json())
        except Exception:
            return

    def save(self, session_id: str, state: SessionState) -> None:
        self._store[session_id] = state
        self._redis_set(session_id, state)

    def get_or_create(self, session_id: Optional[str]) -> Tuple[str, SessionState]:
        sid = session_id or f"session-{uuid.uuid4().hex[:10]}"

        if sid in self._store:
            return sid, self._store[sid]

        remote_state = self._redis_get(sid)
        if remote_state is not None:
            self._store[sid] = remote_state
            return sid, remote_state

        state = SessionState()
        self._store[sid] = state
        self._redis_set(sid, state)
        return sid, state

    def get_or_create_by_conversation(self, conversation_id: str) -> SessionState:
        if conversation_id in self._store:
            return self._store[conversation_id]
        remote_state = self._redis_get(conversation_id)
        if remote_state is not None:
            self._store[conversation_id] = remote_state
            return remote_state
        state = SessionState()
        self._store[conversation_id] = state
        self._redis_set(conversation_id, state)
        return state


# ═══════════════════════════════════════════════════════════════
# Mcp12306HttpClient — MCP协议客户端 (面试亮点)
# 协议: JSON-RPC 2.0 over HTTP POST
# 兼容: 同时尝试{base_url}和{base_url}/call两个路径
# 解析: 多层fallback data→items→result→rows→content[].json
# 字段: 兼容驼峰(trainCode)和下划线(train_code)
# ═══════════════════════════════════════════════════════════════
class Mcp12306HttpClient:
    """12306 MCP 客户端 —— 说 MCP Streamable HTTP 的 JSON-RPC 2.0。

    服务端约定（见 mcp-server-12306/src/mcp_12306/server.py）:
      POST /mcp  {"jsonrpc":"2.0","id":1,"method":"initialize",...}  → 响应头带 mcp-session-id
      POST /mcp  {"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"query-tickets",...}}
    工具名是连字符（query-tickets / get-current-time），票务参数叫 train_date。
    """

    # 熔断窗口: 连不上就先歇 30s, 别让每个请求都去撞一次连接超时
    DOWN_COOLDOWN_SECONDS = 30.0
    CONNECT_TIMEOUT_SECONDS = 1.5
    MCP_PROTOCOL_VERSION = "2025-03-26"

    # 内部方法名 → 服务端工具名
    TOOL_ALIASES = {
        "query_tickets": "query-tickets",
        "query_ticket_price": "query-ticket-price",
        "get_current_time": "get-current-time",
    }

    def __init__(self, base_url: Optional[str] = None, ensure_hook=None) -> None:
        self.base_url = (base_url or os.getenv("MCP_12306_HTTP_URL", "")).rstrip("/")
        self._down_until = 0.0
        self._session_id: Optional[str] = None
        self._rpc_id = 0
        # 懒启动钩子: 调用前确保 MCP 进程在跑(由 McpProcessManager 提供), 不传就是原来"假设常驻"的行为
        self._ensure_hook = ensure_hook

    def enabled(self) -> bool:
        return bool(self.base_url)

    def _rpc(self, method: str, params: Dict[str, Any], timeout: httpx.Timeout) -> Dict[str, Any]:
        self._rpc_id += 1
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["mcp-session-id"] = self._session_id
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(
                self.base_url,
                json={"jsonrpc": "2.0", "id": self._rpc_id, "method": method, "params": params},
                headers=headers,
            )
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def _ensure_session(self, timeout: httpx.Timeout) -> bool:
        if self._session_id:
            return True
        data = self._rpc(
            "initialize",
            {
                "protocolVersion": self.MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "travel-planner-multi-agent", "version": "2.1.0"},
            },
            timeout,
        )
        return bool(data.get("result")) or bool(self._session_id)

    def _call(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        if not self.enabled():
            return {}
        # 先用 Skill 驱动的进程管理器确保服务在跑(冷启动), 冷启动成功后解除熔断
        if self._ensure_hook is not None:
            try:
                info = self._ensure_hook() or {}
                if info.get("started") and info.get("ok"):
                    self._down_until = 0.0
                    self._session_id = None
            except Exception:
                logger.warning("mcp_ensure_hook_failed")
        if time.time() < self._down_until:
            return {}
        timeout = httpx.Timeout(20.0, connect=self.CONNECT_TIMEOUT_SECONDS)
        try:
            if not self._ensure_session(timeout):
                self._down_until = time.time() + self.DOWN_COOLDOWN_SECONDS
                return {}
            return self._rpc(
                "tools/call",
                {"name": self.TOOL_ALIASES.get(tool_name, tool_name), "arguments": arguments},
                timeout,
            )
        except Exception:
            # 任何一次握手/调用失败都进入冷却期, 后续请求直接走降级
            self._down_until = time.time() + self.DOWN_COOLDOWN_SECONDS
            return {}

    def query_tickets(self, from_station: str, to_station: str, date: Optional[str] = None) -> Dict[str, Any]:
        if not date:
            date = self.get_current_date()
        return self._call(
            "query_tickets",
            {"from_station": from_station, "to_station": to_station, "train_date": date},
        )

    def query_ticket_price(self, from_station: str, to_station: str, date: Optional[str] = None) -> Dict[str, Any]:
        """官方票价查询 —— 一次调用返回该区间全部车次各席别价格(不是逐车次查)。"""
        if not date:
            date = self.get_current_date()
        return self._call(
            "query_ticket_price",
            {"from_station": from_station, "to_station": to_station, "train_date": date},
        )

    def get_current_date(self) -> str:
        data = self._call("get_current_time", {})
        if isinstance(data, dict):
            for key in ("date", "current_date", "today", "now_date"):
                val = data.get(key)
                if isinstance(val, str) and len(val) >= 10:
                    return val[:10]
            if isinstance(data.get("content"), list):
                for c in data["content"]:
                    if isinstance(c, dict):
                        txt = c.get("text") or ""
                        if isinstance(txt, str):
                            m = re.search(r"(\d{4}-\d{2}-\d{2})", txt)
                            if m:
                                return m.group(1)
        return datetime.now().strftime("%Y-%m-%d")

    def health_ping(self) -> bool:
        if not self.enabled():
            return False
        health_url = self.base_url.replace("/mcp", "/health") if self.base_url.endswith("/mcp") else f"{self.base_url}/health"
        try:
            with httpx.Client(timeout=8.0) as client:
                resp = client.get(health_url)
                return resp.status_code < 400
        except Exception:
            return False


# ═══════════════════════════════════════════════════════════════
# TicketSkill — 票务检索 (只认真实数据, 不再伪造)
# 数据来源: 12306 MCP 官方余票/时刻 + 官方票价接口
# 服务不可用时: 返回空列表并标记 data_source=unavailable ——
#   宁可没有车次, 也不返回 G1549/G1779/G1481 这类假车次
# ═══════════════════════════════════════════════════════════════
class TicketSkill:
    # 12306 预售期: 含今天在内 15 天(实测 2026-11-15 最远只见 11-29)
    SALE_WINDOW_DAYS = 15

    def __init__(self, mcp_client: Optional[Any] = None) -> None:
        self.mcp_client = mcp_client
        self.last_source = "unavailable"
        self.last_price_source = "unavailable"
        self.last_date: Optional[str] = None
        self.last_note = ""

    def search(self, q: TripQuery) -> List[TrainItem]:
        self.last_source = "unavailable"
        self.last_price_source = "unavailable"
        self.last_date = q.depart_date or None
        self.last_note = ""
        if self.mcp_client is None:
            return []

        auto_date = not q.depart_date
        if auto_date:
            self.last_date = self.mcp_client.get_current_date()

        parsed = self._query(q, self.last_date)

        # 没给日期时默认查今天, 但傍晚之后今天的车基本都开走了 —— 自动改查明天
        if not parsed and auto_date:
            tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
            parsed = self._query(q, tomorrow)
            if parsed:
                self.last_date = tomorrow
                q.depart_date = tomorrow
                self.last_note = f"今天已无可售车次，已按明天（{tomorrow}）查询。"

        if not parsed:
            self.last_note = self.last_note or self._empty_note(self.last_date)
            return []

        self.last_source = "12306-mcp"
        self._attach_prices(parsed, q)
        return parsed

    def _query(self, q: TripQuery, date: Optional[str]) -> List[TrainItem]:
        try:
            raw = self.mcp_client.query_tickets(
                from_station=q.origin, to_station=q.destination, date=date
            )
        except Exception:
            return []
        return self._parse_ticket_response(raw)

    def _empty_note(self, date: Optional[str]) -> str:
        """空结果要说清楚是"没放票"还是"没车", 而不是让用户以为系统坏了。"""
        if not date:
            return "未查询到车次。"
        try:
            target = datetime.strptime(date, "%Y-%m-%d").date()
        except Exception:
            return f"{date} 未查询到车次。"
        today = datetime.now().date()
        latest = today + timedelta(days=self.SALE_WINDOW_DAYS - 1)
        if target > latest:
            return (
                f"{date} 尚未放票：12306 预售期为 {self.SALE_WINDOW_DAYS} 天，"
                f"目前最远只能查到 {latest.isoformat()}。"
            )
        if target < today:
            return f"{date} 已过期，请查询今天及以后的日期。"
        return f"{date} 该区间暂无可售车次。"

    def _attach_prices(self, trains: List[TrainItem], q: TripQuery) -> None:
        """把官方票价并进车次: 一次 query-ticket-price 就能拿到该区间全部车次价格。"""
        # 票价接口偶发失败(12306 侧限流/超时)会静默丢掉整批价格, 所以重试一次并留日志
        raw = None
        for attempt in range(2):
            try:
                raw = self.mcp_client.query_ticket_price(
                    from_station=q.origin, to_station=q.destination, date=q.depart_date
                )
                break
            except Exception as exc:
                logger.warning(
                    "price_attach_failed attempt=%s route=%s->%s date=%s err=%s",
                    attempt + 1, q.origin, q.destination, q.depart_date, exc,
                )
        if raw is None:
            return
        rows = self._unwrap_rows(raw)
        if not rows:
            logger.warning(
                "price_rows_empty route=%s->%s date=%s", q.origin, q.destination, q.depart_date
            )
            return

        price_by_code: Dict[str, Dict[str, str]] = {}
        price_by_trip: Dict[Tuple[str, str, str], Dict[str, str]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            prices = row.get("prices")
            if not isinstance(prices, dict) or not prices:
                continue
            clean = {str(k): str(v) for k, v in prices.items()}
            code = row.get("train_code") or row.get("train_no") or ""
            if code:
                price_by_code[str(code)] = clean
            # 同车次号可能对应多个站对(如"上海→杭州"含虹桥/南/松江三个站),
            # 只用车次号匹配会拿错票价, 所以再按"出发站|到达站|发车时刻"存一份更精确的键
            trip_key = (
                str(row.get("from_station") or ""),
                str(row.get("to_station") or ""),
                str(row.get("start_time") or ""),
            )
            if all(trip_key):
                price_by_trip[trip_key] = clean

        if not price_by_code and not price_by_trip:
            return

        matched = 0
        for train in trains:
            prices = price_by_trip.get((train.from_station, train.to_station, train.start_time))
            if not prices:
                prices = price_by_code.get(train.train_code)
            if not prices:
                continue
            matched += 1
            second = prices.get("二等座") or prices.get("二等")
            first = prices.get("一等座") or prices.get("一等")
            business = prices.get("商务座") or prices.get("商务")
            if second:
                train.second_class_price = second
            if first:
                train.first_class_price = first
            if business:
                train.business_class_price = business
            # 展示价取最低可查价: 动车/高铁按 二等->一等->商务;
            # 普速(Z/K/T)没有座席分级, 票价挂在"硬座/软座/无座"上, 一并接住, 否则会误显示成"无票价"
            base_price = (
                second
                or prices.get("硬座")
                or prices.get("软座")
                or prices.get("无座")
            )
            train.price = base_price or first or business or "-"

        # 只有真的匹配上车次才算拿到票价, 否则保持 unavailable(别谎报数据源)
        if matched:
            self.last_price_source = "12306-mcp"

    @staticmethod
    def _unwrap_rows(raw: Dict[str, Any]) -> List[Dict[str, Any]]:
        """从 MCP 响应里掏出车次数组。

        本轮服务端返回: {"result": {"content": [{"type": "text", "text": "{...json...}"}]}}
        老格式(data/items/rows 或 content[].json)也一并兼容, 免得换个服务端就哑了。
        """
        if not isinstance(raw, dict):
            return []

        node: Any = raw.get("result") if isinstance(raw.get("result"), dict) else raw
        if not isinstance(node, dict):
            return []

        for key in ("trains", "data", "items", "rows"):
            value = node.get(key)
            if isinstance(value, list):
                return value

        content = node.get("content") or raw.get("content")
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("json"), dict):
                    for key in ("trains", "data", "items", "rows"):
                        value = item["json"].get(key)
                        if isinstance(value, list):
                            return value
                text = item.get("text")
                if isinstance(text, str):
                    try:
                        payload = json.loads(text)
                    except Exception:
                        continue
                    if isinstance(payload, dict):
                        for key in ("trains", "data", "items", "rows"):
                            value = payload.get(key)
                            if isinstance(value, list):
                                return value
        return []

    def _parse_ticket_response(self, raw: Dict[str, Any]) -> List[TrainItem]:
        rows = self._unwrap_rows(raw)
        out: List[TrainItem] = []
        for row in rows[:25]:
            if not isinstance(row, dict):
                continue
            seats = row.get("seats") if isinstance(row.get("seats"), dict) else {}
            out.append(
                TrainItem(
                    train_code=row.get("train_no") or row.get("trainCode") or row.get("train_code") or row.get("code", ""),
                    from_station=row.get("from_station") or row.get("fromStationName") or "",
                    to_station=row.get("to_station") or row.get("toStationName") or "",
                    start_time=row.get("start_time") or row.get("startTime") or row.get("depart_time", ""),
                    arrive_time=row.get("arrive_time") or row.get("arriveTime") or row.get("arrival_time", ""),
                    duration=row.get("duration") or row.get("cost_time") or "",
                    price=str(row.get("price") or seats.get("second_class_price") or "-"),
                    second_class=row.get("second_class") or seats.get("second_class") or row.get("ze_num", "-"),
                    first_class=row.get("first_class") or seats.get("first_class") or row.get("zy_num", "-"),
                )
            )
        return [x for x in out if x.train_code]


# ═══════════════════════════════════════════════════════════════
# MapSkill — 高德POI检索 (只认真实数据, 不再拼接假POI)
# API: restapi.amap.com/v3/place/text, 三种查询各取top6
# 失败时: 返回空列表并标记 data_source=unavailable ——
#   不再用"城市名+预设POI"拼出"南京橘子洲"这种根本不存在的店
# ═══════════════════════════════════════════════════════════════
class MapSkill:

    def __init__(self, api_key: Optional[str] = None) -> None:
        self.api_key = api_key or os.getenv("AMAP_MAPS_API_KEY") or os.getenv("AMAP_KEY", "")
        self.last_source = "unavailable"

    def enabled(self) -> bool:
        return bool(self.api_key)

    def hotels(self, city: str) -> List[PoiItem]:
        return self._search(city, "酒店", "hotel")

    def foods(self, city: str) -> List[PoiItem]:
        return self._search(city, "美食", "food")

    def attractions(self, city: str) -> List[PoiItem]:
        return self._search(city, "景点", "attraction")

    def _search(self, city: str, keyword: str, category: str) -> List[PoiItem]:
        if not self.enabled():
            return []
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(
                    "https://restapi.amap.com/v3/place/text",
                    params={
                        "key": self.api_key,
                        "city": city,
                        "keywords": keyword,
                        "offset": 6,
                        "page": 1,
                        "extensions": "base",
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, dict) or data.get("status") != "1":
                    logger_map.warning("amap_api_failed city=%s info=%s", city, data.get("info"))
                    return []
                pois = data.get("pois") or []
                out = [
                    PoiItem(
                        name=p.get("name", ""),
                        address=p.get("address", "") if isinstance(p.get("address"), str) else "",
                        category=category,
                    )
                    for p in pois[:6]
                    if p.get("name")
                ]
                if out:
                    self.last_source = "amap-live"
                return out
        except Exception as exc:
            logger_map.warning("amap_request_error city=%s err=%s", city, exc)
            return []


# ═══════════════════════════════════════════════════════════════
# AnalyzeSkill — 车次偏好打分 (面试看点)
# 基础分: 100 - duration_minutes*0.08 (3h=85分, 6h=71分, 拉开14分差距)
# cheap: 按真实票价扣分(price*0.02, 767元=-15.3分) | comfy: 有一等座+6分 | 任意有票+4分
# 偏好加分≤基础分20%, 保证速度仍是主要排序因素
# ═══════════════════════════════════════════════════════════════
class AnalyzeSkill:
    @staticmethod
    def score_train(item: TrainItem, preference: str) -> float:
        h, m = item.duration.split(":") if ":" in item.duration else ("6", "0")
        minutes = int(h) * 60 + int(m)
        score = 100 - minutes * 0.08
        if preference == "cheap":
            # 有真实票价就按价格打折(767 元 -> -15.3 分), 没取到票价才退回原有加票分
            try:
                score -= float(item.price) * 0.02
            except (TypeError, ValueError):
                if item.second_class not in ("-", "无"):
                    score += 8
        if preference == "comfy" and item.first_class not in ("-", "无"):
            score += 6
        if item.second_class == "有" or item.first_class == "有":
            score += 4
        return round(score, 2)


# ═══════════════════════════════════════════════════════════════
# LlmSkill — 大模型封装 (OpenAI兼容接口 → DeepSeek)
# enabled(): 检查密钥是否配置 → 决定是否走降级
# summarize(): LLM总结 → 失败则_fallback模板生成
# ═══════════════════════════════════════════════════════════════
class LlmSkill:
    def __init__(self) -> None:
        self.base_url = os.getenv("LLM_BASE_URL", "").rstrip("/")
        self.api_key = os.getenv("LLM_API_KEY", "")
        self.model = os.getenv("LLM_MODEL", "deepseek-chat")

    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key)

    def chat(self, messages: List[Dict[str, str]], temperature: float = 0.3) -> Optional[str]:
        if not self.enabled():
            return None
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=payload,
                )
                resp.raise_for_status()
                return resp.json()["choices"][0]["message"]["content"]
        except Exception:
            return None

    def summarize(self, user_message: str, plan: Dict[str, Any], history: List[Dict[str, str]]) -> str:
        content = self.chat([
            {"role": "system", "content": "按经典班次->全部班次->周边推荐顺序输出中文简洁答复。"},
            {"role": "user", "content": f"消息:{user_message}\n历史:{history[-4:]}\n数据:{plan}"},
        ], temperature=0.3)
        if content:
            return content
        return self._fallback(user_message, plan)

    @staticmethod
    def _fallback(user_message: str, plan: Dict[str, Any]) -> str:
        c = plan.get("classic_train") or {}
        return (
            f"已根据你的需求“{user_message}”完成规划。\n"
            f"经典班次：{c.get('train_code', '暂无')} {c.get('start_time', '')}-{c.get('arrive_time', '')}，历时{c.get('duration', '-')}。\n"
            "下方已附全部班次与周边酒店/美食/景点。"
        )


# ═══════════════════════════════════════════════════════════════
# IntentAgent — 双通道意图识别 (核心创新 — 面试重点)
# 通道1 LLM提取: temperature=0确定性输出, 理解隐含意图/方言/错别字
# 通道2 正则兜底: 不依赖外部服务, 100%可用
# 为什么双通道? LLM可能挂(没配密钥/API故障), 正则保底服务不崩
# ═══════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════
# 槽位解析 — 规则通道与 workflow 共用的唯一实现
# 之前 skills / workflow 各存一份正则, 两份实现会漂移; 现在只留这一份。
# 原则: 解析到什么就给什么, 解析不到给空 —— 绝不拿"最后两个中文词"硬凑城市。
# ═══════════════════════════════════════════════════════════════
_ROUTE_SEP = r"(?:到|至|去|飞往|前往)"
_PLACE_BODY = r"[^\s，。,.!！?？、；;]"
_VERB_PREFIX = re.compile(
    r"^(?:帮我|请问|请|麻烦|我想去|我想|我要去|我要|想要|想|查一下|查询|查|订票|订|预订|规划|安排|看看|看一下|从|由|去)+"
)
_PLACE_SUFFIX = re.compile(r"(?:高铁票|火车票|汽车票|机票|车票|高铁|火车|动车|班次|行程|计划|路线)$")
_PLACE_TAIL = re.compile(
    r"(?:大后天|后天|明天|今天|上午|下午|晚上|早上|周末|下周[一二三四五六日天]?|月底|月初|\d{1,2}月\d{1,2}[日号]|\d{1,2}[日号])$"
)
_TIME_ONLY = {"今天", "明天", "后天", "大后天", "周末", "下周", "这周", "上午", "下午", "晚上", "早上"}


def _clean_place(raw: str) -> str:
    """把正则截出来的片段收敛成城市名: 切掉"的"/"玩三天"这类修饰、去动词前缀、去时间尾巴。"""
    s = re.split(
        r"的|，|。|,|\.|!|！|\?|？|、|\s|玩|旅游|旅行|出差|往返|待|逗留|住"
        r"|[\d一二两三四五六七八九十]{1,3}\s*天|[\d一二两三四五六七八九十]{1,3}\s*日游",
        raw.strip(),
    )[0]
    s = _VERB_PREFIX.sub("", s)
    s = _PLACE_SUFFIX.sub("", s)
    for _ in range(2):
        s = _PLACE_TAIL.sub("", s).strip()
    s = s.replace("市", "")
    return "" if s in _TIME_ONLY else s


def parse_route(text: str) -> Dict[str, str]:
    """解析起终点; 只返回真正解析到的键, 解析不到就是空。"""
    m = re.search(r"从([一-龥]{2,10}?)" + _ROUTE_SEP + r"(" + _PLACE_BODY + r"{2,10})", text)
    if m:
        return {"origin": _clean_place(m.group(1)), "destination": _clean_place(m.group(2))}
    m2 = re.search(r"([一-龥]{2,10}?)(?:到|至)(" + _PLACE_BODY + r"{2,10})", text)
    if m2:
        return {"origin": _clean_place(m2.group(1)), "destination": _clean_place(m2.group(2))}
    m3 = re.search(r"从([一-龥]{2,10}?)(?:出发|启程)", text)
    if m3:
        return {"origin": _clean_place(m3.group(1))}
    return {}


def parse_destination_only(text: str) -> Dict[str, str]:
    """只说了"去X"时, 只给目的地, 不臆造出发地。"""
    m = re.search(r"(?:去|飞往|前往)(" + _PLACE_BODY + r"{2,10})", text)
    if m:
        d = _clean_place(m.group(1))
        if d:
            return {"destination": d}
    return {}


def parse_depart_date(text: str) -> Optional[str]:
    m = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m2 = re.search(r"(\d{1,2})月(\d{1,2})[日号]", text)
    if m2:
        now = datetime.now()
        return f"{now.year:04d}-{int(m2.group(1)):02d}-{int(m2.group(2)):02d}"
    for word, delta in (("大后天", 3), ("后天", 2), ("明天", 1), ("今天", 0)):
        if word in text:
            return (datetime.now() + timedelta(days=delta)).strftime("%Y-%m-%d")
    return None


_TRIP_MARKERS = ("规划", "行程", "攻略", "旅游", "旅行", "玩", "景点", "酒店", "美食", "住宿")


def parse_intent_kind(text: str) -> Optional[str]:
    """只认明确出现的关键词; 认不出来返回 None, 交给上一轮会话或 LLM 决定。"""
    return "query_trip" if any(m in text for m in _TRIP_MARKERS) else None


def parse_people_count(text: str) -> Optional[int]:
    cn_num = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    m = re.search(r"([0-9]{1,2}|[一二两三四五六七八九十])\s*个?人", text)
    if not m:
        return None
    raw = m.group(1)
    return int(raw) if raw.isdigit() else cn_num.get(raw)


def parse_preference(text: str) -> Optional[str]:
    if any(w in text for w in ("便宜", "省钱", "经济", "实惠")):
        return "cheap"
    if any(w in text for w in ("舒适", "舒服", "轻松")):
        return "comfy"
    if any(w in text for w in ("最快", "时间最短", "赶时间", "快一点", "早点到")):
        return "fast"
    return None


_PREFERENCE_ALIASES = {
    "cheap": ("便宜", "省钱", "经济", "实惠", "低价", "价低"),
    "comfy": ("舒适", "舒服", "轻松", "宽敞"),
    "fast": ("最快", "快", "时间短", "赶时间", "速度"),
}


def normalize_preference(value: Any) -> Optional[str]:
    """把大模型返回的任意说法收敛成 fast/cheap/comfy。

    大模型经常直接回中文("便宜")甚至回"美食和景点"，而打分只认三个英文枚举；
    不收敛就会出现"用户要便宜、排序却按速度"的静默错误。
    """
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in _PREFERENCE_ALIASES:
        return text
    for canonical, words in _PREFERENCE_ALIASES.items():
        if text in words or any(w in text for w in words):
            return canonical
    return None


class IntentAgent:

    # 这些说法规则算不准(相对日期/人数/预算), 命中才唤醒 LLM
    _LLM_CUES = ("大后天", "后天", "下周", "这周", "周末", "月底", "月初", "个", "预算")

    def __init__(self, llm: LlmSkill) -> None:
        self.llm = llm

    def extract(self, message: str) -> Dict[str, Any]:
        """规则优先, LLM 兜底: 规则能确定就短路, 省掉一次大模型往返。"""
        by_rules = self._extract_by_rules(message)
        if self._rules_confident(message, by_rules):
            return by_rules
        by_llm = self._extract_by_llm(message)
        if not by_llm:
            return by_rules
        return {
            "origin": by_llm.get("origin") or by_rules.get("origin"),
            "destination": by_llm.get("destination") or by_rules.get("destination"),
            # 日期/人数这类"能算的"以规则为准, 大模型只补规则算不出的相对说法
            "depart_date": by_rules.get("depart_date") or by_llm.get("depart_date"),
            "preference": normalize_preference(by_llm.get("preference")) or by_rules.get("preference"),
            "people_count": by_rules.get("people_count") or by_llm.get("people_count"),
            "intent": by_rules.get("intent") or by_llm.get("intent") or "query_ticket",
        }

    def _rules_confident(self, message: str, by_rules: Dict[str, Any]) -> bool:
        """LLM 不可用, 或规则已经拿到确定信息且没有拿不准的说法 → 不再问 LLM。"""
        if not self.llm.enabled():
            return True
        if any(cue in message for cue in self._LLM_CUES):
            return False
        if by_rules.get("origin") or by_rules.get("destination"):
            return True
        # 多轮里的"只补日期"回复(如"明天"), 规则直接算得准
        return by_rules.get("depart_date") is not None

    def _extract_by_llm(self, message: str) -> Optional[Dict[str, Any]]:
        if not self.llm.enabled():
            return None
        prompt = (
            "请从用户句子中提取出行意图，严格输出JSON，不要任何解释。"
            "字段: origin,destination,depart_date,preference,people_count,intent。"
            "depart_date输出yyyy-MM-dd或null。"
            "intent固定为query_ticket或query_trip。"
        )
        content = self.llm.chat([
            {"role": "system", "content": prompt},
            {"role": "user", "content": message},
        ], temperature=0)
        if not content:
            return None
        try:
            clean = content.strip().removeprefix("```json").removesuffix("```").strip()
            data = json.loads(clean)
            if isinstance(data, dict):
                return {
                    "origin": data.get("origin"),
                    "destination": data.get("destination"),
                    "depart_date": data.get("depart_date"),
                    "preference": normalize_preference(data.get("preference")),
                    "people_count": data.get("people_count"),
                    "intent": data.get("intent") or "query_ticket",
                }
        except Exception:
            return None
        return None

    @staticmethod
    def _extract_by_rules(message: str) -> Dict[str, Any]:
        route = parse_route(message)
        destination = route.get("destination") or parse_destination_only(message).get("destination")
        return {
            "origin": route.get("origin") or None,
            "destination": destination or None,
            "depart_date": parse_depart_date(message),
            "preference": parse_preference(message),
            "people_count": parse_people_count(message),
            "intent": parse_intent_kind(message),
        }


def build_amap_url(name: str, city: str) -> str:
    return f"https://uri.amap.com/search?keyword={quote(f'{city}{name}')}&city={quote(city)}"
