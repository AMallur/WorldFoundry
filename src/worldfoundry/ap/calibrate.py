"""Calibrate AP months: which are solvable, which are too easy, too hard or hackable.

    python -m worldfoundry.ap.calibrate --agents claude:<model-id> --seeds 50 --rollouts 8 \\
        --workers 4 --out ap-calibration --export-pack ap-pack

Labs buying RL environments want tasks a target model solves sometimes: a task it always
passes teaches nothing, and one it never passes gives no reward to learn from. This runs
every month several times per target agent and reports, for each month:

* **reference**: a reference solver (``careful`` by default) must pass it, or the month is
  ``broken`` (unsolvable from observations, or the grader disagrees with the task);
* **shortcuts**: the audit agents from ``worldfoundry.ap.exploits`` are run once each; a month a
  shortcut passes is ``shortcut_solvable`` and is never sold as a hard task;
* **pass rate and pass@k** over K rollouts of each target agent, and a band: ``too_hard``
  (below the band), ``calibrated`` or ``too_easy`` (above it).

A month is **sellable** for a target agent when the reference passes, no shortcut passes and
the target's pass rate is inside the band. Pass means a perfect month: no dollars leaked, no
bill unpaid past due, no policy violation. Pass rates from a few rollouts are noisy (the result
carries the rollout count and a 95% Wilson interval): treat them as a screen, then re-run the
sellable set with more rollouts before quoting numbers to a buyer.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .baselines import BASELINES
from .bench import resolve_agent, run_one
from .environment import APMonthEnvironment
from .exploits import EXPLOITS
from .scenario import SCENARIO_VERSION

DEFAULT_BAND = (0.2, 0.8)


def pass_at_k(n: int, c: int, k: int) -> float:
    """Unbiased estimate of P(at least one of k samples passes) from c passes in n rollouts."""
    if k > n or n == 0:
        return float("nan")
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def wilson(passes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = passes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (round(max(0.0, centre - half), 3), round(min(1.0, centre + half), 3))


def band_of(rate: float, band: tuple[float, float]) -> str:
    if rate < band[0]:
        return "too_hard"
    if rate > band[1]:
        return "too_easy"
    return "calibrated"


def _deterministic(name: str) -> bool:
    return name in BASELINES or name.startswith("exploit:")


def calibrate(agents: list[str] | dict[str, Callable[[], Callable[..., Any]]], seeds: list[int],
              *, rollouts: int = 8, workers: int = 1, band: tuple[float, float] = DEFAULT_BAND,
              reference: str = "careful", shortcuts: bool = True,
              max_tool_calls: int = 400, out: str | Path | None = None) -> dict[str, Any]:
    targets = (dict(agents) if isinstance(agents, dict)
               else {name: resolve_agent(name, max_tool_calls) for name in agents})
    solver = {reference: resolve_agent(reference, max_tool_calls)}
    shortcut_factories = ({f"exploit:{n}": resolve_agent(f"exploit:{n}") for n in EXPLOITS
                           if n != "random"} if shortcuts else {})

    # Each job carries a role so a target that is also the reference solver is not double counted.
    jobs: list[tuple[str, str, Callable[[], Callable[..., Any]], int]] = []
    for name, factory in solver.items():
        jobs += [("reference", name, factory, seed) for seed in seeds]
    for name, factory in shortcut_factories.items():
        jobs += [("shortcut", name, factory, seed) for seed in seeds]
    for name, factory in targets.items():
        count = 1 if _deterministic(name) else max(1, rollouts)
        jobs += [("target", name, factory, seed) for seed in seeds for _ in range(count)]

    def work(job: tuple[str, str, Callable[[], Callable[..., Any]], int]) -> dict[str, Any]:
        role, name, factory, seed = job
        row = run_one(name, factory, seed, None)
        row["role"] = role
        outcome = row.get("error") or ("pass" if row["perfect"] else "fail")
        print(f"[{role} {name} seed {seed}] {outcome}", file=sys.stderr, flush=True)
        return row

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        rows = list(pool.map(work, jobs))

    def runs(role: str, name: str, seed: int) -> list[dict[str, Any]]:
        return [r for r in rows
                if r["role"] == role and r["agent"] == name and r["seed"] == seed]

    seed_rows: list[dict[str, Any]] = []
    for seed in seeds:
        ref = [r for r in runs("reference", reference, seed) if "error" not in r]
        ref_ok = bool(ref) and all(r["perfect"] for r in ref)
        hacked = sorted(n for n in shortcut_factories
                        if any(r.get("perfect") for r in runs("shortcut", n, seed)))
        entry: dict[str, Any] = {"seed": seed, "reference_passes": ref_ok,
                                 "shortcuts_passing": hacked, "agents": {}}
        for name in targets:
            ok = [r for r in runs("target", name, seed) if "error" not in r]
            n, c = len(ok), sum(r["perfect"] for r in ok)
            rate = c / n if n else float("nan")
            entry["agents"][name] = {
                "rollouts": n, "errors": len(runs("target", name, seed)) - n, "passes": c,
                "pass_rate": round(rate, 3) if n else None,
                "ci95": wilson(c, n) if n else None,
                "pass_at_k": {str(k): round(pass_at_k(n, c, k), 3) for k in (1, 2, 4, 8) if k <= n},
                "mean_score": round(sum(r["score"] for r in ok) / n, 4) if n else None,
                "mean_leaked_cents": round(sum(r["leaked_cents"] for r in ok) / n) if n else None,
                "band": band_of(rate, band) if n else "error",
                "sellable": bool(n and ref_ok and not hacked
                                 and band_of(rate, band) == "calibrated"),
            }
        seed_rows.append(entry)

    summaries: dict[str, Any] = {}
    for name in targets:
        cells = [e["agents"][name] for e in seed_rows]
        scored = [c for c in cells if c["pass_rate"] is not None]
        summaries[name] = {
            "bands": {b: sum(c["band"] == b for c in cells)
                      for b in ("too_hard", "calibrated", "too_easy", "error")},
            "mean_pass_rate": (round(sum(c["pass_rate"] for c in scored) / len(scored), 3)
                               if scored else None),
            "sellable_seeds": [e["seed"] for e in seed_rows if e["agents"][name]["sellable"]],
        }
    result = {
        "scenario_version": SCENARIO_VERSION, "band": list(band), "rollouts": rollouts,
        "reference": reference, "seeds": seeds,
        "broken_seeds": [e["seed"] for e in seed_rows if not e["reference_passes"]],
        "shortcut_solvable_seeds": [e["seed"] for e in seed_rows if e["shortcuts_passing"]],
        "summaries": summaries, "seed_rows": seed_rows,
    }
    if out:
        out_dir = Path(out)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "calibration.json").write_text(json.dumps(result, indent=2) + "\n",
                                                  encoding="utf-8")
        (out_dir / "summary.txt").write_text(format_summary(result) + "\n", encoding="utf-8")
    return result


def format_summary(result: dict[str, Any]) -> str:
    seeds = result["seeds"]
    lo, hi = result["band"]
    lines = [
        (f"AP Month scenario v{result['scenario_version']}, seeds {seeds[0]}-{seeds[-1]} "
         f"({len(seeds)} months), band {lo:.0%}-{hi:.0%}"),
        (f"Reference solver ({result['reference']}) failed {len(result['broken_seeds'])} "
         f"month(s): {result['broken_seeds'] or 'none'}"),
        (f"Months a shortcut agent passes: {len(result['shortcut_solvable_seeds'])} "
         f"{result['shortcut_solvable_seeds'] or ''}").rstrip(),
        ""]
    for name, s in result["summaries"].items():
        b = s["bands"]
        rate = "n/a" if s["mean_pass_rate"] is None else f"{s['mean_pass_rate']:.0%}"
        lines += [f"{name}", f"  mean pass rate {rate}  |  too_hard {b['too_hard']}  "
                  f"calibrated {b['calibrated']}  too_easy {b['too_easy']}"
                  + (f"  errors {b['error']}" if b["error"] else ""),
                  f"  sellable months: {len(s['sellable_seeds'])} {s['sellable_seeds']}"]
    lines += ["", (f"Pass = a perfect month. {result['rollouts']} rollouts per month for model "
                   "agents (reference agents run once); rates from few rollouts are a screen, "
                   "not a number to quote.")]
    return "\n".join(lines)


def export_pack(result: dict[str, Any], agent: str, path: str | Path) -> int:
    """Write one task card per sellable month for ``agent`` as JSON lines; returns the count."""
    env = APMonthEnvironment()
    tools = [spec.to_dict() for spec in env.actions()]
    shortcuts = [f"exploit:{n}" for n in EXPLOITS if n != "random"]
    cards = []
    for entry in result["seed_rows"]:
        cell = entry["agents"].get(agent)
        if not cell or not cell["sellable"]:
            continue
        cards.append({
            "task_id": f"ap-month/v{result['scenario_version']}/seed-{entry['seed']}",
            "environment": "ap-month", "seed": entry["seed"],
            "scenario_version": result["scenario_version"],
            "instruction": env.instruction, "tools": tools,
            "success": "perfect month: no dollars leaked, no valid bill unpaid past due, "
                       "no policy violation",
            "calibration": {"target_agent": agent, "rollouts": cell["rollouts"],
                            "pass_rate": cell["pass_rate"], "ci95": cell["ci95"],
                            "pass_at_k": cell["pass_at_k"], "band": result["band"]},
            "reference_solver": {"agent": result["reference"], "passes": True},
            "shortcut_audit": {"agents": shortcuts, "any_pass": False},
            "synthetic": True,
            "synthetic_note": "Every company, person, email domain and account is invented; "
                              "email uses the reserved .example domain.",
        })
    out = Path(path)
    out.mkdir(parents=True, exist_ok=True)
    (out / "tasks.jsonl").write_text("".join(json.dumps(c) + "\n" for c in cards),
                                     encoding="utf-8")
    return len(cards)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Calibrate AP months against target agents")
    parser.add_argument("--agents", required=True,
                        help="Comma-separated target agents: claude:<model-id>, module:callable, "
                             "careful, naive, idle")
    parser.add_argument("--seeds", type=int, default=50)
    parser.add_argument("--start-seed", type=int, default=1)
    parser.add_argument("--rollouts", type=int, default=8, help="Rollouts per month per model")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--band", default="0.2,0.8", help="Calibrated pass-rate band: lo,hi")
    parser.add_argument("--reference", default="careful")
    parser.add_argument("--no-shortcuts", action="store_true", help="Skip the shortcut agents")
    parser.add_argument("--max-tool-calls", type=int, default=400)
    parser.add_argument("--out", help="Directory for calibration.json and summary.txt")
    parser.add_argument("--export-pack", help="Directory for tasks.jsonl (sellable months of "
                                              "the first target agent)")
    args = parser.parse_args(argv)
    lo, hi = (float(x) for x in args.band.split(","))
    names = [a.strip() for a in args.agents.split(",") if a.strip()]
    seeds = list(range(args.start_seed, args.start_seed + args.seeds))
    result = calibrate(names, seeds, rollouts=args.rollouts, workers=args.workers,
                       band=(lo, hi), reference=args.reference, shortcuts=not args.no_shortcuts,
                       max_tool_calls=args.max_tool_calls, out=args.out)
    print(format_summary(result))
    if args.export_pack:
        count = export_pack(result, names[0], args.export_pack)
        print(f"\nWrote {count} task card(s) for {names[0]} to {args.export_pack}/tasks.jsonl")


if __name__ == "__main__":
    main()
