#!/usr/bin/env python3
# Copyright 2025-present DatusAI, Inc.
# Licensed under the Apache License, Version 2.0.
# See http://www.apache.org/licenses/LICENSE-2.0 for details.

"""Offline aggregation of reflection behaviour across saved workflow trajectories.

`evaluation.py` answers "did the run produce the right answer". It says nothing about what
the reflection station did on the way there. This script covers that gap and nothing else:

  * which reflection strategy was chosen, and how often
  * whether a re-run actually changed the SQL, or spun in place on the same query
  * how many nodes / SQL attempts it took to converge
  * how many runs never reached the `output` node at all

It reads the YAML that `Workflow.save()` writes, and like `evaluation.py` it deliberately
imports nothing from the `dataengineer` package, so it runs against saved runs without a
working install. Only `pyyaml` is required.

Usage:
    python reflection_metrics.py --save-dir <dir> [--datasource <name>] [--json <path>]
"""

import argparse
import glob
import json
import locale
import os
import re
import sys
from collections import Counter

import yaml

# Node types, mirrored from dataengineer/configuration/node_type.py. Duplicated rather than
# imported on purpose: importing the package would make this script unusable without a full
# install, which is the whole point of keeping it standalone.
NODE_TYPE_OUTPUT = "output"

# Reflection strategies, mirrored from StrategyType in schemas/node_models.py.
STRATEGIES = [
    "SUCCESS",
    "DOC_SEARCH",
    "SIMPLE_REGENERATE",
    "SCHEMA_LINKING",
    "REASONING",
    "COLUMN_EXPLORATION",
    "UNKNOWN",
]

# Strategies that insert extra nodes (DEFAULT_REFLECTION_NODES) and therefore produce a
# follow-up SQL to compare against. SUCCESS is excluded: it ends the run instead.
RERUN_STRATEGIES = ["SCHEMA_LINKING", "DOC_SEARCH", "SIMPLE_REGENERATE", "REASONING"]

# Node ids injected by the reflection station look like `reflect_{round}_{node_type}`
# (reflect_node.py). `reflection_round` itself is never serialized into the trajectory, so
# this is the only way to recover how many rounds a task actually went through.
REFLECT_NODE_ID_RE = re.compile(r"^reflect_(\d+)_(.+)$")

DEFAULT_MAX_STEPS = 20


def _read_text(path):
    """Read a trajectory file as text.

    `Workflow.save()` opens the file without an explicit encoding, so Windows writes it in
    the locale codepage while Linux writes UTF-8 - and workflow descriptions are frequently
    Chinese. Decode defensively rather than assuming either one.
    """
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


def load_trajectory(path):
    """Return the `workflow` mapping from a saved trajectory, or None if this is not one.

    A trajectory is identified by its top-level `workflow:` key, not by its filename:
    `Workflow.pause()` writes checkpoints to arbitrary paths with a different shape, and a
    glob over a save directory can pick those up.
    """
    try:
        doc = yaml.safe_load(_read_text(path))
    except yaml.YAMLError as exc:
        print(f"[warn] unreadable YAML, skipped: {path} ({exc})", file=sys.stderr)
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("workflow"), dict):
        return None
    return doc["workflow"]


def parse_trajectory_filename(path):
    """Split `<task_id>_<unix_seconds>.yaml` into (task_id, timestamp).

    Split at the LAST underscore. Task ids can contain underscores, and on the plain `run`
    path they are UUIDs, so splitting on the first one would cut them short. Mirrors
    `benchmark_utils.parse_trajectory_filename`.
    """
    stem = os.path.splitext(os.path.basename(path))[0]
    task_id, _, tail = stem.rpartition("_")
    try:
        return task_id or stem, float(tail)
    except ValueError:
        return stem, 0.0


def discover_trajectories(save_dir, datasource=None):
    """Return [(task_id, path)] keeping only the newest file per task_id.

    Handles both layouts in use: the flat `<save_dir>/*.yaml` that `evaluation.py` assumes,
    and the newer `<save_dir>/<datasource>/<run_id>/*.yaml` that `WorkflowRunner` writes.
    """
    paths = glob.glob(os.path.join(save_dir, "**", "*.yaml"), recursive=True)
    if datasource:
        paths = [p for p in paths if datasource in os.path.normpath(p).split(os.sep)]

    newest = {}
    for path in paths:
        task_id, timestamp = parse_trajectory_filename(path)
        if task_id not in newest or timestamp > newest[task_id][0]:
            newest[task_id] = (timestamp, path)

    return sorted((task_id, path) for task_id, (_, path) in newest.items())


