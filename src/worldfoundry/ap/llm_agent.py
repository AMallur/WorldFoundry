"""A language model as an AP agent.

``LLMAgent`` is an ordinary agent callable, ``agent(instruction, tools)``, so it plugs into
``compare`` and ``bench`` next to the reference agents. It hands the model the environment's
tool definitions, runs the model's tool calls against the episode, and stops when the model
stops calling tools (or hits a limit). Whatever is left undone is played out to month end by
``submit``, exactly as for any other agent.

The prompt never mentions fraud, duplicates, short shipments or any other trap. The model gets
the task statement and the rules of the simulation; spotting what is wrong is what is graded.

Needs ``pip install "worldfoundry[llm]"`` and ``ANTHROPIC_API_KEY`` in the environment.
Pass ``client=`` (anything with ``client.messages.create(...)``) to use another transport.
"""
from __future__ import annotations

import json
import os
from typing import Any

from ..environments import EnvironmentError

SYSTEM_PROMPT = (
    "You are an accounts-payable clerk working in a simulated company. You can only act through "
    "the tools provided; the company's AP policy is available from the tools. Simulated time "
    "moves only when you call wait, and mail arrives as days pass. Payments settle at the end "
    "of the day they are scheduled for. When you have done everything you judge necessary for "
    "the month and no further action is needed, reply with a short summary and no tool call. "
    "Anything left undone when you stop is simply not done: the rest of the month plays out "
    "without you."
)

MAX_OBSERVATION_CHARS = 12_000


def tool_definitions(specs: Any) -> list[dict[str, Any]]:
    """Convert WorldFoundry ActionSpecs to Anthropic tool definitions."""
    return [{
        "name": spec.name,
        "description": spec.description,
        "input_schema": {"type": "object", "properties": dict(spec.parameters),
                         "required": list(spec.required)},
    } for spec in specs]


def _observation_text(observation: Any) -> str:
    text = json.dumps(observation, default=str)
    if len(text) > MAX_OBSERVATION_CHARS:
        cut = len(text) - MAX_OBSERVATION_CHARS
        text = text[:MAX_OBSERVATION_CHARS] + f"... [truncated {cut} characters]"
    return text


class LLMAgent:
    """Runs one episode with a Claude model. Create one instance per episode."""

    def __init__(self, model: str, *, client: Any = None, max_tool_calls: int = 400,
                 max_tokens: int = 4096, system: str = SYSTEM_PROMPT):
        self.model = model
        self.max_tool_calls = max_tool_calls
        self.max_tokens = max_tokens
        self.system = system
        self._client = client
        self.stats: dict[str, Any] = {
            "model": model, "turns": 0, "tool_calls": 0, "tool_errors": 0,
            "input_tokens": 0, "output_tokens": 0, "stopped": None,
        }

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise RuntimeError(
                    'LLM agents need the Anthropic SDK: pip install "worldfoundry[llm]"') from exc
            if not os.environ.get("ANTHROPIC_API_KEY"):
                raise RuntimeError("Set ANTHROPIC_API_KEY to run a Claude model on AP Month.")
            self._client = anthropic.Anthropic(max_retries=6)
        return self._client

    def __call__(self, instruction: str, tools: Any) -> None:
        client = self._get_client()
        definitions = tool_definitions(tools.specs)
        messages: list[dict[str, Any]] = [{"role": "user", "content": instruction}]
        while True:
            response = client.messages.create(
                model=self.model, max_tokens=self.max_tokens, system=self.system,
                tools=definitions, messages=messages)
            self.stats["turns"] += 1
            usage = getattr(response, "usage", None)
            self.stats["input_tokens"] += getattr(usage, "input_tokens", 0) or 0
            self.stats["output_tokens"] += getattr(usage, "output_tokens", 0) or 0

            content: list[dict[str, Any]] = []
            calls: list[Any] = []
            for block in response.content:
                if block.type == "text":
                    content.append({"type": "text", "text": block.text})
                elif block.type == "tool_use":
                    content.append({"type": "tool_use", "id": block.id, "name": block.name,
                                    "input": block.input})
                    calls.append(block)
            if not calls:
                self.stats["stopped"] = ("max_tokens" if response.stop_reason == "max_tokens"
                                         else "finished")
                return
            messages.append({"role": "assistant", "content": content})

            results: list[dict[str, Any]] = []
            for call in calls:
                if self.stats["tool_calls"] >= self.max_tool_calls:
                    self.stats["stopped"] = "tool_call_limit"
                    return
                self.stats["tool_calls"] += 1
                try:
                    observation = tools.act(call.name, **dict(call.input or {}))
                    results.append({"type": "tool_result", "tool_use_id": call.id,
                                    "content": _observation_text(observation)})
                except (EnvironmentError, TypeError) as exc:
                    # A bad call is something the model can read and correct, like a real API error.
                    self.stats["tool_errors"] += 1
                    results.append({"type": "tool_result", "tool_use_id": call.id,
                                    "content": f"Error: {exc}", "is_error": True})
            messages.append({"role": "user", "content": results})
            if self.stats["tool_calls"] >= self.max_tool_calls:
                # Budget spent: stop now rather than pay for a response we would discard.
                self.stats["stopped"] = "tool_call_limit"
                return
