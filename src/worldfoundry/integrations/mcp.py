"""Expose an existing *local* WorldFoundry episode to any MCP-compatible agent.

The MCP process runs with the permissions of the developer who starts it.
It never writes to customer systems or opens a public network endpoint.
Install with: pip install "worldfoundry[mcp]"
"""
from __future__ import annotations

import argparse
from typing import Any

from ..client import WorldFoundry


def describe_episode(client: WorldFoundry, episode_id: str) -> dict[str, Any]:
    """What an agent needs to start: instructions and typed action specs.

    Only the public task description is returned, never the episode state,
    so evaluator-side ground truth cannot reach the agent through MCP.
    """
    episode = client.get(episode_id)
    env = client._make_environment(  # same-package engine access
        client._environment_config(episode.environment, episode.environment_config))
    return {"instruction": episode.instruction, "status": episode.status,
            "actions": [spec.to_dict() for spec in env.actions()]}


def create_server(client: WorldFoundry, episode_id: str) -> Any:
    """Return a FastMCP stdio server bound to a single persistent episode."""
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError('MCP support requires pip install "worldfoundry[mcp]"') from exc
    client.get(episode_id)  # Reject missing episodes when binding, not during first tool call.
    server = FastMCP("worldfoundry")

    @server.tool()
    def worldfoundry_actions() -> list[str]:
        """List the available actions in the current simulation."""
        return client.available_actions(episode_id)

    @server.tool()
    def worldfoundry_describe() -> dict[str, Any]:
        """Task instructions plus every action's description and parameter schema."""
        return describe_episode(client, episode_id)

    @server.tool()
    def worldfoundry_action(action: str,
                            parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        """Perform a simulated action; never call a live customer application."""
        return client.act(episode_id, action, **(parameters or {})).to_dict()

    @server.tool()
    def worldfoundry_submit() -> dict[str, Any]:
        """Finish and grade this simulation against its checks."""
        return client.submit(episode_id).to_dict()

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Bind one WorldFoundry episode to an MCP server")
    parser.add_argument("--episode", required=True, help="An existing local episode ID")
    parser.add_argument("--home", help="Local WorldFoundry state directory")
    args = parser.parse_args(argv)
    server = create_server(WorldFoundry.local(args.home), args.episode)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
