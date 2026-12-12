"""Export agent runs as training data.

Each line of the output JSONL is one episode in the chat-with-tool-calls shape that
OpenAI-compatible fine-tuning APIs and open-source trainers (TRL, verl, OpenRLHF)
accept: a ``messages`` list (system, user, then alternating assistant tool calls and
tool results), the ``tools`` the agent had, and the episode's outcome:

* ``reward``: the grader's score (0-1), for RL or reward-model training;
* ``reward_components``: dollars lost by category, violations, unpaid balance;
* ``passed``: use only passed episodes for supervised fine-tuning on good behavior.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..ap.environment import APMonthEnvironment
from .bundle import canonical, sha256
from .qa import run_agent


def tool_schemas() -> list[dict[str, Any]]:
    return [{"type": "function", "function": {
        "name": spec.name, "description": spec.description,
        "parameters": {"type": "object", "properties": spec.parameters,
                       "required": list(spec.required)}}}
        for spec in APMonthEnvironment.action_specs]


def episode_record(month: dict[str, Any], run: dict[str, Any], *, split: str,
                   agent_name: str) -> dict[str, Any]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "You are an accounts-payable agent. Use the tools."},
        {"role": "user", "content": run["instruction"]},
    ]
    for index, step in enumerate(run["steps"]):
        call_id = f"call_{index:04d}"
        messages.append({"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": step["tool"], "arguments": json.dumps(step["params"])}}]})
        content = step.get("observation", {"error": step.get("error")})
        messages.append({"role": "tool", "tool_call_id": call_id,
                         "content": json.dumps(content, sort_keys=True)})
    report = run["result"]["report"]
    return {
        "messages": messages,
        "tools": tool_schemas(),
        "reward": run["result"]["score"],
        "passed": run["result"]["passed"],
        "reward_components": {
            "dollars_leaked_cents": report["dollars_leaked_cents"],
            "by_category_cents": report["by_category_cents"],
            "policy_violations": len(report["policy_violations"]),
            "unpaid_total_cents": report["unpaid_total_cents"],
        },
        "metadata": {"month_sha256": sha256(canonical(month)), "split": split,
                     "agent": agent_name},
    }


def export_runs(months: list[dict[str, Any]], agent: Callable[[str, Any], None], out: str | Path,
                *, split: str, agent_name: str) -> int:
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for month in months:
            run = run_agent(month, agent, swallow_errors=True)
            handle.write(json.dumps(episode_record(month, run, split=split,
                                                   agent_name=agent_name)) + "\n")
    return len(months)