def _sql_contexts(workflow):
    context = workflow.get("context") or {}
    records = context.get("sql_contexts") or []
    return [r for r in records if isinstance(r, dict)]


def _nodes(workflow):
    nodes = workflow.get("nodes") or []
    # `to_dict()` produces a {id: node} mapping which `save()` rewrites into a list. Accept
    # both so the same code works on an in-memory dict.
    if isinstance(nodes, dict):
        nodes = list(nodes.values())
    return [n for n in nodes if isinstance(n, dict)]


def _output_state(nodes):
    """Whether the run reached its `output` node.

    `Workflow.get_final_result()` only populates `final_result` when the last node in
    `node_order` is completed, so a run whose output node never completed returns an empty
    result to the caller - silently, apart from a log warning.
    """
    output_nodes = [n for n in nodes if n.get("type") == NODE_TYPE_OUTPUT]
    if not output_nodes:
        return "missing"
    if any(n.get("status") == "completed" for n in output_nodes):
        return "completed"
    return "not_completed"


def analyse_trajectory(task_id, workflow, max_steps=DEFAULT_MAX_STEPS):
    """Per-task metrics. Everything here is derived from the saved YAML alone."""
    sql_contexts = _sql_contexts(workflow)
    nodes = _nodes(workflow)
    node_order = workflow.get("node_order") or [n.get("id") for n in nodes]

    decisions = [r.get("reflection_strategy") or "" for r in sql_contexts]

    # `reflect_node.update_context` stamps the strategy onto the SQL record it just judged,
    # so `sql_contexts[i].reflection_strategy` is the decision made ABOUT sql_contexts[i].
    # The re-run's SQL, when there is one, is therefore the record at i + 1.
    reruns = {}
    for index, strategy in enumerate(decisions):
        if strategy not in RERUN_STRATEGIES:
            continue
        bucket = reruns.setdefault(strategy, Counter())
        before = (sql_contexts[index].get("sql_query") or "").strip()
        if index + 1 < len(sql_contexts):
            after = (sql_contexts[index + 1].get("sql_query") or "").strip()
            bucket["changed" if after != before else "unchanged"] += 1
        else:
            bucket["no_followup"] += 1

    # `reflection_round` is not serialized; recover it from the injected node ids.
    rounds = 0
    for node_id in node_order:
        match = REFLECT_NODE_ID_RE.match(str(node_id))
        if match:
            rounds = max(rounds, int(match.group(1)))

    current_index = workflow.get("current_node_index")
    stopped_early = isinstance(current_index, int) and 0 < len(node_order) and current_index < len(node_order) - 1

    return {
        "task_id": task_id,
        "sql_attempts": len(sql_contexts),
        "executed_nodes": sum(1 for n in nodes if n.get("status") in ("completed", "failed")),
        "total_nodes": len(nodes),
        "reflection_rounds": rounds,
        "decisions": decisions,
        "needed_repair": any(s in RERUN_STRATEGIES for s in decisions),
        "reruns": {k: dict(v) for k, v in reruns.items()},
        "output_state": _output_state(nodes),
        "stopped_early": stopped_early,
        "max_steps": max_steps,
    }


def aggregate(per_task):
    """Roll the per-task metrics up into the report structure."""
    strategy_counts = Counter()
    for task in per_task:
        strategy_counts.update(s for s in task["decisions"] if s)

    rerun_totals = {}
    for task in per_task:
        for strategy, counts in task["reruns"].items():
            rerun_totals.setdefault(strategy, Counter()).update(counts)

    total = len(per_task)

    def _avg(key):
        return round(sum(t[key] for t in per_task) / total, 2) if total else 0.0

    return {
        "total_tasks": total,
        "strategies": {name: strategy_counts.get(name, 0) for name in STRATEGIES if strategy_counts.get(name, 0)},
        "strategy_total": sum(strategy_counts.values()),
        "tasks_needing_repair": sum(1 for t in per_task if t["needed_repair"]),
        "avg_reflection_rounds": _avg("reflection_rounds"),
        "max_reflection_rounds": max((t["reflection_rounds"] for t in per_task), default=0),
        "reruns": {k: dict(v) for k, v in rerun_totals.items()},
        "avg_executed_nodes": _avg("executed_nodes"),
        "max_executed_nodes": max((t["executed_nodes"] for t in per_task), default=0),
        "avg_sql_attempts": _avg("sql_attempts"),
        "output_missing": sum(1 for t in per_task if t["output_state"] == "missing"),
        "output_not_completed": sum(1 for t in per_task if t["output_state"] == "not_completed"),
        "stopped_early": sum(1 for t in per_task if t["stopped_early"]),
        "max_steps": per_task[0]["max_steps"] if per_task else DEFAULT_MAX_STEPS,
    }


