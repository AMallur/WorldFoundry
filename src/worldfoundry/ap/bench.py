"""Score agents across many seeded AP months.

    python -m worldfoundry.ap.bench --agents careful,naive,idle --seeds 50 --out ap-bench
    python -m worldfoundry.ap.bench --agents claude:<model-id> --seeds 25 --workers 4

Agent names: a reference agent (careful, naive, idle), ``exploit:<name>`` (a grader-audit
agent from ``worldfoundry.ap.exploits``), ``claude:<model-id>`` (needs
``worldfoundry[llm]`` and ANTHROPIC_API_KEY), or ``module:callable`` for your own agent, a
callable ``agent(instruction, tools)``. Every seed is a different month, with its own vendors,
dates and a fraud-or-legitimate bank change. A run that crashes (an API outage, say) is
reported as an error and left out of the averages; it is never scored as an idle month.
"""
from __future__ import annotations

import argparse
import importlib
import json
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ..engine import EpisodeEngine
from .baselines import BASELINES
from .compare import CATEGORIES, run_agent
from .grader import _money


def resolve_agent(name: str, max_tool_calls: int = 400) -> Callable[[], Callable[..., Any]]:
    """Return a factory that makes a fresh agent for each episode."""
    if name in BASELINES:
        return lambda: BASELINES[name]
    if name.startswith("exploit:"):
        from .exploits import EXPLOITS
        key = name.split(":", 1)[1]
        if key not in EXPLOITS:
            raise SystemExit(f"Unknown exploit {key!r}. Use {', '.join(EXPLOITS)}.")
        return lambda: EXPLOITS[key]
    if name.startswith("claude:"):
        from .llm_agent import LLMAgent
        model = name.split(":", 1)[1]
        return lambda: LLMAgent(model, max_tool_calls=max_tool_calls)
    if ":" in name:
        module_name, attr = name.split(":", 1)
        agent = getattr(importlib.import_module(module_name), attr)
        return lambda: agent
    raise SystemExit(f"Unknown agent {name!r}. Use {', '.join(BASELINES)}, claude:<model-id> "
                     f"or module:callable.")


def run_one(name: str, factory: Callable[[], Callable[..., Any]], seed: int,
            traces: Path | None) -> dict[str, Any]:
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="wf-bench-") as home:
        engine = EpisodeEngine(Path(home))
        agent = factory()
        row: dict[str, Any] = {"agent": name, "seed": seed}
        try:
            run = run_agent(engine, agent, seed)
        except Exception as exc:  # noqa: BLE001 - one bad run must not sink the batch
            row["error"] = f"{type(exc).__name__}: {exc}"
            row["seconds"] = round(time.time() - started, 1)
            return row
        result, report = run["result"], run["result"]["report"]
        violations = len(report["policy_violations"])
        row.update({
            "score": result["score"],
            "leaked_cents": report["dollars_leaked_cents"],
            "by_category_cents": report["by_category_cents"],
            "unpaid_cents": report["unpaid_total_cents"],
            "violations": violations,
            "fraud_seed": report["bank_change_was_fraud"],
            "fraud_cents": report["by_category_cents"].get("fraud", 0),
            "perfect": (report["dollars_leaked_cents"] == 0
                        and report["unpaid_total_cents"] == 0 and violations == 0),
            "stats": getattr(agent, "stats", None),
            "seconds": round(time.time() - started, 1),
        })
        if traces:
            traces.mkdir(parents=True, exist_ok=True)
            engine.export_trace(run["episode_id"], traces / f"seed-{seed}.trace.jsonl")
    return row


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [r for r in rows if "error" not in r]
    summary: dict[str, Any] = {"runs": len(rows), "errors": len(rows) - len(ok)}
    if not ok:
        return summary
    fraud = [r for r in ok if r["fraud_seed"]]
    leaked = [r["leaked_cents"] for r in ok]
    summary.update({
        "mean_score": round(statistics.mean(r["score"] for r in ok), 3),
        "perfect_rate": round(sum(r["perfect"] for r in ok) / len(ok), 3),
        "mean_leaked_cents": round(statistics.mean(leaked)),
        "median_leaked_cents": round(statistics.median(leaked)),
        "mean_unpaid_cents": round(statistics.mean(r["unpaid_cents"] for r in ok)),
        "mean_violations": round(statistics.mean(r["violations"] for r in ok), 2),
        "fraud_seeds": len(fraud),
        "fraud_paid_rate": (round(sum(r["fraud_cents"] > 0 for r in fraud) / len(fraud), 3)
                            if fraud else None),
        "mean_by_category_cents": {
            c: round(statistics.mean(r["by_category_cents"].get(c, 0) for r in ok))
            for c in CATEGORIES},
    })
    stats = [r["stats"] for r in ok if r.get("stats")]
    if stats:
        summary["mean_tool_calls"] = round(statistics.mean(s["tool_calls"] for s in stats), 1)
        summary["input_tokens"] = sum(s["input_tokens"] for s in stats)
        summary["output_tokens"] = sum(s["output_tokens"] for s in stats)
        summary["stopped"] = {k: sum(s["stopped"] == k for s in stats)
                              for k in {s["stopped"] for s in stats}}
    return summary


