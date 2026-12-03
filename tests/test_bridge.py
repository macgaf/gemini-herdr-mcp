"""Unit and integration tests for the sandbox-safe HostBridgeDaemon, AgentStateMirror & watch-agent."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from gemini_herdr_mcp.bridge import (
    AgentStateMirror,
    HostBridgeClient,
    HostBridgeDaemon,
    watch_agent_state,
)
from gemini_herdr_mcp.cli_runner import HerdrCliError
from gemini_herdr_mcp.config import ServerConfig
from gemini_herdr_mcp.event_tap import HerdrEventTap
from gemini_herdr_mcp.mcp_protocol import McpDispatcher
from gemini_herdr_mcp.tools import build_herdr_tools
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
            metadata={"version": "0.0.1"},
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

    def test_agent_state_mirror_and_watch_agent_event_transitions(self) -> None:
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
            metadata={"version": "0.0.1"},
            poll_interval_sec=0.02,
            state_mirror=mirror,
            mirror_sync_interval_sec=60.0,
        )
        thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        thread.start()
        try:
            # Wait for heartbeat and seeded agents.json
            client = HostBridgeClient(bridge_dir=bridge_dir)
            for _ in range(50):
                if client.is_alive() and mirror.state_file.exists():
                    break
                time.sleep(0.02)
            self.assertTrue(client.is_alive())
            self.assertTrue(mirror.state_file.exists())

            submitted_at = time.time()

            def emit_transitions() -> None:
                time.sleep(0.12)
                mirror.on_event(
                    {
                        "seq": 10,
                        "timestamp": time.time(),
                        "event": "pane_agent_status_changed",
                        "data": {"pane_id": "w1:p2", "agent": "codex", "agent_status": "working"},
                    }
                )
                time.sleep(0.15)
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
            self.assertTrue(res["matched"])
            self.assertEqual(res["pane_id"], "w1:p2")
            self.assertEqual(res["status"], "done")
            self.assertTrue(res["saw_working"])
            self.assertFalse(res["needs_user_action"])

            # Verify immediate exit on 'blocked' via standalone CLI subcommand
            mirror.on_event(
                {
                    "seq": 12,
                    "timestamp": time.time(),
                    "event": "pane_agent_status_changed",
                    "data": {"pane_id": "w1:p2", "agent": "codex", "agent_status": "blocked"},
                }
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "gemini_herdr_mcp.cli",
                    "watch-agent",
                    "w1:p2",
                    "--bridge-dir",
                    str(bridge_dir),
                    "--timeout-ms",
                    "2000",
                    "--poll-ms",
                    "50",
                ],
                env={**__import__("os").environ, "PYTHONPATH": str(REPO_ROOT / "src")},
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed["status"], "blocked")
            self.assertTrue(parsed["needs_user_action"])
        finally:
            daemon.stop()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
