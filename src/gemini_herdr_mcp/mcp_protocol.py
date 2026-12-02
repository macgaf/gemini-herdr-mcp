"""MCP JSON-RPC 2.0 protocol dispatcher with multi-version negotiation and sandbox bridge."""

from __future__ import annotations

import json
import logging
import os
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__
from .bridge import HostBridgeClient

logger = logging.getLogger("gemini_herdr_mcp")

SUPPORTED_PROTOCOL_VERSIONS: Tuple[str, ...] = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = "2025-03-26"


class ToolDefinition:
    """Represents a single MCP tool with Gemini-compatible flat JSON Schema."""

    def __init__(
        self,
        *,
        name: str,
        title: str,
        description: str,
        input_schema: Dict[str, Any],
        handler: Callable[[Dict[str, Any]], Any],
        read_only: bool = False,
        destructive: bool = False,
        idempotent: bool = False,
        open_world: bool = False,
    ) -> None:
        self.name = name
        self.title = title
        self.description = description
        self.input_schema = input_schema
        self.handler = handler
        self.read_only = read_only
        self.destructive = destructive
        self.idempotent = idempotent
        self.open_world = open_world

    def to_mcp_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": self.destructive,
                "idempotentHint": self.idempotent,
                "openWorldHint": self.open_world,
            },
        }


def _is_sandbox_permission_error(output_or_exc: Any) -> bool:
    """Detect macOS App Sandbox EPERM errors when accessing ~/.config/herdr/herdr.sock."""
    text = (
        json.dumps(output_or_exc, ensure_ascii=False)
        if isinstance(output_or_exc, dict)
        else str(output_or_exc)
    ).lower()
    return (
        "operation not permitted" in text
        or "permissiondenied" in text
        or "permission denied" in text
    )


