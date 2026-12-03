"""Sandbox-safe host IPC bridge and real-time agent state mirror over /private/tmp.

Gemini for macOS spawns Local MCP ('本地 MCP') processes inside an App Sandbox that:
1. Blocks reading user project folders such as ~/git_local/... (causing /bin/sh exit 126)
2. Blocks connecting to ~/.config/herdr/herdr.sock and 127.0.0.1 sockets (EPERM)
3. Allows executing /opt/homebrew/bin/* and reading/writing /private/tmp/*

When installed via install.sh:
- /opt/homebrew/bin/gemini-herdr-mcp is a standalone single-file zipapp executable.
- A lightweight launchd agent runs `gemini-herdr-mcp bridge` natively on the macOS host,
  watching /private/tmp/gemini-herdr-mcp-bridge-<uid>/ (mode 0700), executing Herdr CLI
  requests outside the sandbox, and mirroring live `pane_agent_status_changed` events to
  `/private/tmp/gemini-herdr-mcp-bridge-<uid>/agents.json` for zero-MCP-timeout watching.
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
from typing import Any, Callable, Dict, Iterable, Optional, Set

logger = logging.getLogger("gemini_herdr_mcp")


def default_bridge_dir(uid: Optional[int] = None) -> Path:
    effective_uid = os.getuid() if uid is None else uid
    base = Path("/private/tmp") if Path("/private/tmp").exists() else Path("/tmp")
    return base / f"gemini-herdr-mcp-bridge-{effective_uid}"


def default_agent_state_file(bridge_dir: Optional[Path] = None) -> Path:
    return (bridge_dir or default_bridge_dir()) / "agents.json"


def _atomic_write_json(target: Path, payload: Dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp = target.parent / f".{target.name}.{secrets.token_hex(4)}.tmp"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, target)


class AgentStateMirror:
    """Maintains an atomically updated `/private/tmp/.../agents.json` mirror from Herdr events."""

    def __init__(
        self,
        *,
        bridge_dir: Optional[Path] = None,
        fetch_agents: Optional[Callable[[], Dict[str, Any]]] = None,
    ) -> None:
        self.bridge_dir = bridge_dir or default_bridge_dir()
        self.state_file = default_agent_state_file(self.bridge_dir)
        self._fetch_agents = fetch_agents
        self._lock = threading.Lock()
        self._agents_by_pane: Dict[str, Dict[str, Any]] = {}
        self._latest_seq: int = 0
        self._tap_connected: bool = False
        self._refresh_pending = threading.Event()

    def refresh_from_herdr(self) -> bool:
        """Seed or resync the mirror from `herdr agent list`."""
        if self._fetch_agents is None:
            return False
        try:
            resp = self._fetch_agents()
        except Exception as exc:
            logger.debug("AgentStateMirror refresh failed: %s", exc)
            return False

        res = resp.get("result") if isinstance(resp, dict) else None
        agents = res.get("agents") if isinstance(res, dict) else None
        if not isinstance(agents, list):
            return False

        now = round(time.time(), 3)
        with self._lock:
            fresh: Dict[str, Dict[str, Any]] = {}
            for ag in agents:
                if not isinstance(ag, dict) or not ag.get("pane_id"):
                    continue
                pid = str(ag["pane_id"])
                status = str(ag.get("agent_status") or ag.get("status") or "unknown")
                prev = self._agents_by_pane.get(pid)
                # Preserve existing updated_at if status hasn't changed so --after-ts stays accurate
                prev_status = prev.get("agent_status") if prev else None
                updated_at = (
                    prev.get("updated_at", now)
                    if prev is not None and prev_status == status
                    else now
                )
                fresh[pid] = {
                    "pane_id": pid,
                    "name": ag.get("name"),
                    "agent": ag.get("agent") or ag.get("kind"),
                    "agent_status": status,
                    "cwd": ag.get("cwd") or ag.get("foreground_cwd"),
                    "updated_at": updated_at,
                }
            self._agents_by_pane = fresh
            self._flush_locked(now)
        return True

    def on_event(self, record: Dict[str, Any]) -> None:
        """Instant event-driven update callback invoked by HerdrEventTap."""
        ev_name = str(record.get("event") or "")
        seq = int(record.get("seq") or 0)
        ts = float(record.get("timestamp") or time.time())
        data = record.get("data") if isinstance(record.get("data"), dict) else {}

        with self._lock:
            if seq > self._latest_seq:
                self._latest_seq = seq

            if ev_name == "tap_connected":
                self._tap_connected = True
                self._refresh_pending.set()
                self._flush_locked(ts)
                return

            if ev_name == "tap_disconnected":
                self._tap_connected = False
                self._flush_locked(ts)
                return

            if ev_name == "pane_agent_status_changed":
                pid = str(data.get("pane_id") or "").strip()
                status = str(data.get("agent_status") or "").strip()
                if pid and status:
                    entry = dict(self._agents_by_pane.get(pid, {"pane_id": pid}))
                    if data.get("agent"):
                        entry["agent"] = data.get("agent")
                    if data.get("name"):
                        entry["name"] = data.get("name")
                    entry["agent_status"] = status
                    entry["updated_at"] = round(ts, 3)
                    entry["seq"] = seq
                    self._agents_by_pane[pid] = entry
                    self._flush_locked(ts)
                return

            if ev_name == "pane_closed":
                pid = str(data.get("pane_id") or "").strip()
                if pid and pid in self._agents_by_pane:
                    self._agents_by_pane.pop(pid, None)
                    self._flush_locked(ts)
                return

            if ev_name in ("pane_agent_detected", "pane_created", "pane_updated"):
                self._refresh_pending.set()

    def consume_refresh_request(self) -> bool:
        if self._refresh_pending.is_set():
            self._refresh_pending.clear()
            return True
        return False

    def _flush_locked(self, now: float) -> None:
        by_name: Dict[str, str] = {}
        for pid, info in self._agents_by_pane.items():
            nm = info.get("name")
            if isinstance(nm, str) and nm.strip():
                by_name[nm.strip()] = pid
        payload = {
            "updated_at": round(now, 3),
            "latest_seq": self._latest_seq,
            "tap_connected": self._tap_connected,
            "agents_by_pane": self._agents_by_pane,
            "agents_by_name": by_name,
        }
        try:
            _atomic_write_json(self.state_file, payload)
        except Exception as exc:
            logger.debug("Failed flushing agent state mirror %s: %s", self.state_file, exc)


def watch_agent_state(
    target: str,
    *,
    bridge_dir: Optional[Path] = None,
    until: Iterable[str] = ("idle", "done", "blocked"),
    after_ts: float = 0.0,
    min_activity_wait_ms: int = 15_000,
    timeout_ms: int = 1_800_000,
    poll_ms: int = 250,
) -> Dict[str, Any]:
    """Sandbox-safe local watcher that blocks on `agents.json` until target settles.

    Never touches `~/.config/herdr/herdr.sock` or network; reads only `/private/tmp/...`.
    """
    bdir = bridge_dir or default_bridge_dir()
    client = HostBridgeClient(bridge_dir=bdir)
    state_file = default_agent_state_file(bdir)
    target_states: Set[str] = {s.strip().lower() for s in until if s.strip()}
    if not target_states:
        target_states = {"idle", "done", "blocked"}

    started_mono = time.monotonic()
    deadline_mono = started_mono + max(0.2, timeout_ms / 1000.0)
    activity_deadline_mono = started_mono + max(0.0, min_activity_wait_ms / 1000.0)
    poll_sec = max(0.05, min(poll_ms / 1000.0, 2.0))

    saw_working = False
    last_snapshot: Optional[Dict[str, Any]] = None

    while True:
        if not client.is_alive():
            return {
                "ok": False,
                "error": {
                    "code": "host_bridge_not_running",
                    "message": (
                        f"Host bridge heartbeat in {bdir} is missing or stale. "
                        "Run install.sh to start the background host bridge."
                    ),
                },
            }

        if state_file.exists():
            try:
                doc = json.loads(state_file.read_text(encoding="utf-8"))
                by_pane = doc.get("agents_by_pane") or {}
                by_name = doc.get("agents_by_name") or {}
                pane_id = target if target in by_pane else by_name.get(target)
                entry = by_pane.get(pane_id) if pane_id else None

                if isinstance(entry, dict):
                    last_snapshot = entry
                    status = str(entry.get("agent_status") or "unknown").lower()
                    updated_at = float(entry.get("updated_at") or 0.0)

                    if status == "working":
                        saw_working = True

                    # Always wake immediately if the agent hits an approval dialog
                    if status == "blocked" and "blocked" in target_states:
                        return {
                            "ok": True,
                            "matched": True,
                            "needs_user_action": True,
                            "target": target,
                            "pane_id": pane_id,
                            "status": status,
                            "saw_working": saw_working,
                            "elapsed_sec": round(time.monotonic() - started_mono, 2),
                            "agent": entry,
                        }

                    if status in target_states:
                        if after_ts <= 0.0:
                            return {
                                "ok": True,
                                "matched": True,
                                "needs_user_action": False,
                                "target": target,
                                "pane_id": pane_id,
                                "status": status,
                                "saw_working": saw_working,
                                "elapsed_sec": round(time.monotonic() - started_mono, 2),
                                "agent": entry,
                            }
                        # When after_ts is provided, require either observed working activity,
                        # a post-submission status update, or completion of the initial grace window.
                        if saw_working or updated_at > after_ts or time.monotonic() >= activity_deadline_mono:
                            return {
                                "ok": True,
                                "matched": True,
                                "needs_user_action": False,
                                "target": target,
                                "pane_id": pane_id,
                                "status": status,
                                "saw_working": saw_working,
                                "elapsed_sec": round(time.monotonic() - started_mono, 2),
                                "agent": entry,
                            }
            except Exception as exc:
                logger.debug("watch_agent_state read retry: %s", exc)

        if time.monotonic() >= deadline_mono:
            return {
                "ok": True,
                "matched": False,
                "timed_out": True,
                "target": target,
                "saw_working": saw_working,
                "elapsed_sec": round(time.monotonic() - started_mono, 2),
                "last_agent": last_snapshot,
            }

        time.sleep(poll_sec)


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
        state_mirror: Optional[AgentStateMirror] = None,
        mirror_sync_interval_sec: float = 15.0,
    ) -> None:
        self.tool_executor = tool_executor
        self.bridge_dir = bridge_dir or default_bridge_dir()
        self.req_dir = self.bridge_dir / "requests"
        self.resp_dir = self.bridge_dir / "responses"
        self.heartbeat_file = self.bridge_dir / "heartbeat.json"
        self.metadata = metadata or {}
        self.poll_interval_sec = poll_interval_sec
        self.state_mirror = state_mirror
        self.mirror_sync_interval_sec = mirror_sync_interval_sec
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
            if self.state_mirror is not None and tool_name in (
                "agent_start",
                "agent_rename",
                "agent_prompt",
                "herdr_delegate_agent",
                "pane_close",
            ):
                self._pool.submit(self.state_mirror.refresh_from_herdr)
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
        last_mirror_sync = 0.0
        logger.info("Host bridge daemon watching %s", self.bridge_dir)

        while not self._stop_event.is_set():
            now = time.time()
            if now - last_hb >= 2.0:
                try:
                    self.write_heartbeat()
                except Exception as exc:
                    logger.warning("Heartbeat write failed: %s", exc)
                last_hb = now

            if self.state_mirror is not None and (
                (now - last_mirror_sync >= self.mirror_sync_interval_sec)
                or self.state_mirror.consume_refresh_request()
            ):
                last_mirror_sync = now
                self._pool.submit(self.state_mirror.refresh_from_herdr)

            if now - last_gc >= 60.0:
                self._gc_stale_files()
                last_gc = now

            self.process_once()
            self._stop_event.wait(self.poll_interval_sec)

        return 0
