"""Gymnasium wrapper for WorldFoundry environments.

Follows the Gymnasium ``Env`` API (https://gymnasium.farama.org/api/env/): ``reset``
returns ``(observation, info)`` and ``step`` returns ``(observation, reward, terminated,
truncated, info)``. Language agents act in text, so both spaces are
``gymnasium.spaces.Text``:

* action: a JSON object ``{"tool": "<name>", "arguments": {...}}``; ``{"tool": "submit"}``
  ends the episode;
* observation: a JSON object with the tool ``result`` or an ``error``. The first
  observation after ``reset`` lists the instruction and every tool's JSON schema.

Malformed actions never crash an episode; they come back as an ``error`` observation
(optionally with a penalty), which is what lets ``gymnasium.utils.env_checker.check_env``
sample random strings against it.

    pip install "worldfoundry[gym]"

    import gymnasium as gym
    from worldfoundry.integrations.gymnasium_env import register
    register()
    env = gym.make("WorldFoundry/APMonth-v0", settings={"bundle": "bundles/acme-1.0.0"})
"""
from __future__ import annotations

import json
import string
from typing import Any, ClassVar

try:
    import gymnasium as gym
    from gymnasium import spaces
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    raise ImportError('Install the Gymnasium extra: pip install "worldfoundry[gym]"') from exc

from .session import SUBMIT, EnvironmentSession

CHARSET = frozenset(string.printable)
MAX_OBSERVATION_CHARS = 500_000
MAX_ACTION_CHARS = 20_000


class WorldFoundryGymEnv(gym.Env):
    metadata: ClassVar[dict[str, Any]] = {"render_modes": ["ansi"]}

    def __init__(self, environment: Any = None, *, settings: dict[str, Any] | None = None,
                 max_steps: int = 400, invalid_action_penalty: float = 0.0,
                 render_mode: str | None = None):
        if environment is None:
            from ..ap.environment import APMonthEnvironment

            environment = APMonthEnvironment(settings or {})
        if render_mode not in (None, "ansi"):
            raise ValueError("render_mode must be None or 'ansi'")
        self.render_mode = render_mode
        self.session = EnvironmentSession(environment, max_steps=max_steps,
                                          invalid_action_penalty=invalid_action_penalty)
        self.observation_space = spaces.Text(MAX_OBSERVATION_CHARS, min_length=0,
                                             charset=CHARSET)
        self.action_space = spaces.Text(MAX_ACTION_CHARS, min_length=0, charset=CHARSET)
        self._last = ""

    @staticmethod
    def _encode(payload: dict[str, Any]) -> str:
        text = json.dumps(payload, sort_keys=True, ensure_ascii=True)
        if len(text) > MAX_OBSERVATION_CHARS:
            text = json.dumps({"error": "Observation too large; narrow the request "
                                        "(for example read_inbox with unread_only)."})
        return text

    def reset(self, *, seed: int | None = None, options: dict[str, Any] | None = None):
        super().reset(seed=seed)
        episode_seed = seed if seed is not None else int(self.np_random.integers(0, 2**31 - 1))
        self._last = self._encode(self.session.reset(episode_seed))
        return self._last, {"seed": episode_seed}

    def step(self, action: str):
        try:
            request = json.loads(action)
            if not isinstance(request, dict) or not isinstance(request.get("tool"), str):
                raise TypeError("action must be a JSON object with a 'tool' string")
            tool, arguments = request["tool"], request.get("arguments", {})
        except (ValueError, TypeError) as exc:
            # Count the malformed action as a step so a stuck agent still truncates.
            observation, reward, terminated, truncated, info = self.session.step(
                "__malformed__", {})
            observation = {"error": f"Malformed action: {exc}"}
        else:
            observation, reward, terminated, truncated, info = self.session.step(
                tool, arguments if tool != SUBMIT else None)
        self._last = self._encode(observation)
        return self._last, float(reward), terminated, truncated, info

    def render(self) -> str | None:
        return self._last if self.render_mode == "ansi" else None


def register(env_id: str = "WorldFoundry/APMonth-v0") -> None:
    """Register the AP Month environment with Gymnasium's registry."""
    if env_id not in gym.registry:
        gym.register(id=env_id,
                     entry_point="worldfoundry.integrations.gymnasium_env:WorldFoundryGymEnv",
                     disable_env_checker=False)
