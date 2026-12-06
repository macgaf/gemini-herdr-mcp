"""Concurrent stdio MCP transport supporting newline-delimited JSON, Content-Length, and cancellation."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import sys
import threading
from typing import Any, BinaryIO, Optional

from .mcp_protocol import McpDispatcher

logger = logging.getLogger("gemini_herdr_mcp")


def _is_instant_message(payload: Any) -> bool:
    """Identify notifications, handshakes, and pings that must bypass worker queues immediately."""
    if not isinstance(payload, dict):
        return False
    if "id" not in payload:
        return True
    method = payload.get("method")
    return method in (
        "initialize",
        "ping",
        "tools/list",
        "resources/list",
        "resources/templates/list",
        "prompts/list",
        "logging/setLevel",
    )


def run_stdio_server(
    dispatcher: McpDispatcher,
    *,
    stdin: Optional[BinaryIO] = None,
    stdout: Optional[BinaryIO] = None,
    max_workers: int = 8,
) -> int:
    """Serve MCP concurrently over stdin/stdout so slow tool calls never head-of-line block pings."""
    in_stream = stdin or sys.stdin.buffer
    out_stream = stdout or sys.stdout.buffer
    write_lock = threading.Lock()
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="herdr-stdio-worker"
    )
    pending_futures: list[concurrent.futures.Future[None]] = []

    def _dispatch_and_write(msg: Any, use_cl: bool) -> None:
        try:
            response = dispatcher.handle_message(msg)
            if response is not None:
                with write_lock:
                    _write_frame(out_stream, response, use_content_length=use_cl)
        except Exception as exc:
            logger.error("Unhandled stdio worker error: %s", exc)

    try:
        while True:
            line = in_stream.readline()
            if not line:
                break

            stripped = line.strip()
            if not stripped:
                continue

            use_content_length = False
            raw_json: bytes

            if stripped.lower().startswith(b"content-length:"):
                use_content_length = True
                try:
                    length = int(stripped.split(b":", 1)[1].strip())
                except ValueError:
                    logger.warning("Malformed Content-Length header: %r", stripped)
                    continue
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
                with write_lock:
                    _write_frame(out_stream, err_resp, use_content_length=use_content_length)
                continue

            # Prune completed futures periodically so long-lived stdio daemons never leak memory
            if len(pending_futures) > 32:
                pending_futures = [f for f in pending_futures if not f.done()]

            # Handle pings, initialize, tools/list, and notifications/cancelled inline with zero queuing
            if _is_instant_message(payload):
                _dispatch_and_write(payload, use_content_length)
            else:
                fut = pool.submit(_dispatch_and_write, payload, use_content_length)
                pending_futures.append(fut)
    finally:
        for fut in pending_futures:
            try:
                fut.result(timeout=5.0)
            except Exception:
                pass
        pool.shutdown(wait=False)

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
