"""Resilient background Unix-socket Event Tap for Herdr live session events."""

from __future__ import annotations

import collections
import itertools
import json
import logging
import socket
import threading
import time
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set

from .config import ServerConfig

logger = logging.getLogger("gemini_herdr_mcp")

BROADCAST_SUBSCRIPTION_TYPES: List[str] = [
    "workspace.created",
    "workspace.updated",
    "workspace.metadata_updated",
    "workspace.renamed",
    "workspace.moved",
    "workspace.reordered",
    "workspace.closed",
    "workspace.focused",
    "worktree.created",
    "worktree.opened",
    "worktree.removed",
    "tab.created",
    "tab.closed",
    "tab.focused",
    "tab.renamed",
    "tab.moved",
    "pane.created",
    "pane.closed",
    "pane.updated",
    "pane.focused",
    "pane.moved",
    "pane.exited",
    "pane.agent_detected",
    "layout.updated",
]


class HerdrEventTap:
    """Subscribes to Herdr's Unix domain socket without blocking MCP initialization."""

    def __init__(
        self,
        config: ServerConfig,
        *,
        max_buffer: int = 500,
        on_event: Optional[Any] = None,
    ) -> None:
        self.config = config
        self.max_buffer = max_buffer
        self._on_event = on_event
        self._cond = threading.Condition()
        self._buffer: Deque[Dict[str, Any]] = collections.deque()
        self._seq_counter = itertools.count(1)
        self._req_counter = itertools.count(1)
        self._latest_seq: int = 0
        self._oldest_seq: int = 0
        self._connected: bool = False
        self._last_error: Optional[str] = None
        self._subscribed_panes: Set[str] = set()
        self._started = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def enabled(self) -> bool:
        return not bool(self.config.machine)

    def ensure_started(self) -> None:
        if not self.enabled:
            return
        with self._cond:
            if self._started:
                return
            self._started = True
            self._thread = threading.Thread(
                target=self._run_loop,
                name="herdr-event-tap",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._cond:
            self._cond.notify_all()

    def status(self) -> Dict[str, Any]:
        if not self.enabled:
            return {
                "ok": True,
                "enabled": False,
                "connected": False,
                "reason": f"Live socket events disabled in --machine mode ({self.config.machine}).",
                "latest_seq": 0,
                "buffered_events": 0,
            }
        self.ensure_started()
        # Give freshly started tap up to 150ms to establish initial connection on local Unix socket
        deadline = time.monotonic() + 0.15
        with self._cond:
            while not self._connected and self._last_error is None and time.monotonic() < deadline:
                self._cond.wait(timeout=0.03)
            return {
                "ok": True,
                "enabled": True,
                "connected": self._connected,
                "socket_path": str(self.config.socket_path),
                "latest_seq": self._latest_seq,
                "oldest_seq": self._oldest_seq,
                "buffered_events": len(self._buffer),
                "subscribed_panes": sorted(self._subscribed_panes),
                "last_error": self._last_error,
            }

    def recent(
        self,
        *,
        after_seq: int = 0,
        limit: int = 50,
        kinds: Optional[List[str]] = None,
        workspace_id: Optional[str] = None,
        tab_id: Optional[str] = None,
        pane_id: Optional[str] = None,
        agent_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.enabled:
            return {
                "ok": False,
                "error": {
                    "code": "events_disabled",
                    "message": "Live events are disabled when targeting a remote SSH machine.",
                },
            }
        self.ensure_started()
        kind_set = {k.replace(".", "_") for k in kinds} if kinds else None
        limit = max(1, min(limit, self.max_buffer))

        with self._cond:
            events_lost = after_seq > 0 and self._oldest_seq > 0 and after_seq < (self._oldest_seq - 1)
            matched = [
                ev
                for ev in self._buffer
                if ev["seq"] > after_seq
                and self._matches(
                    ev,
                    kind_set=kind_set,
                    workspace_id=workspace_id,
                    tab_id=tab_id,
                    pane_id=pane_id,
                    agent_status=agent_status,
                )
            ]
            sliced = matched[:limit]
            if events_lost:
                synthetic = {
                    "seq": self._oldest_seq - 1,
                    "timestamp": time.time(),
                    "event": "tap_events_lost",
                    "data": {
                        "requested_after_seq": after_seq,
                        "oldest_available_seq": self._oldest_seq,
                    },
                }
                sliced.insert(0, synthetic)
            return {
                "ok": True,
                "connected": self._connected,
                "latest_seq": self._latest_seq,
                "events_lost": events_lost,
                "events": sliced,
            }

    def wait(
        self,
        *,
        after_seq: Optional[int] = None,
        timeout_ms: int = 30_000,
        kinds: Optional[List[str]] = None,
        workspace_id: Optional[str] = None,
        tab_id: Optional[str] = None,
        pane_id: Optional[str] = None,
        agent_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.enabled:
            return {
                "ok": False,
                "error": {
                    "code": "events_disabled",
                    "message": "Live events are disabled when targeting a remote SSH machine.",
                },
            }
        self.ensure_started()
        kind_set = {k.replace(".", "_") for k in kinds} if kinds else None
        deadline = time.monotonic() + max(0.05, timeout_ms / 1000.0)

        with self._cond:
            cursor = self._latest_seq if after_seq is None else after_seq
            while not self._stop_event.is_set():
                for ev in self._buffer:
                    if ev["seq"] > cursor and self._matches(
                        ev,
                        kind_set=kind_set,
                        workspace_id=workspace_id,
                        tab_id=tab_id,
                        pane_id=pane_id,
                        agent_status=agent_status,
                    ):
                        return {
                            "ok": True,
                            "matched": True,
                            "latest_seq": self._latest_seq,
                            "event": ev,
                        }
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {
                        "ok": True,
                        "matched": False,
                        "timed_out": True,
                        "latest_seq": self._latest_seq,
                        "connected": self._connected,
                        "last_error": self._last_error,
                    }
                self._cond.wait(timeout=min(remaining, 0.5))

        return {"ok": False, "error": {"code": "stopped", "message": "Event tap stopped."}}

    @staticmethod
    def _matches(
        ev: Dict[str, Any],
        *,
        kind_set: Optional[Set[str]],
        workspace_id: Optional[str],
        tab_id: Optional[str],
        pane_id: Optional[str],
        agent_status: Optional[str],
    ) -> bool:
        if kind_set and ev.get("event") not in kind_set:
            return False
        data = ev.get("data")
        if not isinstance(data, dict):
            data = {}
        if workspace_id:
            ev_ws = data.get("workspace_id")
            ev_pane = str(data.get("pane_id", ""))
            ev_tab = str(data.get("tab_id", ""))
            if ev_ws != workspace_id and not ev_pane.startswith(f"{workspace_id}:") and not ev_tab.startswith(f"{workspace_id}:"):
                return False
        if tab_id and data.get("tab_id") != tab_id:
            return False
        if pane_id and data.get("pane_id") != pane_id:
            return False
        if agent_status and data.get("agent_status") != agent_status:
            return False
        return True

    def _append_event_locked(self, event_name: str, data: Dict[str, Any]) -> Dict[str, Any]:
        seq = next(self._seq_counter)
        record = {
            "seq": seq,
            "timestamp": round(time.time(), 3),
            "event": event_name.replace(".", "_"),
            "data": data,
        }
        self._buffer.append(record)
        while len(self._buffer) > self.max_buffer:
            self._buffer.popleft()
        self._latest_seq = seq
        self._oldest_seq = self._buffer[0]["seq"] if self._buffer else seq
        self._cond.notify_all()
        if self._on_event is not None:
            try:
                self._on_event(record)
            except Exception as exc:
                logger.debug("Event listener callback failed: %s", exc)
        return record

    def _send_json_line(self, sock: socket.socket, method: str, params: Dict[str, Any]) -> str:
        req_id = f"tap-{next(self._req_counter)}"
        line = json.dumps({"id": req_id, "method": method, "params": params}, separators=(",", ":")) + "\n"
        sock.sendall(line.encode("utf-8"))
        return req_id

    def _build_subscriptions(self, pane_ids: Set[str]) -> List[Dict[str, Any]]:
        subs: List[Dict[str, Any]] = [{"type": t} for t in BROADCAST_SUBSCRIPTION_TYPES]
        for pid in sorted(pane_ids):
            subs.append({"type": "pane.agent_status_changed", "pane_id": pid})
        return subs

    def _query_initial_panes(self, sock_path: Path) -> Set[str]:
        """Fetch current pane IDs on a dedicated short-lived socket (Herdr closes RPC connections after 1 reply)."""
        initial_panes: Set[str] = set()
        probe: Optional[socket.socket] = None
        try:
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(5.0)
            probe.connect(str(sock_path))
            req_id = self._send_json_line(probe, "pane.list", {})
            with probe.makefile("r", encoding="utf-8", errors="replace") as fobj:
                line = fobj.readline()
                if line:
                    msg = json.loads(line)
                    if msg.get("id") == req_id and "result" in msg:
                        res = msg["result"]
                        panes = res.get("panes", []) if isinstance(res, dict) else []
                        for p in panes:
                            if isinstance(p, dict) and p.get("pane_id"):
                                initial_panes.add(str(p["pane_id"]))
        finally:
            if probe is not None:
                try:
                    probe.close()
                except Exception:
                    pass
        return initial_panes

    def _run_loop(self) -> None:
        backoff = 0.5
        while not self._stop_event.is_set():
            sock_path: Path = self.config.socket_path
            if not sock_path.exists():
                with self._cond:
                    self._connected = False
                    self._last_error = f"Socket does not exist: {sock_path}"
                    self._cond.notify_all()
                self._stop_event.wait(min(backoff, 5.0))
                backoff = min(backoff * 1.5, 5.0)
                continue

            sock: Optional[socket.socket] = None
            reconnect_for_resub = False
            try:
                initial_panes = self._query_initial_panes(sock_path)

                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(5.0)
                sock.connect(str(sock_path))
                sub_req_id = self._send_json_line(
                    sock,
                    "events.subscribe",
                    {"subscriptions": self._build_subscriptions(initial_panes)},
                )
                fobj = sock.makefile("r", encoding="utf-8", errors="replace")
                ack_line = fobj.readline()
                if not ack_line:
                    raise ConnectionError("Herdr closed events.subscribe socket before acknowledgment")
                ack_msg = json.loads(ack_line)
                if ack_msg.get("id") == sub_req_id and "error" in ack_msg:
                    raise RuntimeError(f"events.subscribe rejected: {ack_msg['error']}")

                sock.settimeout(None)

                with self._cond:
                    self._connected = True
                    self._last_error = None
                    self._subscribed_panes = set(initial_panes)
                    self._append_event_locked(
                        "tap_connected",
                        {"socket_path": str(sock_path), "pane_count": len(initial_panes)},
                    )
                backoff = 0.5

                for raw_line in fobj:
                    if self._stop_event.is_set():
                        break
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    try:
                        msg = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue

                    if not isinstance(msg, dict):
                        continue

                    if "event" in msg:
                        ev_kind = str(msg.get("event", ""))
                        ev_data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
                        with self._cond:
                            self._append_event_locked(ev_kind, ev_data)
                            norm_kind = ev_kind.replace(".", "_")
                            if norm_kind == "pane_created" and ev_data.get("pane_id"):
                                pid = str(ev_data["pane_id"])
                                if pid not in self._subscribed_panes:
                                    self._subscribed_panes.add(pid)
                                    reconnect_for_resub = True
                            elif norm_kind == "pane_closed" and ev_data.get("pane_id"):
                                pid = str(ev_data["pane_id"])
                                self._subscribed_panes.discard(pid)
                        if reconnect_for_resub:
                            # Reconnect cleanly with updated per-pane subscriptions
                            break
            except Exception as exc:
                with self._cond:
                    was_connected = self._connected
                    self._connected = False
                    self._last_error = str(exc)
                    if was_connected:
                        self._append_event_locked("tap_disconnected", {"reason": str(exc)})
                    else:
                        self._cond.notify_all()
                self._stop_event.wait(min(backoff, 5.0))
                backoff = min(backoff * 1.5, 5.0)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            if reconnect_for_resub:
                continue
