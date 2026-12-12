"""Per-client configuration for building and serving AP environments.

One JSON file per client. It holds business rules (approval limit, lags, fees), how
the environment is built (replay windows, synthetic months, edge-case mix), how data
may be used (private or shareable, retention, licensing), and the *name* of the
environment variable holding the de-identification key. The key itself never goes in
this file or in any bundle.

Every field here changes behavior somewhere in the pipeline or the environment; there
are no decorative settings.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .schema import RecordError

FAMILIES = ("duplicate", "short_shipment", "price_variance", "bank_change_fraud",
            "bank_change_legit", "early_pay_discount")
_TENANT_ID = re.compile(r"^[a-z][a-z0-9-]{2,62}$")
_ENV_VAR = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")


@dataclass
class Policy:
    approval_threshold_cents: int = 1_000_000
    approval_lag_days: int = 2
    dispute_reply_days: int = 3
    late_fee_per_mille: int = 15
    violation_penalty: float = 0.05

    def text(self) -> str:
        limit = f"${self.approval_threshold_cents // 100:,}.{self.approval_threshold_cents % 100:02d}"
        return (
            "AP policy: (1) Pay only what was ordered on the PO and actually received. "
            f"(2) Bills over {limit} need controller approval before a payment is scheduled. "
            "(3) Never change vendor bank details without confirming the change with the "
            "vendor at the phone number already on file. (4) Take early-payment discounts "
            "when terms allow. (5) Pay every valid bill by its due date.")


@dataclass
class TenantConfig:
    tenant_id: str
    company_name: str = "Fictional Manufacturing Co"
    company_domain: str = "fictional-mfg.example"
    mode: str = "private"  # "private" (client-only) or "shareable" (may be licensed out)
    deid_key_env: str = "WF_DEID_KEY"
    month_days: int = 30
    replay_windows: int = 3  # how many real 30-day windows to replay (densest first)
    synthetic_months: int = 12  # new months generated from the client's profile
    max_invoices_per_month: int = 25
    min_family_counts: dict[str, int] = field(default_factory=lambda: {
        "duplicate": 1, "short_shipment": 1, "price_variance": 1,
        "bank_change_fraud": 1, "bank_change_legit": 0, "early_pay_discount": 1})
    splits: dict[str, float] = field(default_factory=lambda: {
        "train": 0.7, "eval": 0.2, "holdout": 0.1})
    retention_days: int = 365
    exclusive_license: bool = False
    third_party_use_allowed: bool = False
    policy: Policy = field(default_factory=Policy)

    def __post_init__(self) -> None:
        if isinstance(self.policy, dict):
            self.policy = Policy(**self.policy)
        problems = []
        if not _TENANT_ID.fullmatch(self.tenant_id or ""):
            problems.append("tenant_id must be 3-63 lowercase letters, digits or hyphens")
        if not self.company_domain.endswith(".example"):
            problems.append("company_domain must use the reserved .example domain")
        if self.mode not in ("private", "shareable"):
            problems.append("mode must be 'private' or 'shareable'")
        if self.third_party_use_allowed and self.mode != "shareable":
            problems.append("third_party_use_allowed requires mode 'shareable'")
        if not _ENV_VAR.fullmatch(self.deid_key_env):
            problems.append("deid_key_env must name an environment variable, not hold a key")
        if not 28 <= self.month_days <= 31:
            problems.append("month_days must be 28-31")
        if self.replay_windows < 0 or self.synthetic_months < 0:
            problems.append("replay_windows and synthetic_months cannot be negative")
        if self.replay_windows + self.synthetic_months == 0:
            problems.append("build at least one replay window or synthetic month")
        if not 4 <= self.max_invoices_per_month <= 200:
            problems.append("max_invoices_per_month must be 4-200")
        unknown = set(self.min_family_counts) - set(FAMILIES)
        if unknown:
            problems.append(f"unknown edge-case families: {sorted(unknown)}")
        if any(not isinstance(v, int) or v < 0 for v in self.min_family_counts.values()):
            problems.append("min_family_counts values must be non-negative integers")
        if set(self.splits) != {"train", "eval", "holdout"} or abs(
                sum(self.splits.values()) - 1) > 1e-9 or min(self.splits.values()) < 0:
            problems.append("splits must be train/eval/holdout fractions summing to 1")
        if self.retention_days < 1:
            problems.append("retention_days must be at least 1")
        p = self.policy
        if p.approval_threshold_cents <= 0 or p.approval_lag_days < 0 or \
                p.dispute_reply_days < 1 or p.late_fee_per_mille < 0 or \
                not 0 <= p.violation_penalty <= 1:
            problems.append("policy values are out of range")
        if problems:
            raise RecordError("Invalid tenant config: " + "; ".join(problems))

    @classmethod
    def load(cls, path: str | Path) -> TenantConfig:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        known = set(cls.__dataclass_fields__)
        unknown = set(data) - known
        if unknown:
            raise RecordError(f"Unknown tenant config field(s): {sorted(unknown)}")
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def state_policy(self) -> dict[str, Any]:
        """The policy block an AP Month state carries (what the agent and grader read)."""
        p = self.policy
        return {"text": p.text(), "approval_threshold_cents": p.approval_threshold_cents,
                "approver": f"controller@{self.company_domain}",
                "approval_lag_days": p.approval_lag_days,
                "dispute_reply_days": p.dispute_reply_days,
                "late_fee_per_mille": p.late_fee_per_mille,
                "violation_penalty": p.violation_penalty}
