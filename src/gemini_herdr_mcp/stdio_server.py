"""Stdio MCP transport supporting both newline-delimited JSON and Content-Length framing."""

from __future__ import annotations

import json
import logging
import sys
from typing import BinaryIO, Optional

from .mcp_protocol import McpDispatcher

logger = logging.getLogger("gemini_herdr_mcp")


def run_stdio_server(
    dispatcher: McpDispatcher,
    *,
    stdin: Optional[BinaryIO] = None,
    stdout: Optional[BinaryIO] = None,
) -> int:
    """Serve MCP over stdin/stdout without polluting stdout with logs."""
    in_stream = stdin or sys.stdin.buffer
    out_stream = stdout or sys.stdout.buffer

    while True:
        line = in_stream.readline()
        if not line:
            break

        stripped = line.strip()
        if not stripped:
            continue

        use_content_length = False
        raw_json: bytes

        # Gracefully accept Content-Length headers if a client sends LSP-style framing,
        # while defaulting to MCP standard newline-delimited JSON-RPC.
        if stripped.lower().startswith(b"content-length:"):
            use_content_length = True
            try:
                length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                logger.warning("Malformed Content-Length header: %r", stripped)
                continue
            # Consume remaining headers up to blank line
            while True:
                hdr = in_stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            raw_json = in_stream.read(length)
            if not raw_json:
                break
        else:
            raw_json = stripped

        try:
            payload = json.loads(raw_json.decode("utf-8"))
        except Exception as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            _write_frame(out_stream, err_resp, use_content_length=use_content_length)
            continue

        response = dispatcher.handle_message(payload)
        if response is not None:
            _write_frame(out_stream, response, use_content_length=use_content_length)

    return 0


def _write_frame(
    out_stream: BinaryIO, payload: object, *, use_content_length: bool = False
) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        out_stream.write(header + encoded)
    else:
        out_stream.write(encoded + b"\n")
    out_stream.flush()
