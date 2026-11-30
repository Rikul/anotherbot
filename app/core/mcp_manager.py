"""MCP (Model Context Protocol) servers: connections, tool discovery and tool calls."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastmcp import Client
from fastmcp.client import StdioTransport

from ..infra.app_logging import log
from ..infra.helpers import trunc_str_with_ellipsis
from .tool import MAX_TOOL_RESULT_LENGTH
from .. import config


async def initialize_mcp() -> None:
    """Load mcp_servers.json and connect the module-level ``mcp_manager``."""
    mcp_config_path = Path(config.PROJECT_HOME) / "mcp_servers.json"
    if not mcp_config_path.exists():
        return
    try:
        with open(mcp_config_path, encoding="utf-8") as f:
            data = json.load(f)
    except (
        OSError,
        ValueError,
    ) as e:  # ValueError covers JSONDecodeError/UnicodeDecodeError
        log.error("Failed to load mcp_servers.json: %s", e)
        return

    if not isinstance(data, dict):
        log.error("mcp_servers.json must contain a JSON object at the top level.")
        return

    mcp_servers = data.get("mcpServers")
    if not mcp_servers:
        return
    if not isinstance(mcp_servers, dict):
        log.error(
            "mcp_servers.json: 'mcpServers' must be a JSON object "
            "mapping server names to configs."
        )
        return

    log.info("Initializing %s MCP server(s)...", len(mcp_servers))
    try:
        await mcp_manager.initialize(mcp_servers)
    except Exception as e:  # pylint: disable=broad-exception-caught  # MCP is optional; never block startup
        log.error("Failed to initialize MCP servers: %s", e)


class MCPManager:
    """Owns persistent FastMCP client connections and their tool catalogs."""

    _SEP = "__"

    def __init__(self) -> None:
        self._clients: dict[str, Client] = {}
        self._specs: dict[str, dict] = {}
        self._server_configs: dict[str, dict] = {}

    async def initialize(self, mcp_servers: dict[str, dict]) -> None:
        """Connect every enabled server in ``mcp_servers`` concurrently and collect their tools."""
        self._server_configs = dict(mcp_servers)
        await asyncio.gather(
            *(
                self._connect_server(n, c)
                for n, c in mcp_servers.items()
                if not c.get("disabled")
            )
        )

    async def _connect_server(self, name: str, cfg: dict) -> None:
        if self._SEP in name:
            log.error(
                "MCP server '%s': invalid name — must not contain '%s'.",
                name,
                self._SEP,
            )
            return
        try:
            client = self._build_client(cfg)
        except Exception as e:  # pylint: disable=broad-exception-caught  # one bad server must not stop the rest
            log.error("MCP server '%s': invalid config — %s", name, e)
            return
        # The connection stays open until shutdown(), so the context manager is
        # entered/exited by hand instead of with ``async with``.
        try:
            await client.__aenter__()  # pylint: disable=unnecessary-dunder-call
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.error("MCP server '%s': failed to connect — %s", name, e)
            return
        try:
            tools = await client.list_tools()
            for tool in tools:
                namespaced = f"{name}{self._SEP}{tool.name}"
                self._specs[namespaced] = self._to_openai_spec(namespaced, tool)
            self._clients[name] = client
            log.info(
                "MCP server '%s': connected, %s tool(s) discovered", name, len(tools)
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            log.error("MCP server '%s': failed to initialize — %s", name, e)
            try:
                await client.__aexit__(None, None, None)
            except Exception:  # pylint: disable=broad-exception-caught  # best-effort cleanup
                pass

    def _build_client(self, cfg: dict) -> Client:
        if "url" in cfg:
            return Client(cfg["url"])
        command = cfg["command"]
        args = cfg.get("args", [])
        env = cfg.get("env")
        cwd = cfg.get("cwd")
        return Client(StdioTransport(command=command, args=args, env=env, cwd=cwd))

    def _to_openai_spec(self, namespaced_name: str, tool) -> dict:
        return {
            "type": "function",
            "function": {
                "name": namespaced_name,
                "description": tool.description or "",
                "parameters": tool.inputSchema or {"type": "object", "properties": {}},
            },
        }

    def get_tool_specs(self, include_optional: bool = True) -> list[dict]:
        """Return OpenAI tool specs for every discovered MCP tool (``server__tool`` names).

        With ``include_optional=False``, leave out the tools of servers marked
        ``"optional": true`` (the ``mcp:*`` wildcard; ``mcp:<server>`` still
        gets them).
        """
        if include_optional:
            return list(self._specs.values())
        optional = {
            f"{n}{self._SEP}"
            for n, cfg in self._server_configs.items()
            if cfg.get("optional")
        }
        return [
            spec
            for k, spec in self._specs.items()
            if not any(k.startswith(prefix) for prefix in optional)
        ]

    def get_server_status(self) -> list[dict]:
        """Return one status dict per configured server.

        Keys: ``name``, ``connected``, ``disabled``, ``optional``,
        ``transport``, ``target``, ``tool_count``.
        """
        result = []
        for name, cfg in self._server_configs.items():
            prefix = f"{name}{self._SEP}"
            tool_count = sum(1 for k in self._specs if k.startswith(prefix))
            transport = "url" if "url" in cfg else "stdio"
            target = cfg.get("url") or cfg.get("command", "?")
            result.append(
                {
                    "name": name,
                    "connected": name in self._clients,
                    "disabled": bool(cfg.get("disabled")),
                    "optional": bool(cfg.get("optional")),
                    "transport": transport,
                    "target": target,
                    "tool_count": tool_count,
                }
            )
        return result

    def get_tools_for_server(self, server_name: str) -> list[dict]:
        """Return the tool specs of one server."""
        prefix = f"{server_name}{self._SEP}"
        return [spec for k, spec in self._specs.items() if k.startswith(prefix)]

    def is_mcp_tool(self, tool_name: str) -> bool:
        """True if ``tool_name`` is a namespaced MCP tool (``server__tool``)."""
        return tool_name in self._specs

    async def call_tool(self, tool_name: str, tool_args: dict) -> str:
        """Call an MCP tool by its namespaced name; errors are returned as text for the model."""
        server_name, sep, bare_name = tool_name.partition(self._SEP)
        if not sep:
            return (
                f"Error: MCP tool '{tool_name}' is not namespaced with '{self._SEP}'."
            )
        client = self._clients.get(server_name)
        if client is None:
            return f"Error: MCP server '{server_name}' is not connected."
        try:
            result = await client.call_tool(bare_name, tool_args)
            return self._result_to_str(result)
        except Exception as e:  # pylint: disable=broad-exception-caught  # error goes back to the model
            log.error("MCP tool call failed [%s]: %s", tool_name, e)
            return f"Error calling MCP tool {tool_name}: {e}"

    def _result_to_str(self, result) -> str:
        try:
            content = getattr(result, "content", None)
            if content:
                texts = [getattr(part, "text", None) for part in content]
                texts = [t for t in texts if t is not None]
                if texts:
                    return trunc_str_with_ellipsis(
                        MAX_TOOL_RESULT_LENGTH, "\n".join(map(str, texts))
                    )

            data = getattr(result, "data", None)
            if data is not None:
                return trunc_str_with_ellipsis(MAX_TOOL_RESULT_LENGTH, json.dumps(data))
        except (
            TypeError,
            ValueError,
        ):  # data not JSON-serialisable: fall back to str()
            pass
        return trunc_str_with_ellipsis(MAX_TOOL_RESULT_LENGTH, str(result))

    async def shutdown(self) -> None:
        """Close every server connection and forget all tools."""
        for name, client in self._clients.items():
            try:
                await client.__aexit__(None, None, None)
                log.info("MCP server '%s': disconnected", name)
            except Exception as e:  # pylint: disable=broad-exception-caught  # keep closing the others
                log.warning("MCP server '%s': error during shutdown — %s", name, e)
        self._clients.clear()
        self._specs.clear()
        self._server_configs.clear()


mcp_manager = MCPManager()
