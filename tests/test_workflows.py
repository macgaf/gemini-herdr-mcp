"""Unit tests for herdr_delegate_agent and herdr_run_shell orchestration workflows."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from gemini_herdr_mcp.bridge import watch_shell_job
from gemini_herdr_mcp.cli_runner import HerdrCliRunner
from gemini_herdr_mcp.config import ServerConfig
from gemini_herdr_mcp.event_tap import HerdrEventTap
from gemini_herdr_mcp.mcp_protocol import McpDispatcher
from gemini_herdr_mcp.tools import build_herdr_tools
from gemini_herdr_mcp.workflows import delegate_to_agent, run_in_dedicated_shell


class StatefulHerdrMock(HerdrCliRunner):
    """Simulates a stateful Herdr 0.9.5 server for workflow testing."""

    def __init__(self, config: ServerConfig) -> None:
        super().__init__(config)
        self.calls: List[List[str]] = []
        self.workspaces: List[Dict[str, Any]] = [
            {
                "workspace_id": "w1",
                "label": "svg-motion-forge",
                "active_tab_id": "w1:t1",
                "focused": True,
                "pane_count": 1,
                "tab_count": 1,
                "agent_status": "idle",
            }
        ]
        self.tabs: List[Dict[str, Any]] = [
            {
                "tab_id": "w1:t1",
                "workspace_id": "w1",
                "label": "1",
                "focused": True,
                "pane_count": 1,
            }
        ]
        self.panes: List[Dict[str, Any]] = [
            {
                "pane_id": "w1:p1",
                "tab_id": "w1:t1",
                "label": None,
                "cwd": "/Users/macgaffin/git_local/svg-motion-forge",
                "focused": True,
                "agent": None,
            }
        ]
        self.agents: List[Dict[str, Any]] = []
        self.process_map: Dict[str, Dict[str, Any]] = {}
        self.next_tab_idx = 2
        self.next_pane_idx = 2
        self.last_shell_output = ""
        self.shell_completion_delay_sec: float = 0.0

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_ms: Optional[int] = None,
        expect_json: bool = True,
        include_machine: bool = True,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        argv = list(args)
        self.calls.append(argv)

        if argv[:2] == ["workspace", "list"]:
            return {"ok": True, "result": {"workspaces": list(self.workspaces)}}

        if argv[:2] == ["agent", "list"]:
            return {"ok": True, "result": {"agents": list(self.agents)}}

        if argv[:2] == ["tab", "list"]:
            return {"ok": True, "result": {"tabs": list(self.tabs)}}

        if argv[:2] == ["tab", "create"]:
            new_tab_id = f"w1:t{self.next_tab_idx}"
            self.next_tab_idx += 1
            new_pane_id = f"w1:p{self.next_pane_idx}"
            self.next_pane_idx += 1
            label = argv[argv.index("--label") + 1] if "--label" in argv else str(self.next_tab_idx - 1)
            cwd = argv[argv.index("--cwd") + 1] if "--cwd" in argv else "/Users/macgaffin/git_local/svg-motion-forge"
            new_tab = {
                "tab_id": new_tab_id,
                "workspace_id": "w1",
                "label": label,
                "focused": False,
                "pane_count": 1,
            }
            new_pane = {
                "pane_id": new_pane_id,
                "tab_id": new_tab_id,
                "label": None,
                "cwd": cwd,
                "focused": False,
                "agent": None,
            }
            self.tabs.append(new_tab)
            self.panes.append(new_pane)
            return {"ok": True, "result": {"type": "tab_created", "tab": new_tab, "root_pane": new_pane}}

        if argv[:2] == ["pane", "list"]:
            return {"ok": True, "result": {"panes": list(self.panes)}}

        if argv[:2] == ["pane", "layout"]:
            pid = argv[-1]
            return {
                "ok": True,
                "result": {
                    "layout": {
                        "panes": [
                            {"pane_id": pid, "focused": True, "rect": {"x": 0, "y": 0, "width": 180, "height": 45}}
                        ]
                    }
                },
            }

        if argv[:2] == ["pane", "split"]:
            new_id = f"w1:p{self.next_pane_idx}"
            self.next_pane_idx += 1
            new_pane = {
                "pane_id": new_id,
                "tab_id": "w1:t1",
                "label": None,
                "cwd": "/Users/macgaffin/git_local/svg-motion-forge",
                "focused": False,
                "agent": None,
            }
            self.panes.append(new_pane)
            return {"ok": True, "result": {"pane": new_pane}}

        if argv[:2] == ["pane", "rename"]:
            pid, label = argv[2], argv[3]
            for p in self.panes:
                if p["pane_id"] == pid:
                    p["label"] = label
            return {"ok": True, "result": {}}

        if argv[:2] == ["pane", "process-info"]:
            pid = argv[-1]
            pinfo = self.process_map.get(
                pid,
                {
                    "pane_id": pid,
                    "shell_pid": 1001,
                    "foreground_processes": [{"pid": 1001, "name": "-zsh"}],
                },
            )
            return {"ok": True, "result": {"process_info": pinfo}}

        if argv[:2] == ["agent", "start"]:
            name = argv[2]
            kind = argv[argv.index("--kind") + 1]
            pid = argv[argv.index("--pane") + 1]
            rec = {
                "name": name,
                "agent": kind,
                "pane_id": pid,
                "agent_status": "idle",
                "launch_pending": False,
            }
            self.agents.append(rec)
            for p in self.panes:
                if p["pane_id"] == pid:
                    p["agent"] = kind
            return {"ok": True, "result": {"agent": rec}}

        if argv[:2] == ["agent", "prompt"]:
            return {"ok": True, "result": {"submitted": True}}

        if argv[:2] == ["agent", "get"]:
            target = argv[2]
            for a in self.agents:
                if a.get("name") == target or a.get("pane_id") == target:
                    return {"ok": True, "result": {"agent": a}}
            return {"ok": True, "result": {}}

        if argv[:2] == ["agent", "read"]:
            return {"ok": True, "text": f"Agent [{argv[2]}] finished task."}

        if argv[:2] == ["pane", "run"]:
            cmd_str = argv[3]
            m_job = re.search(r"([^\s'\"]+/jobs/[a-zA-Z0-9_]+\.sh)", cmd_str)
            if m_job:
                sh_path = Path(m_job.group(1))
                job_file = sh_path.with_suffix(".json")
                log_file = sh_path.with_suffix(".log")
                delay = self.shell_completion_delay_sec

                def _complete_job() -> None:
                    if delay > 0:
                        time.sleep(delay)
                    sh_path.unlink(missing_ok=True)
                    log_file.write_text("hello from herdr shell\n", encoding="utf-8")
                    doc = json.loads(job_file.read_text(encoding="utf-8")) if job_file.exists() else {}
                    doc.update({"status": "done", "exit_code": 0, "finished_at": round(time.time(), 3)})
                    job_file.write_text(json.dumps(doc), encoding="utf-8")

                if delay > 0:
                    threading.Thread(target=_complete_job, daemon=True).start()
                else:
                    _complete_job()
            return {"ok": True, "result": {}}

        if argv[:2] == ["pane", "wait-output"]:
            return {"ok": True, "result": {"matched": True}}

        if argv[:2] == ["pane", "read"]:
            return {"ok": True, "text": self.last_shell_output or "pane preview"}

        return {"ok": True, "result": {}}


class WorkflowMacroToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.bridge_dir = Path(self.tmpdir.name) / "bridge"
        self.cfg = ServerConfig(
            herdr_bin="/opt/homebrew/bin/herdr",
            socket_path=Path(self.tmpdir.name) / "herdr.sock",
            config_path=Path(self.tmpdir.name) / "config.toml",
            state_file=Path(self.tmpdir.name) / "oauth.json",
        )
        self.mock = StatefulHerdrMock(self.cfg)
        self.tap = HerdrEventTap(self.cfg)
        self.tools = build_herdr_tools(self.mock, self.tap)
        self.dispatcher = McpDispatcher(self.tools, enable_bridge_fallback=False)

    def tearDown(self) -> None:
        self.tap.stop()
        self.tmpdir.cleanup()

    def _call(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        resp = self.dispatcher.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        )
        assert resp is not None
        return resp["result"]["structuredContent"]

    def test_delegate_agent_missing_space_stops_and_prompts(self) -> None:
        res = self._call(
            "herdr_delegate_agent",
            {"project_name": "nonexistent-proj", "agent_kind": "codex", "prompt": "review code"},
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "workspace_not_found")
        self.assertEqual(res["error"]["available_workspaces"][0]["label"], "svg-motion-forge")

    def test_delegate_agent_creates_once_reuses_idle_and_stops_when_busy(self) -> None:
        first = delegate_to_agent(
            self.mock,
            project_name="svg-motion-forge",
            agent_kind="codex",
            prompt="review PR 1",
            session_name="motion-forge-001-kpx",
            slash_delay_sec=0.0,
        )
        self.assertTrue(first["ok"], first)
        self.assertFalse(first["reused_existing_panel"])
        self.assertEqual(first["pane_id"], "w1:p2")
        self.assertEqual(first["session"]["session_action"], "named_initial_session")
        self.assertEqual(first["session"]["commands_sent"], ["/rename motion-forge-001-kpx"])

        self.mock.calls.clear()
        second = delegate_to_agent(
            self.mock,
            project_name="svg-motion-forge",
            agent_kind="codex",
            prompt="review PR 2",
            session_name="motion-forge-001-kpx",
            slash_delay_sec=0.0,
        )
        self.assertTrue(second["ok"], second)
        self.assertTrue(second["reused_existing_panel"])
        self.assertEqual(second["session"]["session_action"], "reused_matching_session")
        prompt_calls = [c for c in self.mock.calls if c[:2] == ["agent", "prompt"]]
        self.assertEqual(len(prompt_calls), 1)
        self.assertIn("--wait", prompt_calls[0])

        self.mock.calls.clear()
        switched = delegate_to_agent(
            self.mock,
            project_name="svg-motion-forge",
            agent_kind="codex",
            prompt="review PR 3",
            session_name="motion-forge-002-zqw",
            slash_delay_sec=0.0,
        )
        self.assertTrue(switched["ok"], switched)
        self.assertEqual(switched["session"]["session_action"], "created_new_session_and_renamed")
        self.assertEqual(
            switched["session"]["commands_sent"],
            ["/new", "/rename motion-forge-002-zqw"],
        )
        prompt_calls = [c for c in self.mock.calls if c[:2] == ["agent", "prompt"]]
        self.assertEqual(len(prompt_calls), 3)
        self.assertNotIn("--wait", prompt_calls[0])
        self.assertEqual(prompt_calls[0][3], "/new")
        self.assertNotIn("--wait", prompt_calls[1])
        self.assertEqual(prompt_calls[1][3], "/rename motion-forge-002-zqw")
        self.assertIn("--wait", prompt_calls[2])

        claude_init = delegate_to_agent(
            self.mock,
            project_name="svg-motion-forge",
            agent_kind="claude",
            prompt="task 1",
            session_name="motion-forge-001-kpx",
            slash_delay_sec=0.0,
        )
        self.assertTrue(claude_init["ok"])
        claude_switch = delegate_to_agent(
            self.mock,
            project_name="svg-motion-forge",
            agent_kind="claude",
            prompt="task 2",
            session_name="motion-forge-002-zqw",
            slash_delay_sec=0.0,
        )
        self.assertEqual(
            claude_switch["session"]["commands_sent"],
            ["/clear", "/rename motion-forge-002-zqw"],
        )

        self.mock.agents[0]["agent_status"] = "working"
        third = delegate_to_agent(
            self.mock,
            project_name="svg-motion-forge",
            agent_kind="codex",
            prompt="review PR 4",
            session_name="motion-forge-002-zqw",
            slash_delay_sec=0.0,
        )
        self.assertFalse(third["ok"])
        self.assertEqual(third["error"]["code"], "agent_busy_or_blocked")

    def test_run_shell_creates_dedicated_tab_reuses_and_hands_off_to_watch_shell(self) -> None:
        miss = self._call("herdr_run_shell", {"project_name": "other-repo", "command": "pytest"})
        self.assertFalse(miss["ok"])
        self.assertEqual(miss["error"]["code"], "workspace_not_found")

        # Even if a legacy split pane labeled 'gemini-shell' exists in another tab, ignore it and create a standalone tab.
        self.mock.panes.append(
            {
                "pane_id": "w1:p99",
                "tab_id": "w1:t1",
                "label": "gemini-shell",
                "cwd": "/Users/macgaffin/git_local/svg-motion-forge",
                "focused": False,
                "agent": None,
            }
        )
        self.mock.calls.clear()
        r1 = run_in_dedicated_shell(
            self.mock,
            project_name="svg-motion-forge",
            command="echo hi",
            bridge_dir=self.bridge_dir,
        )
        self.assertTrue(r1["ok"], r1)
        self.assertFalse(r1["reused_existing_panel"])
        self.assertEqual(r1["tab_id"], "w1:t2")
        self.assertEqual(r1["pane_id"], "w1:p2")
        self.assertEqual(r1["panel_label"], "gemini-shell")
        self.assertEqual(r1["exit_code"], 0)
        self.assertEqual(r1["output"], "hello from herdr shell")
        self.assertFalse(any(c[:2] == ["pane", "split"] for c in self.mock.calls))
        tab_creates = [c for c in self.mock.calls if c[:2] == ["tab", "create"]]
        self.assertEqual(len(tab_creates), 1)
        self.assertIn("--no-focus", tab_creates[0])
        self.assertIn("gemini-shell", tab_creates[0])

        # Slow command with fast_wait_ms gracefully hands off to watch-shell without erroring
        self.mock.shell_completion_delay_sec = 0.45
        r_handoff = run_in_dedicated_shell(
            self.mock,
            project_name="svg-motion-forge",
            command="node autoloop.mjs step-commit",
            fast_wait_ms=150,
            bridge_dir=self.bridge_dir,
        )
        self.assertTrue(r_handoff["ok"], r_handoff)
        self.assertTrue(r_handoff["running"])
        self.assertTrue(r_handoff["handed_off_to_watch"])
        self.assertIn("watch-shell", r_handoff["watch_command"])

        settled = watch_shell_job(
            r_handoff["job_id"],
            bridge_dir=self.bridge_dir,
            timeout_ms=3000,
            poll_ms=50,
        )
        self.assertTrue(settled["ok"], settled)
        self.assertTrue(settled["matched"])
        self.assertEqual(settled["exit_code"], 0)
        self.assertEqual(settled["output"], "hello from herdr shell")
        self.mock.shell_completion_delay_sec = 0.0

        self.mock.process_map["w1:p2"] = {
            "pane_id": "w1:p2",
            "shell_pid": 1001,
            "foreground_processes": [{"pid": 2048, "name": "python3", "cmdline": "python3 train.py"}],
        }
        r3 = run_in_dedicated_shell(
            self.mock,
            project_name="svg-motion-forge",
            command="ls",
            bridge_dir=self.bridge_dir,
        )
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"]["code"], "shell_panel_busy")


if __name__ == "__main__":
    unittest.main()
