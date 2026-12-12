# Serving WorldFoundry environments over OpenEnv

[OpenEnv](https://github.com/meta-pytorch/OpenEnv) is the environment standard backed by
Meta PyTorch and Hugging Face. Trainers such as TRL, TorchForge and verl talk to an
OpenEnv server with `reset()`, `step()` and `state()` over a WebSocket. This directory
packages the AP Month environment, loaded from a WorldFoundry bundle, as such a server.

## Run locally

```bash
pip install -e ".[openenv]"
WF_BUNDLE=bundles/acme-1.0.0 WF_SPLIT=train \
  uvicorn worldfoundry.integrations.openenv_env:app --port 8000
```

```python
from openenv.core.generic_client import GenericEnvClient

with GenericEnvClient(base_url="http://127.0.0.1:8000").sync() as env:
    first = env.reset(seed=3)                     # instruction + tool schemas
    step = env.step({"tool": "read_inbox", "arguments": {"unread_only": True}})
    final = env.step({"tool": "submit", "arguments": {}})
    print(final.reward, final.observation["report"]["score"])
```

Plain HTTP `POST /reset` and `POST /step` create a fresh environment per request, so
multi-step episodes must use the WebSocket session (the client above does).

## Configuration

| Variable | Meaning |
|---|---|
| `WF_BUNDLE` | Path to a bundle directory (verified by hash on start; expired bundles refuse to load) |
| `WF_SPLIT` | `train` or `eval`. `holdout` is refused: it is never served |
| `WF_MAX_STEPS` | Steps before an episode is truncated and graded (default 400) |

## Container

```bash
docker build -f deploy/openenv/Dockerfile -t worldfoundry-ap-month:1.0.0 .
docker run --rm -p 8000:8000 --read-only --tmpfs /tmp \
  -v /srv/bundles/acme-1.0.0:/bundle:ro -e WF_BUNDLE=/bundle worldfoundry-ap-month:1.0.0
```

Run one container per client bundle and split, mount the bundle read-only, and never put
two clients' bundles in one container. To publish to the Hugging Face Hub as an OpenEnv
Space, use `openenv push` from the OpenEnv CLI, and only for bundles whose manifest says
`third_party_use_allowed: true`.
