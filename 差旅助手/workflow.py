from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Optional, TypedDict

from langgraph.graph import END, StateGraph

from plan_builder import assemble_plan
from skills import (
    AnalyzeSkill,
    IntentAgent,
    LlmSkill,
    SessionState,
    TrainItem,
    TripQuery,
    build_amap_url,
    normalize_preference,
    parse_depart_date,
    parse_destination_only,
    parse_intent_kind,
    parse_route,
)

logger = logging.getLogger(__name__)


class WorkflowState(TypedDict, total=False):
    message: str
    history: List[Dict[str, str]]
    context: Dict[str, Any]
    intent: Dict[str, Any]
    trip: TripQuery
    trains: List[TrainItem]
    classic_train: Dict[str, Any]
    nearby_hotels: List[Dict[str, Any]]
    nearby_foods: List[Dict[str, Any]]
    nearby_attractions: List[Dict[str, Any]]
    plan: Dict[str, Any]
    assistant_text: str
    need_clarification: bool
    node_timings: List[Dict[str, Any]]
    ticket_source: str
    price_source: str
    poi_source: str
    ticket_date: Optional[str]
    ticket_note: str
    ticket_captured_at: str
    depart_window: Optional[str]
    window_relaxed: bool
    top_trains: List[Dict[str, Any]]
    error: str


