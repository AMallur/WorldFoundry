"""Framework-neutral episode session shared by the Gymnasium and OpenEnv adapters.

It runs any WorldFoundry environment plugin in memory with the standard RL loop:
``reset(seed) -> observation`` and ``step(tool, arguments) -> (observation, reward,
terminated, truncated, info)``. The calling agent ends the episode with the reserved
tool ``submit``; environments with a clock (AP Month) then play out to close before
grading. Rewards are sparse: 0 for every tool call, the grader's score on the last
step. ``info["report"]`` carries the full graded report on that step, including the
dollar breakdown for reward shaping.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..environments import EnvironmentError
from ..models import public_state

SUBMIT = "submit"


def tool_schemas(environment: Any) -> list[dict[str, Any]]:
    tools = [{"name": spec.name, "description": spec.description,
              "parameters": {"type": "object", "properties": spec.parameters,
                             "required": list(spec.required)}}
             for spec in environment.actions()]
    tools.append({"name": SUBMIT, "description": "Finish the episode and get graded.",
                  "parameters": {"type": "object", "properties": {}, "required": []}})
    return tools


class EnvironmentSession:
    def __init__(self, environment: Any, *, max_steps: int = 400,
                 invalid_action_penalty: float = 0.0):
        if max_steps < 1:
            raise ValueError("max_steps must be at least 1")
        self.environment = environment
        self.max_steps = max_steps
        self.invalid_action_penalty = invalid_action_penalty
        self.state: dict[str, Any] | None = None
        self.steps = 0
        self.done = True
        self.last_result: dict[str, Any] | None = None

    def reset(self, seed: int = 0) -> dict[str, Any]:
        self.state = self.environment.initial_state(seed)
        self.steps = 0
        self.done = False
        self.last_result = None
        return {"instruction": self.environment.instruction,
                "tools": tool_schemas(self.environment), "result": None}

    def _grade(self) -> tuple[float, dict[str, Any]]:
        assert self.state is not None
        finalize = getattr(self.environment, "finalize", None)
        if callable(finalize):
            finalize(self.state)
        result = self.environment.validate(self.state)
        self.last_result = result.to_dict()
        self.done = True
        return float(result.score), self.last_result

    def step(self, tool: str, arguments: dict[str, Any] | None = None
             ) -> tuple[dict[str, Any], float, bool, bool, dict[str, Any]]:
        if self.state is None or self.done:
            raise RuntimeError("Episode is over; call reset() first")
        self.steps += 1
        if tool == SUBMIT:
            score, result = self._grade()
            return ({"result": {"submitted": True, "score": score}}, score, True, False,
                    {"report": result})
        reward, info = 0.0, {}
        try:
            if not isinstance(arguments, dict):
                raise EnvironmentError("arguments must be a JSON object")
            observation = {"result": self.environment.perform(self.state, tool,
                                                               deepcopy(arguments))}
        except EnvironmentError as exc:
            observation = {"error": str(exc)}
            reward = -self.invalid_action_penalty
            info["invalid_action"] = True
        if self.steps >= self.max_steps:
            score, result = self._grade()
            info["report"] = result
            return observation, reward + score, False, True, info
        return observation, reward, False, False, info

    def visible_state(self) -> dict[str, Any]:
        return public_state(self.state or {})
