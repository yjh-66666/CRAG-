#!/usr/bin/env python3
# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

"""Join answer correctness to reflection decisions, offline.

The two existing scripts each answer half the question and neither crosses the halves:

  * `evaluation.py` scores saved result CSVs against a gold directory, but says nothing about
    what the reflection station did;
  * `reflection_metrics.py` describes reflection behaviour in detail, but explicitly leaves
    correctness to `evaluation.py`.

Without that join you cannot tell the two failure modes apart:
a run that was already right and was left alone, and a run that was wrong and was judged
SUCCESS anyway. The second one is the expensive kind - it ships silently. This script exists
to count them, and to make a before/after comparison of a reflection change a single command.

Correctness is decided by running the task's FINAL SQL from the trajectory against the task
database and comparing the rows to the gold SQL's rows - not by reading a saved CSV. That
keeps the measurement independent of whether the output node ran, which matters because a
failed node truncates the workflow before anything is written to `save/`.

Like `reflection_metrics.py` it imports nothing from the `dataengineer` package, so it runs
without an install. Only `pyyaml` and stdlib. Usage:

    python reflection_accuracy_check.py \
        --save-dir ~/.dataengineer/trajectory/california_schools/20261015_190643 \
        --save-dir ~/.dataengineer/trajectory/california_schools/20261015_190934 \
        --gold-csv ~/.dataengineer/benchmark/california_schools/california_schools.csv \
        --db       ~/.dataengineer/benchmark/california_schools/california_schools.sqlite \
        --label "before"
"""

import argparse
import csv
import glob
import json
import locale
import os
import sqlite3
import sys
from collections import Counter

import yaml

# Mirrored from StrategyType (schemas/node_models.py) and DEFAULT_REFLECTION_NODES
# (configuration/agent_config.py). Duplicated on purpose - see the module docstring.
RERUN_STRATEGIES = {"SCHEMA_LINKING", "DOC_SEARCH", "SIMPLE_REGENERATE", "REASONING"}
NO_ACTION_STRATEGIES = {"SUCCESS", "COLUMN_EXPLORATION", "UNKNOWN"}

# Written into `reflection_explanation` by column_sampler._render_findings when the
# deterministic literal check found a mismatch. Its presence is the only trace the override
# leaves in the trajectory, so the "did it ever fire" metric reads it back from there.
VALUE_CHECK_MARKER = "DETERMINISTIC VALUE CHECK"

# Float tolerance for result comparison, mirroring evaluation.py's compare_pandas_table.
FLOAT_TOLERANCE = 1e-6
FLOAT_DECIMALS = 6


# --------------------------------------------------------------------------- trajectory I/O


def _read_text(path):
    """Trajectories are written without an explicit encoding: UTF-8 on Linux, the local
    codepage on Windows. Decode defensively rather than assuming either."""
    with open(path, "rb") as fh:
        raw = fh.read()
    for encoding in ("utf-8", locale.getpreferredencoding(False), "latin-1"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def load_workflow(path):
    try:
        doc = yaml.safe_load(_read_text(path))
    except yaml.YAMLError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("workflow"), dict):
        return None
    return doc["workflow"]


def discover_trajectories(save_dir):
    """[(task_id, path)] for one run directory, newest file per task_id."""
    newest = {}
    for path in glob.glob(os.path.join(save_dir, "**", "*.yaml"), recursive=True):
        stem = os.path.splitext(os.path.basename(path))[0]
        task_id, _, tail = stem.rpartition("_")
        try:
            stamp = float(tail)
        except ValueError:
            task_id, stamp = stem, 0.0
        if task_id not in newest or stamp > newest[task_id][0]:
            newest[task_id] = (stamp, path)
    return sorted((task_id, path) for task_id, (_, path) in newest.items())


def sql_contexts(workflow):
    context = workflow.get("context") or {}
    return [r for r in (context.get("sql_contexts") or []) if isinstance(r, dict)]


# --------------------------------------------------------------------------- comparison