def _pct(part, whole):
    return f"{part / whole * 100:5.1f}%" if whole else "   n/a"


def render_text(summary, skipped=0):
    if not summary["total_tasks"]:
        return (
            "No trajectories found.\n"
            "Point --save-dir at a directory of runs saved by Workflow.save() "
            "(e.g. ~/.dataengineer/trajectory/<datasource>/<run_id>/)."
        )

    out = []
    out.append("Reflection metrics")
    out.append(f"  tasks    : {summary['total_tasks']}")
    if skipped:
        out.append(f"  warnings : {skipped} file(s) not recognised as trajectories")
    out.append("")

    out.append("--- 1. Reflection behaviour ---")
    total = summary["strategy_total"]
    for name, count in sorted(summary["strategies"].items(), key=lambda kv: -kv[1]):
        out.append(f"  {name:<20} {count:>4}  {_pct(count, total)}  {'#' * int(count / total * 40) if total else ''}")
    out.append(f"  tasks needing a repair round : {summary['tasks_needing_repair']} / {summary['total_tasks']}"
               f"  ({_pct(summary['tasks_needing_repair'], summary['total_tasks'])})")
    out.append(f"  avg reflection rounds        : {summary['avg_reflection_rounds']}"
               f"  (max {summary['max_reflection_rounds']})")
    out.append("")

    out.append("--- 2. Re-run outcome: did the path actually change the SQL? ---")
    if not summary["reruns"]:
        out.append("  (no repair strategy was chosen in this batch)")
    for strategy in RERUN_STRATEGIES:
        counts = summary["reruns"].get(strategy)
        if not counts:
            continue
        fired = sum(counts.values())
        changed = counts.get("changed", 0)
        out.append(
            f"  {strategy:<20} changed {changed:>3} | unchanged {counts.get('unchanged', 0):>3} | "
            f"no follow-up {counts.get('no_followup', 0):>3}   -> {_pct(changed, fired)} effective"
        )
    out.append("")

    out.append("--- 3. Convergence cost ---")
    out.append(f"  avg executed nodes : {summary['avg_executed_nodes']}"
               f"  (max {summary['max_executed_nodes']} of max_steps={summary['max_steps']})")
    out.append(f"  avg SQL attempts   : {summary['avg_sql_attempts']}")
    out.append("")

    out.append("--- 4. Truncation risk ---")
    out.append(f"  output node missing       : {summary['output_missing']}")
    out.append(f"  output node not completed : {summary['output_not_completed']}")
    out.append(f"  stopped before last node  : {summary['stopped_early']}"
               + ("   <-- get_final_result() returns empty for these" if summary["stopped_early"] else ""))
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description="Aggregate reflection behaviour from saved trajectories.")
    parser.add_argument("--save-dir", required=True, help="Directory holding saved trajectories")
    parser.add_argument("--datasource", default=None, help="Only count runs under this datasource directory")
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS, help="WorkflowRunner step budget, for context")
    parser.add_argument("--json", default=None, help="Also write the aggregated result as JSON to this path")
    args = parser.parse_args()

    if not os.path.isdir(args.save_dir):
        print(f"[error] not a directory: {args.save_dir}", file=sys.stderr)
        return 1

    per_task = []
    skipped = 0
    for task_id, path in discover_trajectories(args.save_dir, args.datasource):
        workflow = load_trajectory(path)
        if workflow is None:
            skipped += 1
            continue
        per_task.append(analyse_trajectory(task_id, workflow, args.max_steps))

    summary = aggregate(per_task)
    print(render_text(summary, skipped=skipped))

    if args.json:
        payload = {"summary": summary, "tasks": per_task}
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        print(f"\nJSON written to {args.json}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
