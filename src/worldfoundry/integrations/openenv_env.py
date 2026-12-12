"""OpenEnv server for WorldFoundry environments.

OpenEnv (Meta PyTorch + Hugging Face, https://github.com/meta-pytorch/OpenEnv) is the
packaging standard trainers such as TRL, TorchForge and verl consume: an
``Environment`` subclass with ``reset`` / ``step`` / ``state``, Pydantic ``Action`` and
``Observation`` types, served by ``openenv.core.env_server.create_app`` over HTTP and
WebSocket from a Docker image or a Hugging Face Space.

    pip install "worldfoundry[openenv]"
    WF_BUNDLE=/bundles/acme-1.0.0 WF_SPLIT=train \\
        uvicorn worldfoundry.integrations.openenv_env:app --host 0.0.0.0 --port 8000

``deploy/openenv/`` holds the ``openenv.yaml`` manifest and Dockerfile.
"""
from __future__ import annotations

import os
import uuid
from typing import Any

from pydantic import Field

try:
    from openenv.core.env_server import Action, Environment, Observation, State, create_app
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    raise ImportError('Install the OpenEnv extra: pip install "worldfoundry[openenv]"') from exc

from .session import EnvironmentSession


class WorldFoundryAction(Action):
    """Call one tool. Use ``tool="submit"`` to finish the episode and be graded."""

    tool: str = Field(description="Tool name, or 'submit'")
    arguments: dict[str, Any] = Field(default_factory=dict, description="Tool arguments")


class WorldFoundryObservation(Observation):
    instruction: str | None = Field(default=None, description="Task, on reset only")
    tools: list[dict[str, Any]] | None = Field(default=None, description="Tool schemas, on reset")
    result: dict[str, Any] | None = Field(default=None, description="Tool result")
    error: str | None = Field(default=None, description="Why the action was rejected")
    report: dict[str, Any] | None = Field(default=None, description="Graded report, at the end")


class WorldFoundryState(State):
    bundle_id: str | None = None
    split: str = "train"
    seed: int = 0
    truncated: bool = False


def _environment_factory() -> Any:
    from ..ap.environment import APMonthEnvironment

    bundle = os.environ.get("WF_BUNDLE")
    settings = {"bundle": bundle, "split": os.environ.get("WF_SPLIT", "train")} if bundle else {}
    if settings.get("split") == "holdout":
        raise RuntimeError("The holdout split is never served")
    return APMonthEnvironment(settings)


class WorldFoundryEnvironment(Environment[WorldFoundryAction, WorldFoundryObservation,
                                          WorldFoundryState]):
    # Each WebSocket session gets its own instance and its own in-memory episode state.
    SUPPORTS_CONCURRENT_SESSIONS = True

    def __init__(self, max_steps: int | None = None):
        super().__init__()
        self._env = _environment_factory()
        self._session = EnvironmentSession(
            self._env, max_steps=max_steps or int(os.environ.get("WF_MAX_STEPS", "400")))
        self._state = WorldFoundryState(bundle_id=os.environ.get("WF_BUNDLE"),
                                        split=os.environ.get("WF_SPLIT", "train"))

    def reset(self, seed: int | None = None, episode_id: str | None = None,
              **kwargs: Any) -> WorldFoundryObservation:
        seed = 0 if seed is None else int(seed)
        first = self._session.reset(seed)
        self._state = WorldFoundryState(episode_id=episode_id or str(uuid.uuid4()),
                                        step_count=0, bundle_id=self._state.bundle_id,
                                        split=self._state.split, seed=seed)
        return WorldFoundryObservation(instruction=first["instruction"], tools=first["tools"],
                                       done=False, reward=0.0)

    def step(self, action: WorldFoundryAction, timeout_s: float | None = None,
             **kwargs: Any) -> WorldFoundryObservation:
        if self._session.done:
            # OpenEnv's plain HTTP routes create a fresh instance per request; episodes
            # that span several steps need the WebSocket session (the EnvClient default).
            return WorldFoundryObservation(
                error="No active episode. Call reset first; for multi-step episodes use "
                      "the WebSocket session (EnvClient), not one-off HTTP calls.",
                done=True, reward=0.0)
        observation, reward, terminated, truncated, info = self._session.step(
            action.tool, action.arguments)
        self._state.step_count += 1
        self._state.truncated = truncated
        return WorldFoundryObservation(result=observation.get("result"),
                                       error=observation.get("error"),
                                       report=info.get("report"),
                                       done=terminated or truncated, reward=reward)

    @property
    def state(self) -> WorldFoundryState:
        return self._state


app = create_app(WorldFoundryEnvironment, WorldFoundryAction, WorldFoundryObservation,
                 env_name="worldfoundry_ap_month", state_cls=WorldFoundryState)
