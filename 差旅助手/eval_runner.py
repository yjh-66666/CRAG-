"""多智能体差旅规划 —— 离线评测脚本（正确率 + 时延）

用法:
    python eval_runner.py --dataset eval_dataset.v2.jsonl --output eval_report.v2.json

样本格式（JSONL，一行一个）:
    {"sample_id": "...", "tags": ["..."], "endpoint": "/chat_plan",
     "turns": [{"message": "...", "expected": {...}}, ...]}
    {"sample_id": "...", "tags": ["..."], "endpoint": "/plan_trip",
     "request": {...}, "expected": {...}}

expected 支持的断言:
    message_kind       : HTTP 响应里的 message 字段（success / need_clarification）
    must_have_all      : data 必须同时包含的键
    must_have_any      : data 至少包含其中一个键
    context            : data["context"] 里指定的键值必须相等
    context_not_null   : data["context"] 里指定的键必须非空
    data_not_empty     : data 里指定的键必须是非空列表(或非 None 的 dict)——
                         用来区分"返回了真实数据"和"只剩一个空壳 key"

一个样本的所有轮次全过才算通过；同一会话的多轮共用一个 conversation_id。
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import uuid
from datetime import date, timedelta
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List

from fastapi.testclient import TestClient

from main import app


client = TestClient(app)


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                items.append(json.loads(line))
    return items


def contains_all(payload: Any, keys: Iterable[str]) -> bool:
    return isinstance(payload, dict) and all(k in payload for k in keys)


def contains_any(payload: Any, keys: Iterable[str]) -> bool:
    return isinstance(payload, dict) and any(k in payload for k in keys)


def check_expected(data: Dict[str, Any], body: Dict[str, Any], expected: Dict[str, Any]) -> str:
    """返回空串表示通过，否则返回失败原因。"""
    kind = expected.get("message_kind")
    if kind and body.get("message") != kind:
        return f"message_kind: {body.get('message')} != {kind}"

    must_all = expected.get("must_have_all") or []
    if must_all and not contains_all(data, must_all):
        missing = [k for k in must_all if k not in data]
        return f"missing keys: {missing}"

    must_any = expected.get("must_have_any") or []
    if must_any and not contains_any(data, must_any):
        return f"missing any of {must_any}"

    ctx_expect = expected.get("context") or {}
    if ctx_expect:
        ctx = data.get("context") or {}
        for key, want in ctx_expect.items():
            if ctx.get(key) != want:
                return f"context.{key}: {ctx.get(key)!r} != {want!r}"

    ctx_not_null = expected.get("context_not_null") or []
    if ctx_not_null:
        ctx = data.get("context") or {}
        for key in ctx_not_null:
            if not ctx.get(key):
                return f"context.{key} is empty"

    for key in expected.get("data_not_empty") or []:
        value = data.get(key)
        if value is None or (hasattr(value, "__len__") and len(value) == 0):
            return f"data.{key} is empty (no real data returned)"
        if value is False:
            return f"data.{key} is falsy"

    return ""


def post(endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    start = time.perf_counter()
    response = client.post(endpoint, json=payload)
    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)

    out: Dict[str, Any] = {
        "elapsed_ms": elapsed_ms,
        "http_status": response.status_code,
        "passed": False,
        "reason": "",
        "node_timings": [],
    }
    try:
        body = response.json()
    except Exception as exc:
        out["reason"] = f"invalid json: {exc}"
        return out
    if response.status_code != 200:
        out["reason"] = f"http_status={response.status_code} {body.get('detail') or body.get('code')}"
        return out
    if not body.get("success", False):
        out["reason"] = f"api_failed:{body.get('code')}"
        return out

    out["body"] = body
    data = body.get("data") or {}
    out["node_timings"] = data.get("node_timings") or []
    return out


def evaluate_sample(sample: Dict[str, Any]) -> Dict[str, Any]:
    endpoint = sample["endpoint"]
    conversation_id = f"{sample['sample_id']}-{uuid.uuid4().hex[:8]}"
    turns = sample.get("turns")
    if not turns:
        turns = [{"request": sample["request"], "expected": sample.get("expected", {})}]

    turn_results: List[Dict[str, Any]] = []
    for turn in turns:
        payload = dict(turn.get("request") or {})
        payload.setdefault("message", turn.get("message", ""))
        # 评测集支持相对日期占位，避免写死日期过期后整批失败
        _today = date.today()
        _subs = {"{{TODAY}}": _today.isoformat(), "{{TOMORROW}}": (_today + timedelta(days=1)).isoformat()}
        payload = {
            k: (v if not isinstance(v, str) else _subs.get(v, v))
            for k, v in payload.items()
        }
        if endpoint == "/chat_plan":
            payload["conversation_id"] = conversation_id

        result = post(endpoint, payload)
        if "body" in result:
            err = check_expected(result["body"].get("data") or {}, result["body"], turn.get("expected", {}))
            result["passed"] = not err
            result["reason"] = err
            result["message_kind"] = result["body"].get("message")
            result["assistant_text"] = (result["body"].get("data") or {}).get("assistant_text", "")
            result.pop("body", None)
        turn_results.append({"message": payload.get("message"), **result})

    return {
        "sample_id": sample["sample_id"],
        "tags": sample.get("tags", []),
        "endpoint": endpoint,
        "passed": all(t["passed"] for t in turn_results),
        "turns": turn_results,
    }


def pct(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(max(int(round(len(ordered) * p)) - 1, 0), len(ordered) - 1)
    return round(ordered[idx], 2)


def latency_block(values: List[float]) -> Dict[str, float]:
    if not values:
        return {"n": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "n": len(values),
        "mean": round(statistics.mean(values), 2),
        "p50": pct(values, 0.50),
        "p95": pct(values, 0.95),
        "max": round(max(values), 2),
    }


def aggregate(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])

    all_turns = [t for r in results for t in r["turns"]]
    latencies = [t["elapsed_ms"] for t in all_turns]

    by_tag: Dict[str, Dict[str, Any]] = {}
    tag_hits: Dict[str, List[bool]] = defaultdict(list)
    for r in results:
        for tag in r["tags"] or ["untagged"]:
            tag_hits[tag].append(r["passed"])
    for tag, hits in tag_hits.items():
        by_tag[tag] = {
            "total": len(hits),
            "passed": sum(hits),
            "accuracy": round(sum(hits) / len(hits), 4) if hits else 0.0,
        }

    node_cost: Dict[str, List[float]] = defaultdict(list)
    for t in all_turns:
        for item in t.get("node_timings") or []:
            node_cost[item.get("node", "?")].append(float(item.get("elapsed_ms") or 0))
    node_block = {
        name: {
            "calls": len(vals),
            "mean_ms": round(statistics.mean(vals), 2),
            "p95_ms": pct(vals, 0.95),
        }
        for name, vals in sorted(node_cost.items())
    }

    return {
        "total_samples": total,
        "passed_samples": passed,
        "accuracy": round(passed / total, 4) if total else 0.0,
        "total_turns": len(all_turns),
        "turn_accuracy": round(sum(1 for t in all_turns if t["passed"]) / len(all_turns), 4) if all_turns else 0.0,
        "latency_ms": latency_block(latencies),
        "latency_ms_excluding_failures": latency_block([t["elapsed_ms"] for t in all_turns if t["passed"]]),
        "by_tag": by_tag,
        "node_timings": node_block,
        "failure_reasons": dict(Counter(t["reason"] for t in all_turns if t["reason"])),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate the multi-agent travel planner.")
    parser.add_argument("--dataset", type=Path, default=Path(__file__).with_name("eval_dataset.v2.jsonl"))
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("eval_report.v2.json"))
    args = parser.parse_args()

    samples = load_jsonl(args.dataset)
    results = [evaluate_sample(sample) for sample in samples]
    report = {"summary": aggregate(results), "results": results}

    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("\n---- 逐条 ----")
    for r in results:
        marks = " ".join("OK" if t["passed"] else "FAIL" for t in r["turns"])
        print(f"{r['sample_id']:>4}  {'PASS' if r['passed'] else 'FAIL'}  [{marks}]  {r['tags']}")
        for t in r["turns"]:
            if not t["passed"]:
                print(f"      x {t.get('message')!r}: {t['reason']}")


if __name__ == "__main__":
    main()