class McpDispatcher:
    """Stateless/session-compatible JSON-RPC 2.0 MCP request router."""

    def __init__(
        self,
        tools: List[ToolDefinition],
        *,
        server_name: str = "gemini-herdr-mcp",
        server_version: str = __version__,
        instructions: Optional[str] = None,
        read_only_mode: bool = False,
        socket_path: Optional[Path] = None,
        bridge_client: Optional[HostBridgeClient] = None,
        enable_bridge_fallback: bool = True,
    ) -> None:
        self.server_name = server_name
        self.server_version = server_version
        self.read_only_mode = read_only_mode
        self.socket_path = socket_path
        self.bridge_client = bridge_client or (HostBridgeClient() if enable_bridge_fallback else None)
        self.instructions = instructions or (
            "Control and inspect local Herdr workspaces, tabs, panes, coding agents, and live lifecycle events. "
            "Prefer workspace_list / agent_list for discovery, agent_prompt (or agent_dispatch_and_read) to delegate tasks "
            "to idle agents, and agent_read (with source='recent-unwrapped') to inspect terminal output."
        )
        self._all_tools = list(tools)
        self._tool_map: Dict[str, ToolDefinition] = {
            t.name: t
            for t in self._all_tools
            if (not read_only_mode or t.read_only)
        }

    @property
    def visible_tools(self) -> List[ToolDefinition]:
        return [t for t in self._all_tools if t.name in self._tool_map]

    def negotiate_version(self, requested: Optional[str]) -> str:
        if requested and requested in SUPPORTED_PROTOCOL_VERSIONS:
            return requested
        return DEFAULT_PROTOCOL_VERSION

    def execute_tool_direct(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a tool directly on this process (used by both direct mode and HostBridgeDaemon)."""
        tool = self._tool_map.get(tool_name)
        if tool is None:
            return {
                "ok": False,
                "error": {"code": "unknown_tool", "message": f"Unknown tool: {tool_name}"},
            }
        try:
            out = tool.handler(arguments)
            return out if isinstance(out, dict) else {"ok": True, "text": str(out)}
        except Exception as exc:
            if hasattr(exc, "to_dict"):
                return exc.to_dict()
            return {
                "ok": False,
                "error": {
                    "code": getattr(exc, "code", "tool_execution_error"),
                    "message": str(exc),
                },
            }

    def handle_message(self, payload: Any) -> Optional[Any]:
        """Process a single JSON-RPC message or batch; returns None for pure notifications."""
        if isinstance(payload, list):
            if not payload:
                return self._error(None, -32600, "Invalid Request: empty batch")
            responses = []
            for item in payload:
                resp = self._handle_single(item)
                if resp is not None:
                    responses.append(resp)
            return responses if responses else None
        return self._handle_single(payload)

    def _handle_single(self, msg: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self._error(
                msg.get("id") if isinstance(msg, dict) else None,
                -32600,
                "Invalid JSON-RPC 2.0 message",
            )

        method = msg.get("method")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if not isinstance(method, str):
            return self._error(req_id, -32600, "Missing or invalid method")

        if not has_id:
            logger.debug("Received MCP notification: %s", method)
            return None

        if not isinstance(params, dict):
            return self._error(req_id, -32602, "Invalid params: expected JSON object")

        try:
            if method == "initialize":
                client_version = params.get("protocolVersion")
                negotiated = self.negotiate_version(
                    client_version if isinstance(client_version, str) else None
                )
                return self._result(
                    req_id,
                    {
                        "protocolVersion": negotiated,
                        "capabilities": {
                            "tools": {"listChanged": False},
                        },
                        "serverInfo": {
                            "name": self.server_name,
                            "version": self.server_version,
                        },
                        "instructions": self.instructions,
                    },
                )

            if method == "ping":
                return self._result(req_id, {})

            if method == "tools/list":
                return self._result(
                    req_id,
                    {"tools": [t.to_mcp_dict() for t in self.visible_tools]},
                )

            if method == "tools/call":
                return self._handle_tools_call(req_id, params)

            if method == "resources/list":
                return self._result(req_id, {"resources": []})

            if method == "resources/templates/list":
                return self._result(req_id, {"resourceTemplates": []})

            if method == "prompts/list":
                return self._result(req_id, {"prompts": []})

            if method == "logging/setLevel":
                level_name = str(params.get("level", "info")).upper()
                lvl = getattr(logging, level_name, logging.INFO)
                logger.setLevel(lvl)
                return self._result(req_id, {})

            return self._error(req_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            logger.error("Unhandled error in MCP method %s: %s\n%s", method, exc, traceback.format_exc())
            return self._error(req_id, -32603, f"Internal error: {exc}")

    def _should_prefer_bridge(self, tool_name: str) -> bool:
        """Route directly to host bridge when running inside a sandbox that hides herdr.sock."""
        if self.bridge_client is None or self.socket_path is None:
            return False
        if not self.bridge_client.is_alive():
            return False
        try:
            return not os.access(str(self.socket_path), os.R_OK | os.W_OK)
        except OSError:
            return True

    def _format_tool_output(self, req_id: Any, output: Any) -> Dict[str, Any]:
        is_err = isinstance(output, dict) and output.get("ok") is False
        text = (
            output
            if isinstance(output, str)
            else json.dumps(output, ensure_ascii=False, indent=2)
        )
        result_payload: Dict[str, Any] = {
            "content": [{"type": "text", "text": text}],
            "isError": is_err,
        }
        if isinstance(output, dict):
            result_payload["structuredContent"] = output
        return self._result(req_id, result_payload)

    def _handle_tools_call(
        self, req_id: Any, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return self._error(req_id, -32602, "Missing tool 'name' in tools/call")

        tool = self._tool_map.get(tool_name)
        if tool is None:
            if self.read_only_mode and any(t.name == tool_name for t in self._all_tools):
                ro_err = {
                    "ok": False,
                    "error": {
                        "code": "read_only_mode",
                        "message": f"Tool '{tool_name}' is disabled because server is running in --read-only mode.",
                    },
                }
                return self._format_tool_output(req_id, ro_err)
            return self._error(req_id, -32602, f"Unknown tool: {tool_name}")

        raw_args = params.get("arguments")
        if raw_args is None:
            arguments: Dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            arguments = raw_args
        else:
            return self._error(req_id, -32602, "Invalid tool 'arguments': expected JSON object")

        if self._should_prefer_bridge(tool_name) and self.bridge_client is not None:
            bridged = self.bridge_client.call_tool(tool_name, arguments)
            return self._format_tool_output(req_id, bridged)

        try:
            output = tool.handler(arguments)
            if (
                self.bridge_client is not None
                and isinstance(output, dict)
                and output.get("ok") is False
                and _is_sandbox_permission_error(output)
                and self.bridge_client.is_alive()
            ):
                output = self.bridge_client.call_tool(tool_name, arguments)
            return self._format_tool_output(req_id, output)
        except Exception as exc:
            if self.bridge_client is not None and _is_sandbox_permission_error(exc):
                bridged = self.bridge_client.call_tool(tool_name, arguments)
                return self._format_tool_output(req_id, bridged)
            err_body = (
                exc.to_dict()
                if hasattr(exc, "to_dict")
                else {
                    "ok": False,
                    "error": {
                        "code": getattr(exc, "code", "tool_execution_error"),
                        "message": str(exc),
                    },
                }
            )
            return self._format_tool_output(req_id, err_body)

    @staticmethod
    def _result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
