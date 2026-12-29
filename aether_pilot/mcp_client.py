"""Lightweight stdio Model Context Protocol (MCP) client for Aether Pilot.

Inspired by ThinkFlowLab/openSkydive: lets Aether Pilot discover and invoke
external MCP server tools (filesystem, GitHub, browser, databases, etc.)
directly via JSON-RPC 2.0 instead of slow pixel-by-pixel clicking.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass, field
from typing import Any, Optional

from aether_pilot.config import MCPServerConfig
from aether_pilot.platform_utils import child_env


class MCPError(RuntimeError):
    """Raised when an MCP server connection or tool invocation fails."""


@dataclass(frozen=True)
class MCPToolSpec:
    server: str
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)


class MCPStdioClient:
    """Async JSON-RPC 2.0 client communicating with a local stdio MCP server."""

    # However many progress or log messages the server sends in between
    MAX_SECONDS = 300.0
    MAX_START_SECONDS = 60.0
    MAX_ANSWER_BYTES = 64 * 1024 * 1024

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._next_id = 1
        self._lock = asyncio.Lock()
        self.tools: list[MCPToolSpec] = []

    async def start(self) -> list[MCPToolSpec]:
        env = {**child_env(), **self.config.env}
        try:
            self._proc = await asyncio.create_subprocess_exec(
                # Resolve npx.cmd / uvx.exe etc., which CreateProcess cannot find by bare name
                shutil.which(self.config.command, path=env.get("PATH")) or self.config.command,
                *self.config.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,  # an undrained pipe would stall the server
                env=env,
                limit=1024 * 1024,
            )
            await self._request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "aether-pilot", "version": "1.0.0"},
                },
            )
            await self._notify("notifications/initialized", {})
            resp = await self._request("tools/list", {})
        except Exception as exc:
            await self.close()
            if isinstance(exc, MCPError):
                raise
            raise MCPError(f"Failed to start MCP server '{self.config.name}': {exc}") from exc

        raw_tools = resp.get("tools", []) if isinstance(resp, dict) else []
        self.tools = [
            MCPToolSpec(
                server=self.config.name,
                name=str(t.get("name", "")),
                description=str(t.get("description", "")),
                input_schema=dict(t.get("inputSchema", {})),
            )
            for t in raw_tools
            if isinstance(t, dict) and t.get("name")
        ]
        return self.tools

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        result = await self._request(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
        )
        if isinstance(result, dict) and "content" in result:
            parts = []
            for block in result["content"]:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                else:
                    parts.append(json.dumps(block))
            text = "\n".join(parts)[:2000]
            if result.get("isError"):
                raise MCPError(f"{self.config.name}.{tool_name} failed: {text}")
            return text
        return json.dumps(result)[:2000]

    async def close(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        self._proc = None

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise MCPError(f"MCP server '{self.config.name}' is not running.")
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        self._proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def _answer_server(self, msg: dict[str, Any]) -> None:
        """Servers may send requests of their own, with ids that can equal ours."""
        if msg.get("id") is None or self._proc is None or self._proc.stdin is None:
            return
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
        if msg["method"] == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        self._proc.stdin.write((json.dumps(reply) + "\n").encode("utf-8"))
        await self._proc.stdin.drain()

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise MCPError(f"MCP server '{self.config.name}' is not running.")

        async with self._lock:
            req_id = self._next_id
            self._next_id += 1
            payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            self._proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()
            limit = self.MAX_SECONDS if method == "tools/call" else self.MAX_START_SECONDS
            try:
                return await asyncio.wait_for(self._answer_to(req_id, method), limit)
            except asyncio.TimeoutError as exc:
                raise MCPError(
                    f"MCP server '{self.config.name}' did not finish within {limit:.0f} s ({method})."
                ) from exc
            except asyncio.CancelledError:  # the user pressed Stop
                if self._proc is not None and self._proc.stdin is not None:
                    note = {"jsonrpc": "2.0", "method": "notifications/cancelled",
                            "params": {"requestId": req_id}}  # fmt: skip
                    self._proc.stdin.write((json.dumps(note) + "\n").encode("utf-8"))
                raise

    async def _read_line(self) -> bytes:
        """The next message, however long: a screenshot easily fills several megabytes."""
        assert self._proc is not None and self._proc.stdout is not None
        parts: list[bytes] = []
        while True:
            try:
                parts.append(await self._proc.stdout.readuntil(b"\n"))
            except asyncio.IncompleteReadError as exc:  # the server ended
                parts.append(exc.partial)
            except asyncio.LimitOverrunError as exc:
                parts.append(await self._proc.stdout.readexactly(exc.consumed))
                if sum(map(len, parts)) > self.MAX_ANSWER_BYTES:
                    await self.close()  # the rest of it would be taken for the next answer
                    raise MCPError(f"MCP server '{self.config.name}' sent too much data.") from exc
                continue
            return b"".join(parts)

    async def _answer_to(self, req_id: int, method: str) -> Any:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            try:
                line = await asyncio.wait_for(self._read_line(), timeout=20.0)
            except asyncio.TimeoutError as exc:
                raise MCPError(
                    f"Timed out waiting for MCP server '{self.config.name}' ({method})."
                ) from exc
            if not line:
                raise MCPError(f"MCP server '{self.config.name}' closed stdout unexpectedly.")
            try:
                msg = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and "method" in msg:
                await self._answer_server(msg)
                continue
            if not isinstance(msg, dict) or msg.get("id") != req_id:
                continue
            if "error" in msg:
                raise MCPError(f"MCP error from '{self.config.name}': {msg['error']}")
            return msg.get("result")


class MCPManager:
    """Manages multiple configured MCP servers and exposes a unified tool prompt & dispatcher."""

    def __init__(self, servers: list[MCPServerConfig] | None = None) -> None:
        self._configs = [s for s in (servers or []) if s.enabled]
        self._clients: dict[str, MCPStdioClient] = {}

    async def start_all(self) -> list[MCPToolSpec]:
        all_tools: list[MCPToolSpec] = []
        errors: list[str] = []
        for cfg in self._configs:
            client = MCPStdioClient(cfg)
            try:
                tools = await client.start()
            except MCPError as exc:
                errors.append(str(exc))  # one broken server must not disable the others
                continue
            self._clients[cfg.name] = client
            all_tools.extend(tools)
        if errors:
            raise MCPError("; ".join(errors))
        return all_tools

    def format_tools_prompt(self) -> str:
        lines: list[str] = []
        for client in self._clients.values():
            for tool in client.tools:
                props = tool.input_schema.get("properties", {}) if isinstance(tool.input_schema, dict) else {}
                arg_names = ", ".join(props.keys()) if isinstance(props, dict) and props else ""
                args_hint = f" (args: {arg_names})" if arg_names else ""
                desc = f" — {tool.description}" if tool.description else ""
                lines.append(f"- server='{tool.server}', tool='{tool.name}'{args_hint}{desc}")
        return "\n".join(lines)

    async def call(self, server: str, tool: str, arguments: dict[str, Any]) -> str:
        client = self._clients.get(server)
        if client is None:
            raise MCPError(f"MCP server '{server}' is not connected.")
        return await client.call_tool(tool, arguments)

    async def close_all(self) -> None:
        for client in list(self._clients.values()):
            await client.close()
        self._clients.clear()