# ═══════════════════════════════════════════════════════════════
# EnterpriseTravelWorkflow — LangGraph 9节点编排引擎 (面试核心)
# 架构设计: Agent-Skill-Workflow 三层分离
#   - Agent(决策): 要不要查票? 要不要澄清?
#   - Skill(执行): 怎么查票? 怎么调高德?
#   - Workflow(编排): 先干什么后干什么? 条件分支?
# 状态: WorkflowState(TypedDict) — 所有节点共享, 按key读写
# 可观性: _observe装饰器 — 每个节点独立计时/异常捕获
# ═══════════════════════════════════════════════════════════════
class EnterpriseTravelWorkflow:
    """企业化多Agent编排：每个节点就是一个职责明确的Agent。"""

    def __init__(self, intent_agent: IntentAgent, llm_skill: LlmSkill, planner: Any) -> None:
        self.intent_agent = intent_agent
        self.llm_skill = llm_skill
        self.planner = planner
        self.graph = self._build_graph()

    def run(self, message: str, session_state: SessionState) -> Dict[str, Any]:
        initial_state: WorkflowState = {
            "message": message,
            "history": session_state.history,
            "context": {
                "origin": session_state.origin,
                "destination": session_state.destination,
                "depart_date": session_state.depart_date,
                "people_count": session_state.people_count,
                "preference": session_state.preference,
                "intent": session_state.intent,
            },
        }
        return self.graph.invoke(initial_state)

    # ═══════════════════════════════════════════════════════════════
    # _build_graph() — 9节点+条件边构建 (面试重点)
    # 节点职责: intent→slot_fill→(条件分支)→trip_build→ticket→ranking→poi→plan_assemble→response
    # 条件边: slot_fill后判断need_clarification → clarify(信息不足)/go_plan(继续规划)
    # 未来扩展: add_node + add_edge即可, 不改现有代码
    # ═══════════════════════════════════════════════════════════════
    def _build_graph(self):
        graph = StateGraph(WorkflowState)

        # 9个Agent节点 — 一个节点一个职责
        graph.add_node("intent_agent", self._intent_agent_observed)
        graph.add_node("slot_fill_agent", self._slot_fill_agent_observed)
        graph.add_node("clarify_agent", self._clarify_agent_observed)
        graph.add_node("trip_build_agent", self._trip_build_agent_observed)
        graph.add_node("ticket_agent", self._ticket_agent_observed)
        graph.add_node("ranking_agent", self._ranking_agent_observed)
        graph.add_node("poi_agent", self._poi_agent_observed)
        graph.add_node("plan_assemble_agent", self._plan_assemble_agent_observed)
        graph.add_node("response_agent", self._response_agent_observed)

        graph.set_entry_point("intent_agent")
        graph.add_edge("intent_agent", "slot_fill_agent")
        # 条件边 — 最关键的设计: 根据槽位完整性决定分流
        graph.add_conditional_edges(
            "slot_fill_agent",
            self._route_after_slot_fill,
            {"clarify": "clarify_agent", "go_plan": "trip_build_agent"},
        )
        graph.add_edge("trip_build_agent", "ticket_agent")
        graph.add_edge("ticket_agent", "ranking_agent")
        graph.add_edge("ranking_agent", "poi_agent")
        graph.add_edge("poi_agent", "plan_assemble_agent")
        graph.add_edge("plan_assemble_agent", "response_agent")
        graph.add_edge("response_agent", END)
        graph.add_edge("clarify_agent", END)

        return graph.compile()

    # ═══════════════════════════════════════════════════════
    # _observe() — 节点可观性包装器 (面试亮点)
    # 每个节点独立计时 + try/catch, 单节点失败不影响整体状态传递
    # 日志: agent_node_ok + elapsed_ms, 方便排查性能瓶颈
    # ═══════════════════════════════════════════════════════
    def _observe(self, node_name: str, handler, state: WorkflowState) -> WorkflowState:
        start = time.perf_counter()
        elapsed_ms = 0.0
        try:
            out = handler(state)
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.info("agent_node_ok node=%s elapsed_ms=%s", node_name, elapsed_ms)
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.exception("agent_node_error node=%s elapsed_ms=%s", node_name, elapsed_ms)
            state["error"] = f"{node_name}_failed:{exc}"
            out = state
        before = out.get("node_timings") or []
        out["node_timings"] = list(before) + [{"node": node_name, "elapsed_ms": elapsed_ms}]
        return out

    def _intent_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("intent_agent", self._intent_agent_node, state)

    def _slot_fill_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("slot_fill_agent", self._slot_fill_agent_node, state)

    def _clarify_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("clarify_agent", self._clarify_agent_node, state)

    def _trip_build_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("trip_build_agent", self._trip_build_agent_node, state)

    def _ticket_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("ticket_agent", self._ticket_agent_node, state)

    def _ranking_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("ranking_agent", self._ranking_agent_node, state)

    def _poi_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("poi_agent", self._poi_agent_node, state)

    def _plan_assemble_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("plan_assemble_agent", self._plan_assemble_agent_node, state)

    def _response_agent_observed(self, state: WorkflowState) -> WorkflowState:
        return self._observe("response_agent", self._response_agent_node, state)

    def _intent_agent_node(self, state: WorkflowState) -> WorkflowState:
        try:
            state["intent"] = self.intent_agent.extract(state["message"])
        except Exception as exc:
            logger.exception("intent_agent failed")
            state["error"] = f"intent_agent_failed:{exc}"
            state["intent"] = {}
        return state

    # ═══════════════════════════════════════════════════════
    # _slot_fill_agent_node() — 槽位填充 (多轮对话核心)
    # 优先级: 新提取intent > 原文正则 > 旧context (用户最新表达最准确)
    # 缺哪个槽就问哪个槽: 出发地/目的地 必填; 查票类还要出发日期; 规划类日期可空
    # 解析不到就是空 —— 不再用"最后两个中文词"硬凑一个城市出来
    # ═══════════════════════════════════════════════════════
    def _slot_fill_agent_node(self, state: WorkflowState) -> WorkflowState:
        intent = state.get("intent", {})
        context = state.get("context", {})
        message = state.get("message", "")

        route = parse_route(message)
        origin = intent.get("origin") or route.get("origin") or context.get("origin")
        destination = (
            intent.get("destination")
            or route.get("destination")
            or parse_destination_only(message).get("destination")
            or context.get("destination")
        )

        depart_date = intent.get("depart_date") or parse_depart_date(message) or context.get("depart_date")
        # 偏好只认 fast/cheap/comfy; 大模型回中文("便宜")或回别的词都能收敛回来
        preference = (
            normalize_preference(intent.get("preference"))
            or normalize_preference(context.get("preference"))
            or "fast"
        )
        # 本轮没说出意图时, 沿用会话里上一次的意图(多轮补槽不改变意图)
        intent_kind = intent.get("intent") or parse_intent_kind(message) or context.get("intent") or "query_ticket"

        depart_window = (
            AnalyzeSkill.parse_depart_window(message)
            or context.get("depart_window")
        )

        people_count = context.get("people_count", 1)
        if intent.get("people_count"):
            try:
                people_count = int(intent.get("people_count"))
            except Exception:
                logger.warning("invalid people_count: %s", intent.get("people_count"))

        missing: List[str] = []
        if not origin:
            missing.append("origin")
        if not destination:
            missing.append("destination")
        if intent_kind == "query_ticket" and not depart_date:
            missing.append("depart_date")

        state["context"] = {
            "origin": origin,
            "destination": destination,
            "depart_date": depart_date,
            "people_count": people_count,
            "preference": preference,
            "intent": intent_kind,
            "depart_window": depart_window,
            "missing_slots": missing,
        }
        state["need_clarification"] = bool(missing)
        return state

    @staticmethod
    def _route_after_slot_fill(state: WorkflowState) -> str:
        return "clarify" if state.get("need_clarification") else "go_plan"

    def _trip_build_agent_node(self, state: WorkflowState) -> WorkflowState:
        context = state.get("context", {})
        state["trip"] = TripQuery(
            origin=str(context.get("origin")),
            destination=str(context.get("destination")),
            depart_date=context.get("depart_date"),
            people_count=int(context.get("people_count") or 1),
            preference=str(context.get("preference") or "fast"),
            depart_window=context.get("depart_window"),
        )
        return state

    def _ticket_agent_node(self, state: WorkflowState) -> WorkflowState:
        trip = state["trip"]
        state["trains"] = self.planner.ticket.search(trip)
        # 数据来源随结果一起往下传: 12306-mcp = 真实车次, unavailable = 服务不可用且没有伪造
        state["ticket_source"] = getattr(self.planner.ticket, "last_source", "unavailable")
        state["price_source"] = getattr(self.planner.ticket, "last_price_source", "unavailable")
        state["ticket_date"] = getattr(self.planner.ticket, "last_date", None)
        state["ticket_note"] = getattr(self.planner.ticket, "last_note", "")
        snap = getattr(self.planner.ticket, "last_snapshot", None) or {}
        state["ticket_captured_at"] = str(snap.get("captured_at", ""))[:10]
        return state

    def _ranking_agent_node(self, state: WorkflowState) -> WorkflowState:
        trip = state["trip"]
        trains = state.get("trains", [])
        ordered, relaxed, details = self.planner.analyze.rank(
            trains, trip.preference, trip.depart_window, trip.origin, trip.destination
        )
        state["trains"] = ordered
        state["classic_train"] = ordered[0].model_dump() if ordered else {}
        state["window_relaxed"] = relaxed
        state["depart_window"] = trip.depart_window
        state["top_trains"] = [
            {**t.model_dump(), **details.get(id(t), {})}
            for t in ordered[:5]
        ]
        return state

    def _poi_agent_node(self, state: WorkflowState) -> WorkflowState:
        trip = state["trip"]
        city = trip.destination
        state["nearby_hotels"] = [self._with_link(x.model_dump(), city) for x in self.planner.map.hotels(city)[:3]]
        state["nearby_foods"] = [self._with_link(x.model_dump(), city) for x in self.planner.map.foods(city)[:3]]
        state["nearby_attractions"] = [self._with_link(x.model_dump(), city) for x in self.planner.map.attractions(city)[:3]]
        state["poi_source"] = getattr(self.planner.map, "last_source", "unavailable")
        return state

    def _plan_assemble_agent_node(self, state: WorkflowState) -> WorkflowState:
        trip = state["trip"]
        trains = state.get("trains", [])
        used_date = trip.depart_date or "自动获取当天"
        ticket_source = state.get("ticket_source", "unavailable")
        poi_source = state.get("poi_source", "unavailable")
        ticket_note = state.get("ticket_note") or ""
        captured_at = state.get("ticket_captured_at") or ""
        state["plan"] = assemble_plan(
            origin=trip.origin,
            destination=trip.destination,
            used_date=used_date,
            trains=trains,
            classic_train=state.get("classic_train"),
            hotels=state.get("nearby_hotels", []),
            foods=state.get("nearby_foods", []),
            attractions=state.get("nearby_attractions", []),
            ticket_source=ticket_source,
            price_source=state.get("price_source", "unavailable"),
            poi_source=poi_source,
            ticket_note=ticket_note,
            captured_at=captured_at,
            cache_cached_at=getattr(self.planner.ticket, "last_cached_at", "") or "",
            ticket_date=state.get("ticket_date"),
            top_trains=state.get("top_trains") or [],
            depart_window=state.get("depart_window"),
            window_relaxed=bool(state.get("window_relaxed")),
            llm_enabled=self.llm_skill.enabled(),
        )
        return state

    def _response_agent_node(self, state: WorkflowState) -> WorkflowState:
        state["assistant_text"] = self.llm_skill.summarize(
            state.get("message", ""),
            state.get("plan", {}),
            state.get("history", []),
        )
        return state

    @staticmethod
    def _clarify_agent_node(state: WorkflowState) -> WorkflowState:
        context = state.get("context") or {}
        missing = context.get("missing_slots") or ["origin", "destination"]
        labels = {"origin": "出发地", "destination": "目的地", "depart_date": "出发日期"}
        need = "、".join(labels.get(m, m) for m in missing)
        known = []
        if context.get("origin"):
            known.append(f"出发地 {context['origin']}")
        if context.get("destination"):
            known.append(f"目的地 {context['destination']}")
        if context.get("depart_date"):
            known.append(f"日期 {context['depart_date']}")
        prefix = f"已识别{'、'.join(known)}，" if known else ""
        state["assistant_text"] = f"{prefix}还需要你补充：{need}。例如：从南京到北京，明天出发。"
        return state

    @staticmethod
    def _with_link(item: Dict[str, Any], city: str) -> Dict[str, Any]:
        item["amap_url"] = build_amap_url(item.get("name", ""), city)
        return item

    @staticmethod
    def _clean_place_name(name: str) -> str:
        """保留给外部调用方; 内部已统一走 skills._clean_place。"""
        name = re.sub(r"^(从|由)", "", name)
        name = re.sub(r"(的高铁票|高铁票|高铁|火车票|车票|机票|动车)$", "", name)
        return name.strip().replace("市", "")
