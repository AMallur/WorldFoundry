from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ActionSpec:
    name: str
    description: str
    parameters: dict[str, dict[str, Any]]
    required: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["required"] = list(self.required)
        return data


@dataclass(frozen=True)
class ValidationCheck:
    name: str
    passed: bool
    message: str


@dataclass(frozen=True)
class ValidationResult:
    passed: bool
    score: float
    checks: tuple[ValidationCheck, ...]
    # Optional environment-specific detail (e.g. an AP dollar-loss report).
    # Omitted from to_dict() when absent so the original contract is unchanged.
    report: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "passed": self.passed,
            "score": self.score,
            "checks": [asdict(check) for check in self.checks],
        }
        if self.report is not None:
            data["report"] = self.report
        return data


PRIVATE_PREFIX = "__"


def public_state(state: dict[str, Any]) -> dict[str, Any]:
    """Drop evaluator-only keys (prefixed with ``__``) from an episode state.

    Environments keep ground truth and future scheduled events under such keys
    so graders can use them while agents, APIs and exports never see them.
    """
    return {key: value for key, value in state.items()
            if not (isinstance(key, str) and key.startswith(PRIVATE_PREFIX))}


@dataclass
class Episode:
    id: str
    environment: str
    task: str
    instruction: str
    seed: int
    status: str
    state: dict[str, Any]
    trace: list[dict[str, Any]] = field(default_factory=list)
    environment_config: dict[str, Any] = field(default_factory=dict)
    scenario: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    validation: ValidationResult | None = None

    def to_dict(self, *, include_state: bool = True, include_trace: bool = False,
                include_private: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "environment": self.environment,
            "task": self.task,
            "instruction": self.instruction,
            "seed": self.seed,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "validation": self.validation.to_dict() if self.validation else None,
            "environment_config": self.environment_config,
            "scenario": self.scenario,
        }
        if include_state:
            data["state"] = self.state if include_private else public_state(self.state)
        if include_trace:
            data["trace"] = self.trace
        return data


@dataclass(frozen=True)
class StepResult:
    episode_id: str
    action: str
    observation: dict[str, Any]
    status: str
    step: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

