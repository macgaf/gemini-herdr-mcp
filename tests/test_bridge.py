"""Unit and integration tests for HostBridgeDaemon fast/slow lanes, cancellation, AgentStateMirror & watchers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from gemini_herdr_mcp.bridge import (
    AgentStateMirror,
    HostBridgeClient,
    HostBridgeDaemon,
    _atomic_write_json,
    default_shell_jobs_dir,
    watch_agent_state,
)
from gemini_herdr_mcp.cli_runner import HerdrCliError
from gemini_herdr_mcp.config import ServerConfig
from gemini_herdr_mcp.event_tap import HerdrEventTap
from gemini_herdr_mcp.mcp_protocol import McpDispatcher
from gemini_herdr_mcp.stdio_server import run_stdio_server
from gemini_herdr_mcp.tools import ToolDefinition, build_herdr_tools
from test_gemini_herdr_mcp import FakeRunner


class SandboxBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg = ServerConfig(
            herdr_bin="/opt/homebrew/bin/herdr",
            socket_path=Path(self.tmpdir.name) / "herdr.sock",
            config_path=Path(self.tmpdir.name) / "config.toml",
            state_file=Path(self.tmpdir.name) / "oauth_state.json",
        )
        self.host_runner = FakeRunner(self.cfg)
        self.tap = HerdrEventTap(self.cfg)
        self.host_tools = build_herdr_tools(self.host_runner, self.tap)

    def tearDown(self) -> None:
        self.tap.stop()
        self.tmpdir.cleanup()

    def test_sandbox_eperm_transparently_forwards_to_host_bridge(self) -> None:
        bridge_dir = Path(self.tmpdir.name) / "bridge_ipc"
        host_dispatcher = McpDispatcher(
            self.host_tools,
            socket_path=self.cfg.socket_path,
            enable_bridge_fallback=False,
        )
        self.host_runner.mock_responses["workspace list"] = {
            "ok": True,
            "result": {"workspaces": [{"workspace_id": "w1", "label": "svg-motion-forge"}]},
        }
        self.host_runner.mock_responses["agent list"] = {
            "ok": True,
            "result": {"agents": [{"name": "codex-main", "pane_id": "w1:p2", "kind": "codex", "status": "idle"}]},
        }

        daemon = HostBridgeDaemon(
            host_dispatcher.execute_tool_direct,
            bridge_dir=bridge_dir,
            metadata={"version": "0.0.4"},
            poll_interval_sec=0.01,
        )
        thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        thread.start()
        try:
            client = HostBridgeClient(bridge_dir=bridge_dir)
            for _ in range(50):
                if client.is_alive():
                    break
                time.sleep(0.02)
            self.assertTrue(client.is_alive(), "Host bridge heartbeat failed to start")

            sandbox_runner = FakeRunner(self.cfg)
            sandbox_runner.mock_responses["workspace list"] = HerdrCliError(
                'Error: Os { code: 1, kind: PermissionDenied, message: "Operation not permitted" }',
                exit_code=1,
            )
            sandbox_tools = build_herdr_tools(sandbox_runner, self.tap)
            sandbox_dispatcher = McpDispatcher(
                sandbox_tools,
                socket_path=Path(self.tmpdir.name) / "blocked_herdr.sock",
                bridge_client=client,
                enable_bridge_fallback=True,
            )

            resp = sandbox_dispatcher.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": "call-1",
                    "method": "tools/call",
                    "params": {"name": "workspace_list", "arguments": {}},
                }
            )
            self.assertFalse(resp["result"]["isError"], resp)
            ws = resp["result"]["structuredContent"]["result"]["workspaces"]
            self.assertEqual(ws[0]["label"], "svg-motion-forge")

            ag_resp = sandbox_dispatcher.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": "call-2",
                    "method": "tools/call",
                    "params": {"name": "agent_list", "arguments": {"workspace_id": "w1"}},
                }
            )
            self.assertFalse(ag_resp["result"]["isError"], ag_resp)
            agents = ag_resp["result"]["structuredContent"]["result"]["agents"]
            self.assertEqual(agents[0]["name"], "codex-main")
        finally:
            daemon.stop()
            thread.join(timeout=2.0)

    def test_fast_lane_not_starved_by_slow_lane_and_cancel_propagates(self) -> None:
        bridge_dir = Path(self.tmpdir.name) / "bridge_lanes"
        slow_cancelled = threading.Event()

        def executor(name: str, args: Dict[str, Any], *, cancel_event: threading.Event) -> Dict[str, Any]:
            if name == "pane_wait_output":
                # Simulate a blocked slow call until cancelled
                if cancel_event.wait(timeout=3.0):
                    slow_cancelled.set()
                return {"ok": True, "slow": True}
            return {"ok": True, "fast": True, "tool": name}

        # Only 1 slow worker, so a saturated slow pool MUST NOT block fast queries
        daemon = HostBridgeDaemon(
            executor,
            bridge_dir=bridge_dir,
            poll_interval_sec=0.01,
            fast_workers=2,
            slow_workers=1,
        )
        thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        thread.start()
        try:
            client = HostBridgeClient(bridge_dir=bridge_dir, max_wait_sec=0.35)
            for _ in range(50):
                if client.is_alive():
                    break
                time.sleep(0.02)

            slow_out: Dict[str, Any] = {}
            t_slow = threading.Thread(
                target=lambda: slow_out.update(
                    client.call_tool("pane_wait_output", {"pane_id": "w1:p1", "match": "DONE", "timeout_ms": 5000})
                ),
                daemon=True,
            )
            t_slow.start()
            time.sleep(0.05)

            # Fast query runs immediately on fast lane while slow worker is saturated
            t0 = time.monotonic()
            fast_res = client.call_tool("workspace_list", {})
            fast_elapsed = time.monotonic() - t0
            self.assertTrue(fast_res["ok"], fast_res)
            self.assertLess(fast_elapsed, 0.25)

            t_slow.join(timeout=2.0)
            self.assertFalse(slow_out["ok"])
            self.assertEqual(slow_out["error"]["code"], "bridge_timeout")
            self.assertTrue(slow_cancelled.wait(timeout=1.5), "Cancel marker did not wake slow worker")
        finally:
            daemon.stop()
            thread.join(timeout=2.0)

    def test_concurrent_stdio_handles_ping_and_cancellation_without_hol_blocking(self) -> None:
        slow_started = threading.Event()
        slow_aborted = threading.Event()

        def slow_handler(_args: Dict[str, Any]) -> Dict[str, Any]:
            from gemini_herdr_mcp.cli_runner import ACTIVE_CANCEL_EVENT

            slow_started.set()
            ev = ACTIVE_CANCEL_EVENT.get()
            if ev is not None and ev.wait(timeout=2.0):
                slow_aborted.set()
            return {"ok": True, "text": "x" * 25_000}

        slow_tool = ToolDefinition(
            name="slow_test_tool",
            title="Slow Test Tool",
            description="Simulates a slow call.",
            input_schema={"type": "object", "properties": {}},
            handler=slow_handler,
            read_only=True,
        )
        dispatcher = McpDispatcher([*self.host_tools, slow_tool], enable_bridge_fallback=False)

        r_in, w_in = os.pipe()
        r_out, w_out = os.pipe()
        srv_stdin = os.fdopen(r_in, "rb", buffering=0)
        srv_stdout = os.fdopen(w_out, "wb", buffering=0)
        srv_thread = threading.Thread(
            target=run_stdio_server,
            kwargs={
                "dispatcher": dispatcher,
                "stdin": srv_stdin,
                "stdout": srv_stdout,
            },
            daemon=True,
        )
        srv_thread.start()

        writer = os.fdopen(w_in, "wb", buffering=0)
        reader = os.fdopen(r_out, "rb")
        try:
            # 1. Start slow tool call id=10
            writer.write(
                (json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "slow_test_tool", "arguments": {}}}) + "\n").encode("utf-8")
            )
            self.assertTrue(slow_started.wait(timeout=1.5))

            # 2. Send ping id=11 while id=10 is still blocked -> must arrive immediately!
            t0 = time.monotonic()
            writer.write((json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}) + "\n").encode("utf-8"))
            ping_line = reader.readline()
            self.assertLess(time.monotonic() - t0, 0.3)
            ping_resp = json.loads(ping_line.decode("utf-8"))
            self.assertEqual(ping_resp["id"], 11)

            # 3. Cancel id=10 -> server aborts worker and suppresses stale response
            writer.write(
                (json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 10}}) + "\n").encode("utf-8")
            )
            self.assertTrue(slow_aborted.wait(timeout=1.5))

            # 4. Verify large output truncation & compact deduplication on non-cancelled call id=12
            slow_started.clear()
            writer.write(
                (json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "slow_test_tool", "arguments": {}}}) + "\n").encode("utf-8")
            )
            resp12 = json.loads(reader.readline().decode("utf-8"))
            self.assertEqual(resp12["id"], 12)
            sc = resp12["result"]["structuredContent"]
            self.assertTrue(sc["text_truncated"])
            self.assertEqual(sc["text_total_chars"], 25_000)
            self.assertLessEqual(len(sc["text"]), 16_000)
        finally:
            writer.close()
            srv_thread.join(timeout=3.0)
            reader.close()
            srv_stdin.close()
            srv_stdout.close()

    def test_agent_state_mirror_watch_agent_and_watch_shell_cli(self) -> None:
        bridge_dir = Path(self.tmpdir.name) / "bridge_watch"
        mirror = AgentStateMirror(
            bridge_dir=bridge_dir,
            fetch_agents=lambda: {
                "ok": True,
                "result": {
                    "agents": [
                        {
                            "pane_id": "w1:p2",
                            "name": "codex-reviewer",
                            "agent": "codex",
                            "agent_status": "idle",
                        }
                    ]
                },
            },
        )
        daemon = HostBridgeDaemon(
            lambda _name, _args: {"ok": True},
            bridge_dir=bridge_dir,
            metadata={"version": "0.0.4"},
            poll_interval_sec=0.02,
            state_mirror=mirror,
            mirror_sync_interval_sec=60.0,
        )
        thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        thread.start()
        try:
            client = HostBridgeClient(bridge_dir=bridge_dir)
            for _ in range(50):
                if client.is_alive() and mirror.state_file.exists():
                    break
                time.sleep(0.02)
            self.assertTrue(client.is_alive())
            self.assertTrue(mirror.state_file.exists())

            submitted_at = time.time()

            def emit_transitions() -> None:
                time.sleep(0.10)
                mirror.on_event(
                    {
                        "seq": 10,
                        "timestamp": time.time(),
                        "event": "pane_agent_status_changed",
                        "data": {"pane_id": "w1:p2", "agent": "codex", "agent_status": "working"},
                    }
                )
                time.sleep(0.12)
                mirror.on_event(
                    {
                        "seq": 11,
                        "timestamp": time.time(),
                        "event": "pane_agent_status_changed",
                        "data": {"pane_id": "w1:p2", "agent": "codex", "agent_status": "done"},
                    }
                )

            emitter = threading.Thread(target=emit_transitions, daemon=True)
            emitter.start()

            res = watch_agent_state(
                "codex-reviewer",
                bridge_dir=bridge_dir,
                after_ts=submitted_at,
                min_activity_wait_ms=2000,
                timeout_ms=5000,
                poll_ms=50,
            )
            emitter.join(timeout=2.0)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["status"], "done")

            # Verify standalone `watch-shell` CLI subcommand
            jobs_dir = default_shell_jobs_dir(bridge_dir)
            log_path = jobs_dir / "job_demo.log"
            job_path = jobs_dir / "job_demo.json"
            log_path.write_text('{"status":"READY_FOR_AGENT"}\n', encoding="utf-8")
            _atomic_write_json(
                job_path,
                {
                    "job_id": "job_demo",
                    "status": "running",
                    "started_at": time.time(),
                    "pane_id": "w1:p5",
                    "log_file": str(log_path),
                },
            )

            def finish_job() -> None:
                time.sleep(0.15)
                _atomic_write_json(
                    job_path,
                    {
                        "job_id": "job_demo",
                        "status": "done",
                        "exit_code": 0,
                        "started_at": time.time() - 0.15,
                        "finished_at": time.time(),
                        "pane_id": "w1:p5",
                        "log_file": str(log_path),
                    },
                )

            threading.Thread(target=finish_job, daemon=True).start()
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "gemini_herdr_mcp.cli",
                    "watch-shell",
                    "job_demo",
                    "--bridge-dir",
                    str(bridge_dir),
                    "--timeout-ms",
                    "3000",
                    "--poll-ms",
                    "50",
                ],
                env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertTrue(parsed["ok"])
            self.assertEqual(parsed["exit_code"], 0)
            self.assertIn("READY_FOR_AGENT", parsed["output"])
        finally:
            daemon.stop()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
