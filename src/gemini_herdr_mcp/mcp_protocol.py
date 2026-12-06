"""MCP JSON-RPC 2.0 protocol dispatcher with compact responses, cancellation, and sandbox bridge."""

from __future__ import annotations

import json
import logging
import os
import threading
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__
from .bridge import DEFAULT_OUTPUT_MAX_CHARS, HostBridgeClient, clamp_output_text
from .cli_runner import ACTIVE_CANCEL_EVENT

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


def _bound_dict_outputs(payload: Dict[str, Any], max_chars: int = DEFAULT_OUTPUT_MAX_CHARS) -> Dict[str, Any]:
    """Ensure large string fields ('text', 'output', 'recent_screen') stay bounded inside MCP frames."""
    updated: Optional[Dict[str, Any]] = None
    for key in ("text", "output", "recent_screen"):
        val = payload.get(key)
        if isinstance(val, str) and len(val) > max_chars:
            if updated is None:
                updated = dict(payload)
            clamped, was_trunc, total_len = clamp_output_text(val, max_chars=max_chars)
            updated[key] = clamped
            updated[f"{key}_truncated"] = was_trunc
            updated[f"{key}_total_chars"] = total_len
    return updated if updated is not None else payload


def _build_compact_content_text(output: Dict[str, Any]) -> str:
    """Avoid duplicating multi-kilobyte terminal transcripts in both content[0].text and structuredContent."""
    raw = json.dumps(output, ensure_ascii=False, separators=(",", ":"))
    if len(raw) <= 2_048:
        return raw

    # When structuredContent already carries the full payload, emit a compact summary in content[0].text
    # (or pure text when the dict is a simple {"ok": True, "text": "..."} read envelope) so wire size
    # does not double across long sessions.
    if set(output.keys()) <= {"ok", "text", "text_truncated", "text_total_chars"} and isinstance(
        output.get("text"), str
    ):
        return output["text"]

    summary: Dict[str, Any] = {}
    for k, v in output.items():
        if k in ("output", "text", "recent_screen") and isinstance(v, str) and len(v) > 1_200:
            summary[k] = v[-1_200:]
            summary[f"{k}_summary_note"] = f"tail 1200 of {len(v)} chars (full field in structuredContent)"
        else:
            summary[k] = v
    return json.dumps(summary, ensure_ascii=False, separators=(",", ":"))


class McpDispatcher:
    """Concurrent-safe JSON-RPC 2.0 MCP request router with cancellation tracking."""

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
            "For long-running agent or shell tasks, dispatch with wait=false (herdr_delegate_agent or herdr_run_shell) "
            "and watch completion locally via 'gemini-herdr-mcp watch-agent' or 'gemini-herdr-mcp watch-shell'."
        )
        self._all_tools = list(tools)
        self._tool_map: Dict[str, ToolDefinition] = {
            t.name: t
            for t in self._all_tools
            if (not read_only_mode or t.read_only)
        }
        self._cancel_lock = threading.Lock()
        self._active_requests: Dict[Any, threading.Event] = {}

    @property
    def visible_tools(self) -> List[ToolDefinition]:
        return [t for t in self._all_tools if t.name in self._tool_map]

    def negotiate_version(self, requested: Optional[str]) -> str:
        if requested and requested in SUPPORTED_PROTOCOL_VERSIONS:
            return requested
        return DEFAULT_PROTOCOL_VERSION

    def cancel_request(self, request_id: Any) -> bool:
        with self._cancel_lock:
            ev = self._active_requests.get(request_id)
            if ev is not None:
                ev.set()
                return True
        return False

    def execute_tool_direct(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Execute a tool directly on this process (used by both direct mode and HostBridgeDaemon)."""
        tool = self._tool_map.get(tool_name)
        if tool is None:
            return {
                "ok": False,
                "error": {"code": "unknown_tool", "message": f"Unknown tool: {tool_name}"},
            }
        max_chars = int(arguments.get("max_chars") or DEFAULT_OUTPUT_MAX_CHARS)
        token = ACTIVE_CANCEL_EVENT.set(cancel_event)
        try:
            out = tool.handler(arguments)
            norm = out if isinstance(out, dict) else {"ok": True, "text": str(out)}
            return _bound_dict_outputs(norm, max_chars=max_chars)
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
        finally:
            ACTIVE_CANCEL_EVENT.reset(token)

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
            if method == "notifications/cancelled" and isinstance(params, dict):
                target_id = params.get("requestId")
                if target_id is not None:
                    self.cancel_request(target_id)
            logger.debug("Received MCP notification: %s", method)
            return None

        if not isinstance(params, dict):
            return self._error(req_id, -32602, "Invalid params: expected JSON object")

        cancel_ev = threading.Event()
        with self._cancel_lock:
            self._active_requests[req_id] = cancel_ev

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
                resp = self._handle_tools_call(req_id, params, cancel_ev)
                if cancel_ev.is_set():
                    return None
                return resp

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
        finally:
            with self._cancel_lock:
                self._active_requests.pop(req_id, None)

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

    def _format_tool_output(
        self,
        req_id: Any,
        output: Any,
        *,
        max_chars: int = DEFAULT_OUTPUT_MAX_CHARS,
    ) -> Dict[str, Any]:
        if isinstance(output, dict):
            bounded = _bound_dict_outputs(output, max_chars=max_chars)
            is_err = bounded.get("ok") is False
            text = _build_compact_content_text(bounded)
            result_payload: Dict[str, Any] = {
                "content": [{"type": "text", "text": text}],
                "isError": is_err,
                "structuredContent": bounded,
            }
            return self._result(req_id, result_payload)

        clamped_str, _, _ = clamp_output_text(str(output), max_chars=max_chars)
        return self._result(
            req_id,
            {
                "content": [{"type": "text", "text": clamped_str}],
                "isError": False,
            },
        )

    def _handle_tools_call(
        self,
        req_id: Any,
        params: Dict[str, Any],
        cancel_ev: threading.Event,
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

        max_chars = int(arguments.get("max_chars") or DEFAULT_OUTPUT_MAX_CHARS)

        if self._should_prefer_bridge(tool_name) and self.bridge_client is not None:
            bridged = self.bridge_client.call_tool(
                tool_name, arguments, cancel_event=cancel_ev
            )
            return self._format_tool_output(req_id, bridged, max_chars=max_chars)

        token = ACTIVE_CANCEL_EVENT.set(cancel_ev)
        try:
            output = tool.handler(arguments)
            if (
                self.bridge_client is not None
                and isinstance(output, dict)
                and output.get("ok") is False
                and _is_sandbox_permission_error(output)
                and self.bridge_client.is_alive()
            ):
                output = self.bridge_client.call_tool(
                    tool_name, arguments, cancel_event=cancel_ev
                )
            return self._format_tool_output(req_id, output, max_chars=max_chars)
        except Exception as exc:
            if self.bridge_client is not None and _is_sandbox_permission_error(exc):
                bridged = self.bridge_client.call_tool(
                    tool_name, arguments, cancel_event=cancel_ev
                )
                return self._format_tool_output(req_id, bridged, max_chars=max_chars)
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
            return self._format_tool_output(req_id, err_body, max_chars=max_chars)
        finally:
            ACTIVE_CANCEL_EVENT.reset(token)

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
