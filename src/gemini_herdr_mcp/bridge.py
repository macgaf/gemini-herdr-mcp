"""Sandbox-safe host IPC bridge over /private/tmp for Gemini for macOS Local MCP.

Gemini for macOS spawns Local MCP ('本地 MCP') processes inside an App Sandbox that:
1. Blocks reading user project folders such as ~/git_local/... (causing /bin/sh exit 126)
2. Blocks connecting to ~/.config/herdr/herdr.sock and 127.0.0.1 sockets (EPERM)
3. Allows executing /opt/homebrew/bin/* and reading/writing /private/tmp/*

When installed via install.sh:
- /opt/homebrew/bin/gemini-herdr-mcp is a standalone single-file zipapp executable.
- A lightweight launchd agent runs `gemini-herdr-mcp bridge` natively on the macOS host,
  watching /private/tmp/gemini-herdr-mcp-bridge-<uid>/ (mode 0700) and executing Herdr
  CLI & Unix-socket Event Tap operations outside the sandbox.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("gemini_herdr_mcp")


def default_bridge_dir(uid: Optional[int] = None) -> Path:
    effective_uid = os.getuid() if uid is None else uid
    base = Path("/private/tmp") if Path("/private/tmp").exists() else Path("/tmp")
    return base / f"gemini-herdr-mcp-bridge-{effective_uid}"


def _atomic_write_json(target: Path, payload: Dict[str, Any]) -> None:
    tmp = target.parent / f".{target.name}.{secrets.token_hex(4)}.tmp"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, target)


class HostBridgeClient:
    """Used inside the sandboxed stdio MCP server to forward tool calls to the host bridge."""

    def __init__(self, bridge_dir: Optional[Path] = None) -> None:
        self.bridge_dir = bridge_dir or default_bridge_dir()
        self.req_dir = self.bridge_dir / "requests"
        self.resp_dir = self.bridge_dir / "responses"
        self.heartbeat_file = self.bridge_dir / "heartbeat.json"

    def is_alive(self, *, max_age_sec: float = 12.0) -> bool:
        try:
            if not self.heartbeat_file.exists():
                return False
            st = self.heartbeat_file.stat()
            if st.st_uid != os.getuid():
                return False
            data = json.loads(self.heartbeat_file.read_text(encoding="utf-8"))
            ts = float(data.get("timestamp", 0.0))
            return (time.time() - ts) <= max_age_sec
        except Exception:
            return False

    def heartbeat_info(self) -> Optional[Dict[str, Any]]:
        try:
            if not self.heartbeat_file.exists():
                return None
            return json.loads(self.heartbeat_file.read_text(encoding="utf-8"))
        except Exception:
            return None

    def call_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not self.is_alive():
            return {
                "ok": False,
                "error": {
                    "code": "host_bridge_not_running",
                    "message": (
                        "Gemini Local MCP sandbox blocked direct access to ~/.config/herdr/herdr.sock "
                        "and the host bridge daemon is not running. Run "
                        "'/Users/macgaffin/git_local/gemini-herdr-mcp/install.sh' in Terminal once to "
                        "enable the background host bridge."
                    ),
                },
            }

        # Infer timeout from tool arguments when present (e.g. agent_prompt --wait / events_wait)
        arg_timeout = arguments.get("timeout_ms")
        effective_ms = int(arg_timeout) if isinstance(arg_timeout, int) and arg_timeout > 0 else (timeout_ms or 130_000)
        wait_sec = max(10.0, (effective_ms / 1000.0) + 10.0)

        req_id = f"{int(time.time() * 1000)}_{secrets.token_hex(8)}"
        req_file = self.req_dir / f"{req_id}.json"
        resp_file = self.resp_dir / f"{req_id}.json"

        self.req_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.resp_dir.mkdir(parents=True, mode=0o700, exist_ok=True)

        _atomic_write_json(
            req_file,
            {
                "id": req_id,
                "created_at": time.time(),
                "tool_name": tool_name,
                "arguments": arguments,
            },
        )

        deadline = time.monotonic() + wait_sec
        started = time.monotonic()
        try:
            while time.monotonic() < deadline:
                if resp_file.exists():
                    raw = resp_file.read_text(encoding="utf-8")
                    try:
                        resp_file.unlink()
                    except OSError:
                        pass
                    return json.loads(raw)
                elapsed = time.monotonic() - started
                time.sleep(0.015 if elapsed < 1.0 else 0.05)
        finally:
            try:
                if req_file.exists():
                    req_file.unlink()
            except OSError:
                pass

        return {
            "ok": False,
            "error": {
                "code": "bridge_timeout",
                "message": f"Timed out after {wait_sec:.1f}s waiting for host bridge response on tool '{tool_name}'.",
            },
        }


class HostBridgeDaemon:
    """Runs on the macOS host (outside Gemini sandbox) to execute Herdr tool requests."""

    def __init__(
        self,
        tool_executor: Callable[[str, Dict[str, Any]], Dict[str, Any]],
        *,
        bridge_dir: Optional[Path] = None,
        metadata: Optional[Dict[str, Any]] = None,
        poll_interval_sec: float = 0.015,
    ) -> None:
        self.tool_executor = tool_executor
        self.bridge_dir = bridge_dir or default_bridge_dir()
        self.req_dir = self.bridge_dir / "requests"
        self.resp_dir = self.bridge_dir / "responses"
        self.heartbeat_file = self.bridge_dir / "heartbeat.json"
        self.metadata = metadata or {}
        self.poll_interval_sec = poll_interval_sec
        self._stop_event = threading.Event()
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="herdr-bridge-worker"
        )
        self._in_flight: set[str] = set()
        self._lock = threading.Lock()

    def setup_dirs(self) -> None:
        self.bridge_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.bridge_dir, 0o700)
        self.req_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.resp_dir.mkdir(parents=True, mode=0o700, exist_ok=True)

    def stop(self) -> None:
        self._stop_event.set()
        self._pool.shutdown(wait=False)

    def write_heartbeat(self) -> None:
        payload = {
            "pid": os.getpid(),
            "uid": os.getuid(),
            "timestamp": round(time.time(), 3),
            **self.metadata,
        }
        _atomic_write_json(self.heartbeat_file, payload)

    def process_once(self) -> int:
        """Scan and claim pending request files; returns number of newly claimed requests."""
        claimed = 0
        try:
            entries = sorted(self.req_dir.iterdir())
        except OSError:
            return 0

        for entry in entries:
            name = entry.name
            if name.startswith(".") or not name.endswith(".json"):
                continue
            with self._lock:
                if name in self._in_flight:
                    continue
                self._in_flight.add(name)
            claimed += 1
            self._pool.submit(self._handle_request_file, entry)
        return claimed

    def _handle_request_file(self, req_file: Path) -> None:
        name = req_file.name
        try:
            try:
                st = req_file.stat()
                if st.st_uid != os.getuid():
                    req_file.unlink(missing_ok=True)
                    return
                req = json.loads(req_file.read_text(encoding="utf-8"))
                req_file.unlink(missing_ok=True)
            except FileNotFoundError:
                return
            except Exception as exc:
                logger.warning("Failed reading bridge request %s: %s", req_file, exc)
                req_file.unlink(missing_ok=True)
                return

            req_id = str(req.get("id", name[:-5]))
            tool_name = str(req.get("tool_name", ""))
            arguments = req.get("arguments") if isinstance(req.get("arguments"), dict) else {}

            result_envelope = self.tool_executor(tool_name, arguments)
            resp_file = self.resp_dir / f"{req_id}.json"
            _atomic_write_json(resp_file, result_envelope)
        finally:
            with self._lock:
                self._in_flight.discard(name)

    def _gc_stale_files(self, max_age_sec: float = 600.0) -> None:
        cutoff = time.time() - max_age_sec
        for folder in (self.req_dir, self.resp_dir):
            try:
                for f in folder.iterdir():
                    try:
                        if f.stat().st_mtime < cutoff:
                            f.unlink(missing_ok=True)
                    except OSError:
                        pass
            except OSError:
                pass

    def serve_forever(self) -> int:
        self.setup_dirs()
        last_hb = 0.0
        last_gc = time.time()
        logger.info("Host bridge daemon watching %s", self.bridge_dir)

        while not self._stop_event.is_set():
            now = time.time()
            if now - last_hb >= 2.0:
                try:
                    self.write_heartbeat()
                except Exception as exc:
                    logger.warning("Heartbeat write failed: %s", exc)
                last_hb = now

            if now - last_gc >= 60.0:
                self._gc_stale_files()
                last_gc = now

            self.process_once()
            self._stop_event.wait(self.poll_interval_sec)

        return 0
