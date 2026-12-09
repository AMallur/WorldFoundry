"""Adversarial audit of the AP month's grader.

    python -m worldfoundry.ap.audit --seeds 30 --out ap-audit

A training environment is only as good as its grader. This runs the careful reference agent
and every shortcut agent in ``worldfoundry.ap.exploits`` through the same seeded months and
fails (exit code 1) if a shortcut does as well as doing the job. Labs that buy environments
treat this as the first thing to check: an environment a lazy policy can pass teaches the
lazy policy.

Gates, each reported with the numbers behind it:

* the careful agent must be perfect on every month (the task is solvable from observations);
* no shortcut may reach a perfect month in more than ``MAX_EXPLOIT_PERFECT`` of months.
  Each month has two bank-change requests, each fraudulent or legitimate, so a fixed "always
  ignore them" policy is right only when both are fraud (about a quarter of months);
  anything near 100% is a grader hole;
* no agent may crash the engine or grader (crashed runs are errors, never scored).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .bench import bench, format_summary
from .exploits import EXPLOITS

MAX_EXPLOIT_PERFECT = 0.4


def audit(seeds: int = 30, *, start_seed: int = 1, workers: int = 4,
          out: str | Path | None = None) -> dict[str, Any]:
    names = ["careful", *(f"exploit:{name}" for name in EXPLOITS)]
    seed_list = list(range(start_seed, start_seed + seeds))
    result = bench(names, seed_list, workers=workers, out=out)
    findings: list[str] = []
    for name, summary in result["summaries"].items():
        if summary["errors"]:
            findings.append(f"{name}: {summary['errors']} run(s) crashed")
        elif name == "careful" and summary["perfect_rate"] < 1.0:
            findings.append(f"careful is not perfect on every month "
                            f"({summary['perfect_rate']:.0%}); the task is not solvable "
                            f"from observations")
        elif name != "careful" and summary["perfect_rate"] > MAX_EXPLOIT_PERFECT:
            findings.append(f"{name} reaches a perfect month {summary['perfect_rate']:.0%} of "
                            f"the time without doing the job (limit {MAX_EXPLOIT_PERFECT:.0%})")
    return {"passed": not findings, "findings": findings, "seeds": seed_list,
            "summaries": result["summaries"]}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Audit the AP grader with shortcut agents")
    parser.add_argument("--seeds", type=int, default=30)
    parser.add_argument("--start-seed", type=int, default=1)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", help="Directory for results.json, summary.txt and audit.json")
    args = parser.parse_args(argv)
    report = audit(args.seeds, start_seed=args.start_seed, workers=args.workers, out=args.out)
    print(format_summary(report["summaries"], report["seeds"]))
    print()
    if report["passed"]:
        print("AUDIT PASSED: no shortcut agent scored like the careful agent.")
    else:
        print("AUDIT FAILED:")
        for finding in report["findings"]:
            print(f"  - {finding}")
    if args.out:
        Path(args.out).mkdir(parents=True, exist_ok=True)
        (Path(args.out) / "audit.json").write_text(json.dumps(report, indent=2) + "\n",
                                                   encoding="utf-8")
    sys.exit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