def _normalise_cell(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return round(float(value), FLOAT_DECIMALS)
    return " ".join(str(value).split())


def _cells_equal(left, right):
    if left is None or right is None:
        return left is None and right is None
    if isinstance(left, float) or isinstance(right, float):
        try:
            delta = abs(float(left) - float(right))
        except (TypeError, ValueError):
            return left == right
        return delta <= FLOAT_TOLERANCE or delta <= FLOAT_TOLERANCE * abs(float(right))
    return left == right


def _row_sets_equal(actual, expected):
    """Multiset comparison, so a correct answer in a different row order still counts.

    Row shape must match: `SELECT a FROM t` and `SELECT a, b FROM t` are different answers
    even when the first column agrees.
    """
    if len(actual) != len(expected):
        return False
    left = sorted(actual, key=lambda r: [str(c) for c in r])
    right = sorted(expected, key=lambda r: [str(c) for c in r])
    for row_a, row_b in zip(left, right):
        if len(row_a) != len(row_b):
            return False
        if not all(_cells_equal(a, b) for a, b in zip(row_a, row_b)):
            return False
    return True


def run_sql(conn, sql):
    """(rows, error). rows is a list of normalised tuples; error is '' on success."""
    if not (sql or "").strip():
        return None, "empty SQL"
    try:
        cur = conn.execute(sql)
        return [tuple(_normalise_cell(c) for c in row) for row in cur.fetchall()], ""
    except Exception as exc:  # sqlite3.Error and friends - a bad SQL is data here, not a crash
        return None, f"{type(exc).__name__}: {exc}"


def load_gold(gold_csv):
    """{task_id: gold_sql} plus the question, for the per-task listing."""
    with open(gold_csv, "r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    return {str(r.get("task_id", "")).strip(): r for r in rows}


# --------------------------------------------------------------------------- per-task


def analyse_task(task_id, workflow, conn, gold_by_id):
    records = sql_contexts(workflow)
    gold_row = gold_by_id.get(str(task_id))
    result = {
        "task_id": task_id,
        "sql_attempts": len(records),
        "decisions": [r.get("reflection_strategy") or "" for r in records],
        "deterministic_hits": 0,
        "correct": None,
        "first_correct": None,
        "final_strategy": "",
        "silent_failure": False,
        "sql_error": "",
        "seconds": None,
        "note": "",
    }

    start, end = workflow.get("creation_time"), workflow.get("completion_time")
    if isinstance(start, (int, float)) and isinstance(end, (int, float)) and end >= start:
        result["seconds"] = round(end - start, 1)

    for record in records:
        if VALUE_CHECK_MARKER in (record.get("reflection_explanation") or ""):
            result["deterministic_hits"] += 1

    result["final_strategy"] = records[-1].get("reflection_strategy") or "" if records else ""

    if not records:
        result["correct"] = False
        result["first_correct"] = False
        result["note"] = "no SQL was ever generated"
        return result
    if gold_row is None:
        result["note"] = "no gold row for this task id"
        return result

    gold_rows, gold_err = run_sql(conn, gold_row.get("gold_sql", ""))
    if gold_err:
        result["note"] = f"gold SQL failed to run here: {gold_err}"
        return result

    final_sql = records[-1].get("sql_query") or ""
    final_rows, final_err = run_sql(conn, final_sql)
    result["sql_error"] = final_err
    result["correct"] = final_err == "" and _row_sets_equal(final_rows, gold_rows)

    first_rows, first_err = run_sql(conn, records[0].get("sql_query") or "")
    result["first_correct"] = first_err == "" and _row_sets_equal(first_rows, gold_rows)

    if not result["correct"] and result["final_strategy"] == "SUCCESS":
        result["silent_failure"] = True

    return result


# --------------------------------------------------------------------------- aggregate


def aggregate(per_task):
    total = len(per_task)
    correct = sum(1 for t in per_task if t["correct"])
    first_wrong = [t for t in per_task if t["first_correct"] is False]
    rescued = [t for t in first_wrong if t["correct"]]
    # Detected is a weaker bar than rescued and the two answer different questions: "did
    # reflection notice" versus "did noticing help". Reporting only the first overstates the
    # mechanism, only the second hides that it does fire.
    detected = [t for t in first_wrong if any(s in RERUN_STRATEGIES for s in t["decisions"])]

    rerun_fired = 0
    rerun_effective = 0
    for task in per_task:
        decisions = task["decisions"]
        for index, strategy in enumerate(decisions):
            if strategy not in RERUN_STRATEGIES:
                continue
            rerun_fired += 1
            # A re-run produced a new SQL record at index + 1; "effective" means the task
            # ended up correct, which is the only outcome the caller cares about.
            if index + 1 < len(decisions) and task["correct"]:
                rerun_effective += 1

    timed = [t["seconds"] for t in per_task if isinstance(t["seconds"], (int, float))]
    strategy_counts = Counter(s for t in per_task for s in t["decisions"] if s)

    return {
        "total": total,
        "correct": correct,
        "first_wrong": len(first_wrong),
        "detected": len(detected),
        "rescued": len(rescued),
        "silent_failures": sum(1 for t in per_task if t["silent_failure"]),
        "rerun_fired": rerun_fired,
        "rerun_effective": rerun_effective,
        "deterministic_hits": sum(t["deterministic_hits"] for t in per_task),
        "tasks_with_deterministic_hit": sum(1 for t in per_task if t["deterministic_hits"]),
        "sql_errors": sum(1 for t in per_task if t["sql_error"]),
        "avg_seconds": round(sum(timed) / len(timed), 1) if timed else None,
        "avg_sql_attempts": round(sum(t["sql_attempts"] for t in per_task) / total, 2) if total else 0,
        "strategies": dict(strategy_counts),
    }


def render(summary, per_task, label):
    def pct(part, whole):
        return f"{part / whole * 100:.0f}%" if whole else "n/a"

    out = [f"=== Reflection accuracy [{label}] ==="]
    if not summary["total"]:
        out.append("  no trajectories found")
        return "\n".join(out)

    out.append(
        f"  结果正确            {summary['correct']}/{summary['total']}"
        f"  ({pct(summary['correct'], summary['total'])})"
    )
    out.append(
        f"  反思检出            {summary['detected']}/{summary['first_wrong']}"
        f"  ({pct(summary['detected'], summary['first_wrong'])})   <- 首次错误且反思要求重跑"
    )
    out.append(
        f"  反思召回            {summary['rescued']}/{summary['first_wrong']}"
        f"  ({pct(summary['rescued'], summary['first_wrong'])})   <- 首次错误后最终被改对"
    )
    out.append(f"  反思失效            {summary['silent_failures']}   <- 结果错却被判 SUCCESS")
    out.append(
        f"  触发重跑            {summary['rerun_fired']}"
        f"   (其中最终正确 {summary['rerun_effective']})   <- 逆指标"
    )
    out.append(
        f"  确定性对账命中      {summary['deterministic_hits']}"
        f"   (涉及 {summary['tasks_with_deterministic_hit']} 题)   <- 新增维度"
    )
    out.append(f"  SQL 执行失败        {summary['sql_errors']}   <- 会截断工作流")
    out.append(f"  平均每题耗时        {summary['avg_seconds']}s")
    out.append(f"  平均 SQL 尝试次数   {summary['avg_sql_attempts']}")
    out.append(f"  策略分布            {summary['strategies']}")

    out.append("")
    out.append("  逐题:")
    for task in per_task:
        mark = {True: "OK ", False: "BAD", None: "?  "}[task["correct"]]
        flags = []
        if task["silent_failure"]:
            flags.append("silent")
        if task["deterministic_hits"]:
            flags.append(f"det={task['deterministic_hits']}")
        if task["sql_error"]:
            flags.append("sql-error")
        if task["sql_attempts"] > 1:
            flags.append(f"tries={task['sql_attempts']}")
        if task["note"]:
            flags.append(task["note"])
        out.append(
            f"    task {task['task_id']:>3}  {mark}  "
            f"final={task['final_strategy'] or '-':<16} {' '.join(flags)}"
        )
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--save-dir", action="append", required=True,
                        help="Run directory (repeatable). All runs are pooled into one figure.")
    parser.add_argument("--gold-csv", required=True, help="Benchmark CSV carrying task_id and gold_sql")
    parser.add_argument("--db", required=True, help="SQLite database the benchmark runs against")
    parser.add_argument("--label", default="run", help="Label printed in the header")
    parser.add_argument("--json", default=None, help="Also write per-task detail as JSON here")
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        print(f"[error] no database at {args.db}", file=sys.stderr)
        return 1
    if not os.path.isfile(args.gold_csv):
        print(f"[error] no gold CSV at {args.gold_csv}", file=sys.stderr)
        return 1

    gold_by_id = load_gold(args.gold_csv)
    per_task = []
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        for save_dir in args.save_dir:
            if not os.path.isdir(save_dir):
                print(f"[warn] not a directory, skipped: {save_dir}", file=sys.stderr)
                continue
            for task_id, path in discover_trajectories(save_dir):
                workflow = load_workflow(path)
                if workflow is None:
                    print(f"[warn] not a trajectory, skipped: {path}", file=sys.stderr)
                    continue
                per_task.append(analyse_task(task_id, workflow, conn, gold_by_id))
    finally:
        conn.close()

    summary = aggregate(per_task)
    print(render(summary, per_task, args.label))

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"label": args.label, "summary": summary, "tasks": per_task},
                      fh, ensure_ascii=False, indent=2)
        print(f"\nJSON written to {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
