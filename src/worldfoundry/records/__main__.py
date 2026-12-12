"""Command line for the records-to-environment pipeline.

    python -m worldfoundry.records build --records exports/ --mapping mapping.json \\
        --tenant tenant.json --out bundles/acme-1.0.0
    python -m worldfoundry.records inspect bundles/acme-1.0.0
    python -m worldfoundry.records export bundles/acme-1.0.0 --split train --out runs.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys

from ..ap.baselines import BASELINES
from .bundle import load_bundle
from .export import export_runs
from .pipeline import build_from_records
from .qa import qa_month
from .schema import RecordError
from .tenant import TenantConfig


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m worldfoundry.records")
    sub = parser.add_subparsers(dest="command", required=True)
    build = sub.add_parser("build", help="exports -> de-identified, QA-checked bundle")
    build.add_argument("--records", required=True)
    build.add_argument("--mapping", required=True)
    build.add_argument("--tenant", required=True)
    build.add_argument("--out", required=True)
    build.add_argument("--version", default="1.0.0")
    inspect = sub.add_parser("inspect", help="verify a bundle and print its summary")
    inspect.add_argument("bundle")
    qa = sub.add_parser("qa", help="re-run every QA gate on every month in a bundle")
    qa.add_argument("bundle")
    export = sub.add_parser("export", help="run a reference agent and write training JSONL")
    export.add_argument("bundle")
    export.add_argument("--split", default="train", choices=["train", "eval"])
    export.add_argument("--agent", default="careful", choices=sorted(BASELINES))
    export.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            bundle = build_from_records(args.records, args.mapping,
                                        TenantConfig.load(args.tenant), args.out,
                                        version=args.version)
            m = bundle.manifest
            print(json.dumps({"bundle_id": m["bundle_id"], "months": len(m["months"]),
                              "rejected": len(m["rejected"]),
                              "split_counts": m["split_counts"]}, indent=2))
        elif args.command == "inspect":
            m = load_bundle(args.bundle).manifest
            print(json.dumps({key: m[key] for key in ("bundle_id", "version", "environment",
                                                      "tenant", "split_counts", "rejected",
                                                      "provenance")}, indent=2))
        elif args.command == "qa":
            bundle = load_bundle(args.bundle)
            failed = 0
            for entry, month in zip(bundle.manifest["months"], bundle.months("all")):
                result = qa_month(month)
                failed += not result.passed
                print(json.dumps({"file": entry["file"], **result.to_dict()}))
            return 1 if failed else 0
        elif args.command == "export":
            if args.split == "holdout":  # pragma: no cover - argparse already blocks it
                raise RecordError("holdout months are never exported")
            bundle = load_bundle(args.bundle)
            count = export_runs(bundle.months(args.split), BASELINES[args.agent], args.out,
                                split=args.split, agent_name=args.agent)
            print(f"wrote {count} episode(s) to {args.out}")
    except RecordError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