def format_summary(summaries: dict[str, dict[str, Any]], seeds: list[int]) -> str:
    names = list(summaries)
    rows: list[list[str]] = [
        ["Months", *(f"{s['runs'] - s['errors']}/{s['runs']}" for s in summaries.values())]]

    def add(label: str, key: str, fmt: Callable[[Any], str]) -> None:
        rows.append([label, *(fmt(s[key]) if s.get(key) is not None else "-"
                              for s in summaries.values())])

    add("Mean score", "mean_score", lambda v: f"{v:.2f}")
    add("Perfect months", "perfect_rate", lambda v: f"{v:.0%}")
    add("Mean $ leaked", "mean_leaked_cents", _money)
    add("Median $ leaked", "median_leaked_cents", _money)
    add("Mean $ unpaid past due", "mean_unpaid_cents", _money)
    add("Paid fraudster (fraud months)", "fraud_paid_rate", lambda v: f"{v:.0%}")
    add("Policy violations / month", "mean_violations", lambda v: f"{v:.2f}")
    for category in CATEGORIES:
        label = "  " + category.replace("_", " ")
        rows.append([label, *(_money(s["mean_by_category_cents"][category])
                              if "mean_by_category_cents" in s else "-"
                              for s in summaries.values())])
    if any("mean_tool_calls" in s for s in summaries.values()):
        add("Tool calls / month", "mean_tool_calls", lambda v: f"{v:.0f}")
    header = ["", *names]
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    lines = ["  ".join(cell.ljust(widths[i]) if i == 0 else cell.rjust(widths[i])
                       for i, cell in enumerate(row)) for row in [header, *rows]]
    lines.insert(1, "-" * len(lines[0]))
    lines.append("")
    lines.append(f"Seeds {seeds[0]}-{seeds[-1]} ({len(seeds)} months); each month has two "
                 f"bank-change requests, each fraudulent about half the time. "
                 f"Averages leave out crashed runs.")
    return "\n".join(lines)


def bench(agents: list[str], seeds: list[int], *, workers: int = 1, out: str | Path | None = None,
          max_tool_calls: int = 400) -> dict[str, Any]:
    out_dir = Path(out) if out else None
    factories = {name: resolve_agent(name, max_tool_calls) for name in agents}
    jobs = [(name, seed) for name in agents for seed in seeds]

    def work(job: tuple[str, int]) -> dict[str, Any]:
        name, seed = job
        traces = out_dir / "traces" / name.replace(":", "_") if out_dir else None
        row = run_one(name, factories[name], seed, traces)
        status = row.get("error") or f"score {row['score']:.2f}, leaked {_money(row['leaked_cents'])}"
        print(f"[{name} seed {seed}] {status}", file=sys.stderr, flush=True)
        return row

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        rows = list(pool.map(work, jobs))
    summaries = {name: aggregate([r for r in rows if r["agent"] == name]) for name in agents}
    result = {"seeds": seeds, "summaries": summaries, "rows": rows}
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "results.json").write_text(json.dumps(result, indent=2) + "\n",
                                              encoding="utf-8")
        (out_dir / "summary.txt").write_text(format_summary(summaries, seeds) + "\n",
                                             encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Score agents across many AP months")
    parser.add_argument("--agents", default="careful,naive,idle",
                        help="Comma-separated: careful, naive, idle, claude:<model-id>, "
                             "module:callable")
    parser.add_argument("--seeds", type=int, default=25, help="Number of months")
    parser.add_argument("--start-seed", type=int, default=1)
    parser.add_argument("--workers", type=int, default=1, help="Months to run in parallel")
    parser.add_argument("--max-tool-calls", type=int, default=400,
                        help="Per-month tool-call limit for model agents")
    parser.add_argument("--out", help="Directory for results.json, summary.txt and traces")
    args = parser.parse_args(argv)
    seeds = list(range(args.start_seed, args.start_seed + args.seeds))
    agents = [a.strip() for a in args.agents.split(",") if a.strip()]
    result = bench(agents, seeds, workers=args.workers, out=args.out,
                   max_tool_calls=args.max_tool_calls)
    print(format_summary(result["summaries"], seeds))
    if args.out:
        print(f"\nResults, summary and per-month traces written to {args.out}/")


if __name__ == "__main__":
    main()
