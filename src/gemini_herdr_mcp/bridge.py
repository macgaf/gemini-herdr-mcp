"""Sandbox-safe host IPC bridge, fast/slow lane isolation, and real-time agent & shell job mirrors.

Gemini for macOS spawns Local MCP ('本地 MCP') processes inside an App Sandbox that:
1. Blocks reading user project folders such as ~/git_local/... (causing /bin/sh exit 126)
2. Blocks connecting to ~/.config/herdr/herdr.sock and 127.0.0.1 sockets (EPERM)
3. Allows executing /opt/homebrew/bin/* and reading/writing /private/tmp/*

When installed via install.sh:
- /opt/homebrew/bin/gemini-herdr-mcp is a standalone single-file zipapp executable.
- A lightweight launchd agent runs `gemini-herdr-mcp bridge` natively on the macOS host,
  watching /private/tmp/gemini-herdr-mcp-bridge-<uid>/ (mode 0700), routing fast queries vs.
  blocking waits onto isolated thread pools, cancelling abandoned client requests, mirroring
  live `pane_agent_status_changed` events to `agents.json`, and storing shell job completion
  records in `jobs/<job_id>.json` for zero-MCP-timeout watching via `watch-agent` & `watch-shell`.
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
from typing import Any, Callable, Dict, Iterable, Optional, Set, Tuple

logger = logging.getLogger("gemini_herdr_mcp")

# Tools that may block waiting for terminal/agent/socket state and MUST NOT starve fast queries.
SLOW_BLOCKING_TOOLS: Set[str] = {
    "agent_wait",
    "pane_wait_output",
    "events_wait",
    "agent_dispatch_and_read",
    "agent_start",
}

DEFAULT_SANDBOX_BRIDGE_MAX_WAIT_SEC = 11.0
DEFAULT_OUTPUT_MAX_CHARS = 16_000


def default_bridge_dir(uid: Optional[int] = None) -> Path:
    effective_uid = os.getuid() if uid is None else uid
    base = Path("/private/tmp") if Path("/private/tmp").exists() else Path("/tmp")
    return base / f"gemini-herdr-mcp-bridge-{effective_uid}"


def default_agent_state_file(bridge_dir: Optional[Path] = None) -> Path:
    return (bridge_dir or default_bridge_dir()) / "agents.json"


def default_shell_jobs_dir(bridge_dir: Optional[Path] = None) -> Path:
    return (bridge_dir or default_bridge_dir()) / "jobs"


def clamp_output_text(
    text: str,
    *,
    max_chars: int = DEFAULT_OUTPUT_MAX_CHARS,
    keep_head_chars: int = 2_400,
) -> Tuple[str, bool, int]:
    """Bound large terminal output while keeping both leading context and the decisive tail."""
    orig_len = len(text)
    if max_chars <= 0 or orig_len <= max_chars:
        return text, False, orig_len

    head_budget = min(keep_head_chars, max(0, max_chars // 4))
    omitted_notice_reserve = 96
    tail_budget = max(256, max_chars - head_budget - omitted_notice_reserve)
    if head_budget + tail_budget >= orig_len:
        return text[-max_chars:], True, orig_len

    omitted = orig_len - head_budget - tail_budget
    notice = f"\n... [truncated {omitted} chars out of {orig_len} total] ...\n"
    if head_budget > 0:
        clamped = text[:head_budget] + notice + text[-tail_budget:]
    else:
        clamped = notice.lstrip("\n") + text[-tail_budget:]
    return clamped, True, orig_len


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


def is_slow_tool_call(tool_name: str, arguments: Dict[str, Any]) -> bool:
    if tool_name in SLOW_BLOCKING_TOOLS:
        return True
    if tool_name in ("agent_prompt", "herdr_delegate_agent", "herdr_run_shell"):
        return bool(arguments.get("wait", tool_name != "agent_prompt"))
    return False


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

    def request_refresh(self) -> None:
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
    """Sandbox-safe local watcher that blocks on `agents.json` until target settles."""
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


def read_shell_job_result(
    job_file: Path,
    *,
    max_chars: int = DEFAULT_OUTPUT_MAX_CHARS,
) -> Optional[Dict[str, Any]]:
    """Read a shell job record and attach bounded output from its log file when completed."""
    if not job_file.exists():
        return None
    try:
        doc = json.loads(job_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None

    log_path_str = str(doc.get("log_file") or "").strip()
    output_text = ""
    truncated = False
    orig_chars = 0
    if log_path_str:
        lp = Path(log_path_str)
        if lp.exists():
            try:
                raw_log = lp.read_text(encoding="utf-8", errors="replace").strip("\r\n")
                output_text, truncated, orig_chars = clamp_output_text(
                    raw_log, max_chars=max_chars
                )
            except OSError:
                pass

    enriched = dict(doc)
    enriched["output"] = output_text
    enriched["output_truncated"] = truncated
    enriched["output_total_chars"] = orig_chars
    return enriched


def watch_shell_job(
    job_id_or_path: str,
    *,
    bridge_dir: Optional[Path] = None,
    timeout_ms: int = 1_800_000,
    poll_ms: int = 200,
    max_chars: int = DEFAULT_OUTPUT_MAX_CHARS,
) -> Dict[str, Any]:
    """Sandbox-safe local watcher that blocks on `/private/tmp/.../jobs/<job_id>.json` until done.

    Reads only `/private/tmp` files, uses zero MCP calls, and wakes within milliseconds of shell exit.
    """
    bdir = bridge_dir or default_bridge_dir()
    jobs_dir = default_shell_jobs_dir(bdir)
    raw_target = job_id_or_path.strip()
    if "/" in raw_target or raw_target.endswith(".json"):
        job_file = Path(raw_target)
        job_id = job_file.stem
    else:
        job_id = raw_target
        job_file = jobs_dir / f"{job_id}.json"

    started_mono = time.monotonic()
    deadline_mono = started_mono + max(0.2, timeout_ms / 1000.0)
    grace_missing_mono = started_mono + 5.0
    poll_sec = max(0.04, min(poll_ms / 1000.0, 2.0))
    last_doc: Optional[Dict[str, Any]] = None

    while True:
        doc = read_shell_job_result(job_file, max_chars=max_chars)
        if doc is not None:
            last_doc = doc
            status = str(doc.get("status") or "").lower()
            if status in ("done", "completed", "failed", "cancelled"):
                exit_code = doc.get("exit_code")
                return {
                    "ok": True,
                    "matched": True,
                    "running": False,
                    "job_id": doc.get("job_id") or job_id,
                    "status": "done",
                    "exit_code": exit_code,
                    "command_succeeded": (exit_code == 0) if isinstance(exit_code, int) else False,
                    "workspace_id": doc.get("workspace_id"),
                    "workspace_label": doc.get("workspace_label"),
                    "tab_id": doc.get("tab_id"),
                    "pane_id": doc.get("pane_id"),
                    "panel_label": doc.get("panel_label"),
                    "log_file": doc.get("log_file"),
                    "elapsed_sec": round(time.monotonic() - started_mono, 2),
                    "duration_sec": (
                        round(float(doc["finished_at"]) - float(doc["started_at"]), 2)
                        if isinstance(doc.get("finished_at"), (int, float))
                        and isinstance(doc.get("started_at"), (int, float))
                        else None
                    ),
                    "output_truncated": doc.get("output_truncated", False),
                    "output_total_chars": doc.get("output_total_chars", 0),
                    "output": doc.get("output", ""),
                }
        elif time.monotonic() >= grace_missing_mono:
            return {
                "ok": False,
                "error": {
                    "code": "shell_job_not_found",
                    "job_id": job_id,
                    "job_file": str(job_file),
                    "message": f"Shell job file '{job_file}' was not found.",
                },
            }

        if time.monotonic() >= deadline_mono:
            return {
                "ok": True,
                "matched": False,
                "running": True,
                "timed_out": True,
                "job_id": job_id,
                "job_file": str(job_file),
                "elapsed_sec": round(time.monotonic() - started_mono, 2),
                "last_job": last_doc,
            }

        time.sleep(poll_sec)


class HostBridgeClient:
    """Used inside the sandboxed stdio MCP server to forward tool calls to the host bridge."""

    def __init__(
        self,
        bridge_dir: Optional[Path] = None,
        *,
        max_wait_sec: float = DEFAULT_SANDBOX_BRIDGE_MAX_WAIT_SEC,
    ) -> None:
        self.bridge_dir = bridge_dir or default_bridge_dir()
        self.req_dir = self.bridge_dir / "requests"
        self.resp_dir = self.bridge_dir / "responses"
        self.cancel_dir = self.bridge_dir / "cancels"
        self.heartbeat_file = self.bridge_dir / "heartbeat.json"
        self.max_wait_sec = max_wait_sec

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

    def write_cancel_marker(self, req_id: str) -> None:
        try:
            self.cancel_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            marker = self.cancel_dir / f"{req_id}.cancel"
            _atomic_write_json(marker, {"id": req_id, "cancelled_at": time.time()})
        except OSError:
            pass

    def call_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        *,
        timeout_ms: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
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

        # Cap single-call MCP wait below Gemini Desktop's ~13.5s client timeout so the MCP transport
        # never gets severed with 'Something went wrong. Please try again later.'
        effective_args = dict(arguments)
        arg_timeout = effective_args.get("timeout_ms")
        cap_ms = int(max(1.0, self.max_wait_sec - 1.5) * 1000)

        if tool_name == "herdr_run_shell" and effective_args.get("wait", True):
            # Auto-convert long synchronous waits into an 8s fast-wait + graceful watch-shell handoff
            requested_ms = int(arg_timeout) if isinstance(arg_timeout, int) and arg_timeout > 0 else 8_000
            effective_args["_fast_wait_ms"] = min(requested_ms, 8_000)
            wait_sec = self.max_wait_sec
        else:
            if isinstance(arg_timeout, int) and arg_timeout > cap_ms:
                effective_args["timeout_ms"] = cap_ms
                effective_ms = cap_ms
            elif isinstance(arg_timeout, int) and arg_timeout > 0:
                effective_ms = arg_timeout
            elif timeout_ms is not None and timeout_ms > 0:
                effective_ms = min(timeout_ms, cap_ms)
            else:
                effective_ms = cap_ms
            wait_sec = min(self.max_wait_sec, max(3.0, (effective_ms / 1000.0) + 1.5))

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
                "deadline_at": time.time() + wait_sec,
                "lane": "slow" if is_slow_tool_call(tool_name, effective_args) else "fast",
                "tool_name": tool_name,
                "arguments": effective_args,
            },
        )

        deadline = time.monotonic() + wait_sec
        started = time.monotonic()
        completed = False
        try:
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    self.write_cancel_marker(req_id)
                    return {
                        "ok": False,
                        "error": {
                            "code": "request_cancelled",
                            "message": f"Request for tool '{tool_name}' was cancelled by the MCP client.",
                        },
                    }
                if resp_file.exists():
                    raw = resp_file.read_text(encoding="utf-8")
                    completed = True
                    try:
                        resp_file.unlink()
                    except OSError:
                        pass
                    return json.loads(raw)
                elapsed = time.monotonic() - started
                time.sleep(0.012 if elapsed < 1.0 else 0.04)
        finally:
            try:
                if req_file.exists():
                    req_file.unlink()
            except OSError:
                pass
            if not completed:
                self.write_cancel_marker(req_id)

        return {
            "ok": False,
            "error": {
                "code": "bridge_timeout",
                "message": (
                    f"Tool '{tool_name}' did not finish within {wait_sec:.1f}s (capped to protect MCP transport). "
                    "For long tasks, pass wait=false and use 'gemini-herdr-mcp watch-shell' or 'watch-agent'."
                ),
            },
        }


class HostBridgeDaemon:
    """Runs on the macOS host (outside Gemini sandbox) with isolated fast/slow worker pools."""

    def __init__(
        self,
        tool_executor: Callable[..., Dict[str, Any]],
        *,
        bridge_dir: Optional[Path] = None,
        metadata: Optional[Dict[str, Any]] = None,
        poll_interval_sec: float = 0.012,
        state_mirror: Optional[AgentStateMirror] = None,
        mirror_sync_interval_sec: float = 15.0,
        fast_workers: int = 8,
        slow_workers: int = 8,
    ) -> None:
        self.tool_executor = tool_executor
        self.bridge_dir = bridge_dir or default_bridge_dir()
        self.req_dir = self.bridge_dir / "requests"
        self.resp_dir = self.bridge_dir / "responses"
        self.cancel_dir = self.bridge_dir / "cancels"
        self.jobs_dir = default_shell_jobs_dir(self.bridge_dir)
        self.heartbeat_file = self.bridge_dir / "heartbeat.json"
        self.metadata = metadata or {}
        self.poll_interval_sec = poll_interval_sec
        self.state_mirror = state_mirror
        self.mirror_sync_interval_sec = mirror_sync_interval_sec
        self._stop_event = threading.Event()
        self._fast_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=fast_workers, thread_name_prefix="herdr-bridge-fast"
        )
        self._slow_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=slow_workers, thread_name_prefix="herdr-bridge-slow"
        )
        self._mirror_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="herdr-bridge-mirror"
        )
        self._in_flight: Set[str] = set()
        self._cancel_events: Dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def setup_dirs(self) -> None:
        for d in (self.bridge_dir, self.req_dir, self.resp_dir, self.cancel_dir, self.jobs_dir):
            d.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.bridge_dir, 0o700)

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            for ev in self._cancel_events.values():
                ev.set()
        self._fast_pool.shutdown(wait=False)
        self._slow_pool.shutdown(wait=False)
        self._mirror_pool.shutdown(wait=False)

    def write_heartbeat(self) -> None:
        payload = {
            "pid": os.getpid(),
            "uid": os.getuid(),
            "timestamp": round(time.time(), 3),
            **self.metadata,
        }
        _atomic_write_json(self.heartbeat_file, payload)

    def _drain_cancel_markers(self) -> None:
        try:
            markers = list(self.cancel_dir.iterdir())
        except OSError:
            return
        for marker in markers:
            if marker.name.startswith(".") or not marker.name.endswith(".cancel"):
                continue
            req_id = marker.name[:-7]
            with self._lock:
                ev = self._cancel_events.get(req_id)
                if ev is not None:
                    ev.set()
            # Keep marker briefly if request hasn't started yet; _gc_stale_files cleans orphans.
            if ev is not None:
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    pass

    def process_once(self) -> int:
        """Scan cancel markers, then dispatch pending request files onto fast or slow pools."""
        self._drain_cancel_markers()
        claimed = 0
        try:
            entries = sorted(self.req_dir.iterdir())
        except OSError:
            return 0

        for entry in entries:
            name = entry.name
            if name.startswith(".") or not name.endswith(".json"):
                continue
            try:
                st = entry.stat()
                if st.st_uid != os.getuid():
                    entry.unlink(missing_ok=True)
                    continue
                req = json.loads(entry.read_text(encoding="utf-8"))
                entry.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            except Exception as exc:
                logger.warning("Failed reading bridge request %s: %s", entry, exc)
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
                continue

            req_id = str(req.get("id", name[:-5]))
            deadline_at = req.get("deadline_at")
            if isinstance(deadline_at, (int, float)) and time.time() > float(deadline_at):
                continue

            cancel_marker = self.cancel_dir / f"{req_id}.cancel"
            if cancel_marker.exists():
                try:
                    cancel_marker.unlink(missing_ok=True)
                except OSError:
                    pass
                continue

            cancel_ev = threading.Event()
            with self._lock:
                if req_id in self._in_flight:
                    continue
                self._in_flight.add(req_id)
                self._cancel_events[req_id] = cancel_ev

            lane = str(req.get("lane") or "")
            tool_name = str(req.get("tool_name") or "")
            arguments = req.get("arguments") if isinstance(req.get("arguments"), dict) else {}
            use_slow = (lane == "slow") or is_slow_tool_call(tool_name, arguments)
            pool = self._slow_pool if use_slow else self._fast_pool
            claimed += 1
            pool.submit(self._execute_claimed_request, req_id, tool_name, arguments, cancel_ev)
        return claimed

    def _execute_claimed_request(
        self,
        req_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        cancel_ev: threading.Event,
    ) -> None:
        try:
            if cancel_ev.is_set():
                return
            try:
                result_envelope = self.tool_executor(
                    tool_name, arguments, cancel_event=cancel_ev
                )
            except TypeError:
                # Backward compatibility with 2-arg executors in unit tests
                result_envelope = self.tool_executor(tool_name, arguments)

            if cancel_ev.is_set():
                return

            resp_file = self.resp_dir / f"{req_id}.json"
            _atomic_write_json(resp_file, result_envelope)
            if self.state_mirror is not None and tool_name in (
                "agent_start",
                "agent_rename",
                "agent_prompt",
                "herdr_delegate_agent",
                "pane_close",
            ):
                self.state_mirror.request_refresh()
        finally:
            with self._lock:
                self._in_flight.discard(req_id)
                self._cancel_events.pop(req_id, None)

    def _gc_stale_files(
        self,
        *,
        ipc_max_age_sec: float = 300.0,
        job_max_age_sec: float = 14_400.0,
    ) -> None:
        now = time.time()
        ipc_cutoff = now - ipc_max_age_sec
        for folder in (self.req_dir, self.resp_dir, self.cancel_dir):
            try:
                for f in folder.iterdir():
                    try:
                        if f.stat().st_mtime < ipc_cutoff:
                            f.unlink(missing_ok=True)
                    except OSError:
                        pass
            except OSError:
                pass

        job_cutoff = now - job_max_age_sec
        try:
            for f in self.jobs_dir.iterdir():
                try:
                    if f.stat().st_mtime < job_cutoff:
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
        logger.info("Host bridge daemon watching %s (fast+slow isolated pools)", self.bridge_dir)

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
                self._mirror_pool.submit(self.state_mirror.refresh_from_herdr)

            if now - last_gc >= 60.0:
                self._gc_stale_files()
                last_gc = now

            self.process_once()
            self._stop_event.wait(self.poll_interval_sec)

        return 0
