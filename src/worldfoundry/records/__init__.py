"""Turn real enterprise operation records into graded training environments.

The pipeline, stage by stage (each stage is a separate module you can run alone):

1. ``ingest``      CSV/JSON exports (ERP, AP, banking) -> canonical ``RecordSet``.
2. ``deidentify``  keyed pseudonyms, fictional names, ``.example`` addresses, tokenized
                   bank accounts and shifted dates, with a residual-leak scan.
3. ``profile``     a statistical fingerprint of the operation (volumes, amounts, terms,
                   exception rates) used to generate new months that look like it.
4. ``compiler``    records -> an AP Month initial state (replay), or profile -> a new
                   synthetic month (twin), with ground truth for the dollar grader.
5. ``perturb``     inject labeled edge cases (duplicates, short shipments, price
                   variances, fraudulent or genuine bank changes, early-pay terms).
6. ``qa``          solvability, discrimination, determinism, leakage and reward-hacking
                   gates before anything ships.
7. ``bundle``      versioned, hashed, split (train / eval / holdout) environment bundles.
8. ``export``      trajectories as chat/tool-call JSONL with rewards for SFT or RL.

``python -m worldfoundry.records --help`` runs the whole pipeline from the command line.
"""
from .bundle import Bundle, build_bundle, load_bundle
from .compiler import compile_month, generate_month
from .deidentify import Deidentifier
from .ingest import load_records
from .profile import fit_profile
from .qa import qa_month
from .schema import RecordSet
from .tenant import TenantConfig

__all__ = [
    "Bundle", "Deidentifier", "RecordSet", "TenantConfig", "build_bundle", "compile_month",
    "fit_profile", "generate_month", "load_bundle", "load_records", "qa_month",
]
