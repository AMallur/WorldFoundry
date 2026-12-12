"""One call from raw exports to a QA-checked environment bundle."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .bundle import Bundle, build_bundle
from .compiler import choose_windows, compile_month, generate_month
from .deidentify import Deidentifier, scaled_policy
from .ingest import load_records
from .profile import fit_profile
from .schema import RecordError
from .tenant import Policy, TenantConfig


def _fingerprint(directory: Path, mapping: dict[str, Any]) -> list[dict[str, str]]:
    """Hashes of the source files: proves which exports a bundle came from, reveals nothing."""
    out = []
    for spec in mapping.get("entities", {}).values():
        data = (directory / spec["file"]).read_bytes()
        out.append({"file_sha256": hashlib.sha256(data).hexdigest(), "bytes": str(len(data))})
    return sorted(out, key=lambda item: item["file_sha256"])


def build_from_records(records_dir: str | Path, mapping: dict[str, Any] | str | Path,
                       tenant: TenantConfig, out_dir: str | Path, *,
                       deidentifier: Deidentifier | None = None,
                       version: str = "1.0.0", strict: bool = True) -> Bundle:
    import json

    directory = Path(records_dir)
    if not isinstance(mapping, dict):
        mapping = json.loads(Path(mapping).read_text(encoding="utf-8"))
    raw, ingest_report = load_records(directory, mapping, strict=strict)
    deid = deidentifier or Deidentifier.from_env(
        tenant.deid_key_env, scale_amounts=tenant.mode == "shareable")
    if tenant.mode == "shareable" and not deid.scale_amounts:
        raise RecordError("Shareable bundles must scale amounts; build the Deidentifier "
                          "with scale_amounts=True")
    records, deid_report = deid.deidentify(raw)
    # Thresholds are written in the client's real dollars; scale them with the amounts.
    scaled = scaled_policy(vars(tenant.policy).copy(), deid)
    working = TenantConfig(**{**tenant.to_dict(), "policy": Policy(**scaled)})
    profile = fit_profile(records,
                          approval_threshold_cents=working.policy.approval_threshold_cents)

    months = []
    if working.mode == "private":
        # Real windows only ever go into private (client-only) bundles.
        for start in choose_windows(records, working.replay_windows, working.month_days):
            months.append(compile_month(records, working, start))
            months.append(compile_month(records, working, start,
                                        augment_seed=int(start.replace("-", ""))))
    pool = [{"vendor_id": v.vendor_id, "name": v.name, "email": v.email, "phone": v.phone,
             "account": v.bank_account} for v in records.vendors.values()]
    for seed in range(working.synthetic_months):
        months.append(generate_month(profile, working, seed, vendor_pool=pool))
    provenance = {"source_files": _fingerprint(directory, mapping),
                  "ingest": {"rows_read": ingest_report.rows_read,
                             "rows_rejected": len(ingest_report.rejected)},
                  "deidentification": deid_report.to_dict(),
                  "replay_months_included": working.mode == "private"}
    return build_bundle(out_dir, working, months, profile=profile, provenance=provenance,
                        version=version)
