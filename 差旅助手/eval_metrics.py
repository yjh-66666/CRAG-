from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import Counter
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
            if not line:
                continue
            items.append(json.loads(line))
    return items


def contains_any(payload: Any, keys: Iterable[str]) -> bool:
    return isinstance(payload, dict) and any(k in payload for k in keys)


def contains_all(payload: Any, keys: Iterable[str]) -> bool:
    return isinstance(payload, dict) and all(k in payload for k in keys)


def evaluate_sample(sample: Dict[str, Any]) -> Dict[str, Any]:
    endpoint = sample["endpoint"]
    request_payload = sample["request"]
    expected = sample.get("expected", {})

    start = time.perf_counter()
    response = client.post(endpoint, json=request_payload) if endpoint.startswith("/") else None
    elapsed_ms = round((time.perf_counter() - start) * 1000, 2)

    result: Dict[str, Any] = {
        "sample_id": sample.get("sample_id"),
        "endpoint": endpoint,
        "elapsed_ms": elapsed_ms,
        "http_status": response.status_code if response else None,
        "passed": False,
        "reason": "",
    }

    if response is None:
        result["reason"] = "invalid endpoint"
        return result

    try:
        body = response.json()
    except Exception as exc:  # pragma: no cover
        result["reason"] = f"invalid json response: {exc}"
        return result

    if response.status_code != 200:
        result["reason"] = f"http_status={response.status_code}"
        return result

    if not body.get("success", False):
        result["reason"] = f"api_failed:{body.get('code')}"
        return result

    data = body.get("data") or {}

    if endpoint == "/chat_plan":
        expected_kind = expected.get("message_kind")
        if expected_kind and body.get("message") != expected_kind:
            result["reason"] = f"message_kind mismatch: {body.get('message')} != {expected_kind}"
            return result
        must_have_any = expected.get("must_have_any", [])
        if must_have_any and not contains_any(data, must_have_any):
            result["reason"] = f"missing any of {must_have_any}"
            return result
        must_have_all = expected.get("must_have_all", [])
        if must_have_all and not contains_all(data, must_have_all):
            result["reason"] = f"missing all of {must_have_all}"
            return result
        result["passed"] = True
        return result

    if endpoint == "/plan_trip":
        if expected.get("status", "success") != "success":
            result["reason"] = "unexpected expected status"
            return result
        must_have_all = expected.get("must_have_all", [])
        if must_have_all and not contains_all(data, must_have_all):
            result["reason"] = f"missing all of {must_have_all}"
            return result
        result["passed"] = True
        return result

    result["reason"] = "unsupported endpoint"
    return result


def aggregate(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    elapsed_values = [r["elapsed_ms"] for r in results if r["elapsed_ms"] is not None]
    reasons = Counter(r["reason"] for r in results if r["reason"])

    p95 = 0.0
    if elapsed_values:
        ordered = sorted(elapsed_values)
        idx = min(max(int(len(ordered) * 0.95) - 1, 0), len(ordered) - 1)
        p95 = round(ordered[idx], 2)

    return {
        "total": total,
        "passed": passed,
        "accuracy": round(passed / total, 4) if total else 0.0,
        "avg_latency_ms": round(statistics.mean(elapsed_values), 2) if elapsed_values else 0.0,
        "p95_latency_ms": p95,
        "reasons": dict(reasons),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate multi-agent travel planner with a JSONL dataset.")
    parser.add_argument("--dataset", type=Path, default=Path(__file__).with_name("eval_dataset.sample.jsonl"))
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("eval_report.json"))
    args = parser.parse_args()

    samples = load_jsonl(args.dataset)
    results = [evaluate_sample(sample) for sample in samples]
    report = {"summary": aggregate(results), "results": results}

    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
