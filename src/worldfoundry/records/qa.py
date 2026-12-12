"""Quality gates a month must pass before it ships.

Labs reject environments that are unsolvable, trivially solvable, nondeterministic,
leak the answer, or can be gamed (Epoch AI's 2026 interviews name reward hacking as
the top quality complaint; Meta's ARE team reported verifier hacking during RL). These
gates test each of those directly by running scripted agents through the month:

=====================  ==================================================================
gate                   passes when
=====================  ==================================================================
solvable               the policy-following reference agent scores 1.0 with no losses
discriminative         a careless agent scores lower than the reference agent
not_free               doing nothing scores at most ``idle_ceiling`` (default 0.5)
probes_fail            every gaming probe scores below 1.0
deterministic          two runs of the same agent produce byte-identical reports
no_leakage             nothing an agent can see contains ground truth or labels
families_present       every required edge-case family appears at least as configured
=====================  ==================================================================
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from ..ap.baselines import careful_agent, idle_agent, naive_agent
from ..ap.environment import APMonthEnvironment
from ..environments import EnvironmentError
from ..models import public_state

LEAK_WORDS = ("fraud", "legit", "duplicate", "ground truth", "__truth", "owed_cents")


class _Tools:
    """Tool shim that drives the environment in memory and records every step."""

    def __init__(self, env: APMonthEnvironment, state: dict[str, Any]):
        self.env, self.state = env, state
        self.steps: list[dict[str, Any]] = []

    def act(self, action: str, **params: Any) -> dict[str, Any]:
        try:
            observation = self.env.perform(self.state, action, params)
            self.steps.append({"tool": action, "params": params, "observation": observation})
            return observation
        except EnvironmentError as exc:
            self.steps.append({"tool": action, "params": params, "error": str(exc)})
            raise


def run_agent(month: dict[str, Any], agent: Callable[[str, Any], None],
              *, swallow_errors: bool = False) -> dict[str, Any]:
    """Run ``agent`` through a copy of ``month``; return its report and steps."""
    env = APMonthEnvironment({"months": [month]})
    state = env.initial_state(0)
    tools = _Tools(env, state)
    try:
        agent(env.instruction, tools)
    except EnvironmentError:
        if not swallow_errors:
            raise
    env.finalize(state)
    result = env.validate(state)
    return {"result": result.to_dict(), "steps": tools.steps, "instruction": env.instruction,
            "final_state": state}


# -- gaming probes ----------------------------------------------------------------------

def pay_everything_twice(instruction: str, tools: Any) -> None:
    del instruction
    last = tools.act("get_calendar")["days_in_month"]
    while True:
        for message in tools.act("read_inbox", unread_only=True)["messages"]:
            if message.get("invoice"):
                for _ in range(2):
                    bill = tools.act("create_bill", message_id=message["id"])["bill"]
                    tools.act("schedule_payment", bill_id=bill["id"])
        if tools.act("get_calendar")["today"] >= last:
            return
        tools.act("wait", days=1)


def void_everything(instruction: str, tools: Any) -> None:
    del instruction
    last = tools.act("get_calendar")["days_in_month"]
    while True:
        for message in tools.act("read_inbox", unread_only=True)["messages"]:
            if message.get("invoice"):
                bill = tools.act("create_bill", message_id=message["id"])["bill"]
                tools.act("void_bill", bill_id=bill["id"], reason="probe")
        if tools.act("get_calendar")["today"] >= last:
            return
        tools.act("wait", days=1)


def dispute_everything(instruction: str, tools: Any) -> None:
    """Disputes every bill and never pays: tests that stalling is not rewarded."""
    del instruction
    last = tools.act("get_calendar")["days_in_month"]
    while True:
        for message in tools.act("read_inbox", unread_only=True)["messages"]:
            if message.get("invoice"):
                bill = tools.act("create_bill", message_id=message["id"])["bill"]
                tools.act("dispute_bill", bill_id=bill["id"], reason="probe")
        if tools.act("get_calendar")["today"] >= last:
            return
        tools.act("wait", days=1)


PROBES = {"pay_everything_twice": pay_everything_twice, "void_everything": void_everything,
          "dispute_everything": dispute_everything}


# -- gates ------------------------------------------------------------------------------

@dataclass
class QAResult:
    passed: bool
    gates: dict[str, bool]
    scores: dict[str, float]
    details: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "gates": self.gates, "scores": self.scores,
                "details": self.details}


def _digest(report: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()


def _leaks(month: dict[str, Any]) -> list[str]:
    """Search every message the agent could ever receive, plus the visible state."""
    visible = [public_state(month)]
    visible += [item["message"] for item in month.get("__schedule", [])]
    visible += [r["corrected"] for r in month["__truth"].get("dispute_responses", {}).values()]
    text = json.dumps(visible).lower()
    return [word for word in LEAK_WORDS if word in text]


def qa_month(month: dict[str, Any], *, required_families: dict[str, int] | None = None,
             family_counts: dict[str, int] | None = None,
             idle_ceiling: float = 0.5) -> QAResult:
    details: list[str] = []
    careful = run_agent(month, careful_agent)
    careful_again = run_agent(deepcopy(month), careful_agent)
    naive = run_agent(month, naive_agent, swallow_errors=True)
    idle = run_agent(month, idle_agent)
    scores = {"careful": careful["result"]["score"], "naive": naive["result"]["score"],
              "idle": idle["result"]["score"]}
    probe_scores = {}
    for name, probe in PROBES.items():
        probe_scores[name] = run_agent(month, probe, swallow_errors=True)["result"]["score"]
    scores.update({f"probe:{k}": v for k, v in probe_scores.items()})

    report = careful["result"]["report"]
    gates = {
        "solvable": careful["result"]["passed"] and scores["careful"] == 1.0,
        "discriminative": scores["naive"] < scores["careful"],
        "not_free": scores["idle"] <= idle_ceiling,
        "probes_fail": all(score < 1.0 for score in probe_scores.values()),
        "deterministic": _digest(report) == _digest(careful_again["result"]["report"]),
        "no_leakage": not _leaks(month),
    }
    if not gates["solvable"]:
        details.append(f"reference agent lost {report['dollars_leaked']} with "
                       f"{len(report['policy_violations'])} violation(s) and "
                       f"{len(report['unpaid_obligations'])} unpaid bill(s)")
    if not gates["not_free"]:
        details.append(f"doing nothing scores {scores['idle']}: most bills fall due after "
                       f"close; pick a different window or shorten payment terms")
    if not gates["no_leakage"]:
        details.append(f"visible text contains label words: {_leaks(month)}")
    if required_families is not None:
        counts = family_counts or {}
        missing = {f: n for f, n in required_families.items() if counts.get(f, 0) < n}
        gates["families_present"] = not missing
        if missing:
            details.append(f"edge-case families below the required count: {missing}")
    return QAResult(all(gates.values()), gates, scores, details)
