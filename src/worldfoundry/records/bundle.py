"""Versioned, hashed environment bundles: the unit you deploy, sell and retire.

A bundle is a directory::

    manifest.json        what it is, for whom, under which terms, and a SHA-256 of
                         every other file
    profile.json         the operations profile (aggregates only)
    months/<sha>.json    one AP Month initial state per file, named by content hash
    qa.json              every gate result for every month

Months are assigned to ``train`` / ``eval`` / ``holdout`` by a stable hash, so a month
never moves between splits when the bundle is rebuilt. Keep ``holdout`` back from every
buyer and from your own training: it is how you prove later that a model learned the
work rather than the test. ``load_bundle`` verifies every hash and refuses expired
bundles, so a retired bundle cannot be served by mistake.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .qa import qa_month
from .schema import RecordError
from .tenant import TenantConfig

SCHEMA = "worldfoundry.bundle/1"


def canonical(data: Any) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("worldfoundry")
    except PackageNotFoundError:  # pragma: no cover - running from a source checkout
        return "source"


def assign_split(digest: str, splits: dict[str, float]) -> str:
    position = int(digest[:8], 16) / 0xFFFFFFFF
    running = 0.0
    for name in ("train", "eval", "holdout"):
        running += splits[name]
        if position <= running:
            return name
    return "holdout"


@dataclass
class Bundle:
    path: Path
    manifest: dict[str, Any]

    def months(self, split: str = "train") -> list[dict[str, Any]]:
        if split not in ("train", "eval", "holdout", "all"):
            raise RecordError("split must be train, eval, holdout or all")
        entries = [m for m in self.manifest["months"] if split == "all" or m["split"] == split]
        return [json.loads((self.path / m["file"]).read_text(encoding="utf-8"))
                for m in entries]


def build_bundle(out_dir: str | Path, tenant: TenantConfig,
                 months: list[tuple[dict[str, Any], dict[str, Any]]], *,
                 profile: dict[str, Any], provenance: dict[str, Any],
                 version: str = "1.0.0", now: datetime | None = None) -> Bundle:
    """QA every month, write the passing ones, and record the rest as rejected."""
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()):
        raise RecordError(f"{out} is not empty; bundles are immutable, write a new version")
    (out / "months").mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(UTC)
    entries, rejected, qa_records = [], [], {}
    for state, report in months:
        body = canonical(state)
        digest = sha256(body)
        result = qa_month(state, required_families=tenant.min_family_counts
                          if report.get("mode") != "replay" else None,
                          family_counts=report.get("families", {}))
        qa_records[digest] = {"compile": report, "qa": result.to_dict()}
        if not result.passed:
            rejected.append({"sha256": digest, "mode": report.get("mode"),
                             "failed_gates": [g for g, ok in result.gates.items() if not ok],
                             "details": result.details})
            continue
        name = f"months/{digest[:16]}.json"
        (out / name).write_bytes(body)
        entries.append({"file": name, "sha256": digest, "mode": report.get("mode"),
                        "split": assign_split(digest, tenant.splits),
                        "families": report.get("families", {}),
                        "obligations": report.get("obligations"),
                        "scores": result.scores})
    if not entries:
        raise RecordError(f"No month passed QA ({len(rejected)} rejected); "
                          f"see the rejected details: {rejected[:3]}")
    profile_bytes = canonical(profile)
    (out / "profile.json").write_bytes(profile_bytes)
    qa_bytes = canonical(qa_records)
    (out / "qa.json").write_bytes(qa_bytes)
    manifest = {
        "schema": SCHEMA,
        "bundle_id": f"{tenant.tenant_id}-ap-month-{version}",
        "version": version,
        "environment": "ap-month",
        "worldfoundry_version": _package_version(),
        "created_at": now.isoformat(),
        "tenant": {"tenant_id": tenant.tenant_id, "mode": tenant.mode,
                   "exclusive_license": tenant.exclusive_license,
                   "third_party_use_allowed": tenant.third_party_use_allowed,
                   "retention_days": tenant.retention_days,
                   "expires_at": (now + timedelta(days=tenant.retention_days)).isoformat()},
        "policy": tenant.state_policy(),
        "months": sorted(entries, key=lambda e: e["file"]),
        "rejected": rejected,
        "split_counts": {s: sum(e["split"] == s for e in entries)
                         for s in ("train", "eval", "holdout")},
        "files": {"profile.json": sha256(profile_bytes), "qa.json": sha256(qa_bytes)},
        "provenance": provenance,
    }
    manifest["content_sha256"] = sha256(canonical(
        {"months": [e["sha256"] for e in manifest["months"]], "files": manifest["files"]}))
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                                       encoding="utf-8")
    return Bundle(out, manifest)


def load_bundle(path: str | Path, *, verify: bool = True,
                now: datetime | None = None) -> Bundle:
    root = Path(path)
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise RecordError(f"No manifest.json in {root}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != SCHEMA:
        raise RecordError(f"Unsupported bundle schema: {manifest.get('schema')}")
    expires = datetime.fromisoformat(manifest["tenant"]["expires_at"])
    if (now or datetime.now(UTC)) > expires:
        raise RecordError(f"Bundle {manifest['bundle_id']} expired on {expires.date()}; "
                          f"it must not be served. Rebuild under a current agreement.")
    if verify:
        for entry in manifest["months"]:
            data = (root / entry["file"]).read_bytes()
            if sha256(data) != entry["sha256"]:
                raise RecordError(f"Hash mismatch for {entry['file']}; the bundle was altered")
        for name, digest in manifest["files"].items():
            if sha256((root / name).read_bytes()) != digest:
                raise RecordError(f"Hash mismatch for {name}; the bundle was altered")
    return Bundle(root, manifest)
