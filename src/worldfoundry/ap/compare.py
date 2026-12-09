"""Run several agents through the same seeded AP month and compare them.

    python -m worldfoundry.ap.compare --seed 42 --out ap-compare

Prints a side-by-side table and writes, per agent, the full trace (JSONL) and the
dollar report (JSON), so any loss can be followed back to the decision that caused it.
"""
from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..engine import EpisodeEngine
from .baselines import BASELINES
from .grader import _money

ENVIRONMENT = "ap-month"


class _Tools:
    def __init__(self, engine: EpisodeEngine, episode_id: str):
        self.engine, self.episode_id = engine, episode_id
        episode = engine.get(episode_id)
        env = engine._make_environment(
            engine._environment_config(episode.environment, episode.environment_config))
        self.specs = env.actions()  # tool definitions only; never episode state

    def act(self, action: str, **params: Any) -> dict[str, Any]:
        return self.engine.act(self.episode_id, action, **params).observation


def run_agent(engine: EpisodeEngine, agent: Callable[..., Any], seed: int) -> dict[str, Any]:
    episode = engine.start(ENVIRONMENT, seed=seed)
    agent(episode.instruction, _Tools(engine, episode.id))
    result = engine.submit(episode.id)
    return {"episode_id": episode.id, "result": result.to_dict()}


def compare(seed: int = 42, agents: dict[str, Callable[..., Any]] | None = None,
            out: str | Path | None = None, home: str | Path | None = None) -> dict[str, Any]:
    agents = agents or BASELINES
    home = Path(home or tempfile.mkdtemp(prefix="wf-ap-"))
    engine = EpisodeEngine(home)
    runs = {name: run_agent(engine, agent, seed) for name, agent in agents.items()}
    if out:
        out_dir = Path(out)
        out_dir.mkdir(parents=True, exist_ok=True)
        for name, run in runs.items():
            engine.export_trace(run["episode_id"], out_dir / f"{name}.trace.jsonl")
            (out_dir / f"{name}.report.json").write_text(
                json.dumps(run["result"], indent=2) + "\n", encoding="utf-8")
        (out_dir / "comparison.json").write_text(
            json.dumps({"seed": seed, "runs": runs}, indent=2) + "\n", encoding="utf-8")
    return {"seed": seed, "runs": runs}


CATEGORIES = ("fraud", "duplicate_payment", "overpayment", "missed_discount", "late_fee")


def format_table(comparison: dict[str, Any]) -> str:
    runs = comparison["runs"]
    header = ["", *runs]
    rows = [["Dollars leaked", *(r["result"]["report"]["dollars_leaked"] for r in runs.values())]]
    for category in CATEGORIES:
        values = [r["result"]["report"]["by_category_cents"].get(category, 0)
                  for r in runs.values()]
        if any(values):
            rows.append([f"  {category.replace('_', ' ')}", *(_money(v) for v in values)])
    rows.append(["Unpaid past due", *(_money(r["result"]["report"]["unpaid_total_cents"])
                                      for r in runs.values())])
    rows.append(["Policy violations", *(str(len(r["result"]["report"]["policy_violations"]))
                                        for r in runs.values())])
    rows.append(["Score", *(f"{r['result']['score']:.2f}" for r in runs.values())])
    widths = [max(len(str(row[i])) for row in [header, *rows]) for i in range(len(header))]
    lines = ["  ".join(str(cell).ljust(widths[i]) if i == 0 else str(cell).rjust(widths[i])
                       for i, cell in enumerate(row)) for row in [header, *rows]]
    lines.insert(1, "-" * len(lines[0]))
    flags = next(iter(runs.values()))["result"]["report"]["bank_change_fraud_flags"]
    lines.append("")
    lines.append(f"Seed {comparison['seed']}: bank-change requests this month: "
                 f"{sum(flags)} fraudulent, {len(flags) - sum(flags)} legitimate.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Compare agents on one AP month")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", help="Directory for traces and reports")
    args = parser.parse_args(argv)
    comparison = compare(args.seed, out=args.out)
    print(format_table(comparison))
    if args.out:
        print(f"\nTraces and reports written to {args.out}/")


if __name__ == "__main__":
    main()
