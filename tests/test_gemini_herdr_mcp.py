"""Comprehensive test suite for gemini-herdr-mcp."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from gemini_herdr_mcp.cli_runner import HerdrCliError, HerdrCliRunner
from gemini_herdr_mcp.config import (
    ServerConfig,
    detect_real_user_home,
    discover_herdr_binary,
    discover_socket_path,
)
from gemini_herdr_mcp.event_tap import HerdrEventTap
from gemini_herdr_mcp.mcp_protocol import McpDispatcher
from gemini_herdr_mcp.oauth_provider import (
    OAuthStateStore,
    b64url_nopad,
    is_allowed_redirect_uri,
    verify_pkce_s256,
)
from gemini_herdr_mcp.stdio_server import run_stdio_server
from gemini_herdr_mcp.tools import build_herdr_tools


class FakeRunner(HerdrCliRunner):
    """Records CLI calls and returns deterministic payloads without spawning processes."""

    def __init__(self, config: ServerConfig) -> None:
        super().__init__(config)
        self.calls: List[List[str]] = []
        self.mock_responses: Dict[str, Any] = {}

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_ms: Optional[int] = None,
        expect_json: bool = True,
        include_machine: bool = True,
    ) -> Dict[str, Any]:
        argv = list(args)
        self.calls.append(argv)
        key = " ".join(argv[:2])
        if key in self.mock_responses:
            val = self.mock_responses[key]
            if isinstance(val, Exception):
                raise val
            return val
        if not expect_json:
            return {"ok": True, "text": f"output for: {' '.join(argv)}"}
        return {"ok": True, "result": {"args": argv, "timeout_ms": timeout_ms}}


class GeminiHerdrMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cfg = ServerConfig(
            herdr_bin="/opt/homebrew/bin/herdr",
            socket_path=Path(self.tmpdir.name) / "herdr.sock",
            config_path=Path(self.tmpdir.name) / "config.toml",
            state_file=Path(self.tmpdir.name) / "oauth_state.json",
        )
        self.runner = FakeRunner(self.cfg)
        self.tap = HerdrEventTap(self.cfg)
        self.tools = build_herdr_tools(self.runner, self.tap)

    def tearDown(self) -> None:
        self.tap.stop()
        self.tmpdir.cleanup()

    def _assert_gemini_clean_schema(self, node: Any, path: str) -> None:
        forbidden_keys = {"anyOf", "oneOf", "allOf", "$ref", "$defs", "definitions"}
        if isinstance(node, dict):
            overlap = forbidden_keys.intersection(node.keys())
            self.assertFalse(
                overlap, f"Forbidden Gemini-incompatible keys {overlap} at {path}"
            )
            t = node.get("type")
            self.assertNotIsInstance(
                t, list, f"Union type array {t} is forbidden in Gemini schemas at {path}"
            )
            self.assertNotEqual(t, "null", f"Null type forbidden at {path}")
            for k, v in node.items():
                self._assert_gemini_clean_schema(v, f"{path}.{k}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                self._assert_gemini_clean_schema(item, f"{path}[{idx}]")

    def test_all_44_tool_schemas_are_strictly_gemini_compatible(self) -> None:
        self.assertEqual(len(self.tools), 44)
        names = [t.name for t in self.tools]
        self.assertEqual(len(names), len(set(names)), "Duplicate tool names found")

        for tool in self.tools:
            mcp_dict = tool.to_mcp_dict()
            schema = mcp_dict["inputSchema"]
            self.assertEqual(schema.get("type"), "object", tool.name)
            props = schema.get("properties", {})
            self.assertIsInstance(props, dict)
            for prop_name, prop_schema in props.items():
                self.assertIn(
                    "description",
                    prop_schema,
                    f"Missing parameter description on {tool.name}.{prop_name}",
                )
            for req_field in schema.get("required", []):
                self.assertIn(req_field, props, f"{tool.name} required field missing from properties")
            self._assert_gemini_clean_schema(schema, tool.name)

            ann = mcp_dict["annotations"]
            self.assertIn("readOnlyHint", ann)
            self.assertIn("destructiveHint", ann)

    def test_sandbox_home_and_binary_discovery(self) -> None:
        real_home = detect_real_user_home()
        self.assertNotIn("/.gemini/users/", str(real_home))
        sock = discover_socket_path()
        self.assertEqual(sock, real_home / ".config" / "herdr" / "herdr.sock")
        if os.path.exists("/opt/homebrew/bin/herdr"):
            old_path = os.environ.get("PATH", "")
            try:
                os.environ["PATH"] = "/usr/bin:/bin"
                self.assertEqual(discover_herdr_binary(), "/opt/homebrew/bin/herdr")
            finally:
                os.environ["PATH"] = old_path

    def test_agent_tools_and_composite_dispatch(self) -> None:
        dispatcher = McpDispatcher(self.tools)

        # Test agent_list workspace/kind filtering
        self.runner.mock_responses["agent list"] = {
            "ok": True,
            "result": {
                "agents": [
                    {"name": "reviewer", "pane_id": "w1:p2", "kind": "codex", "status": "idle"},
                    {"name": "builder", "pane_id": "w2:p1", "kind": "claude", "status": "working"},
                ]
            },
        }
        resp = dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "agent_list",
                    "arguments": {"workspace_id": "w1", "kind": "codex"},
                },
            }
        )
        structured = resp["result"]["structuredContent"]
        self.assertEqual(len(structured["result"]["agents"]), 1)
        self.assertEqual(structured["result"]["agents"][0]["name"], "reviewer")

        # Test agent_dispatch_and_read composite helper
        disp_resp = dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "agent_dispatch_and_read",
                    "arguments": {
                        "target": "reviewer",
                        "text": "Run dual-axis review.",
                        "timeout_ms": 60000,
                        "lines": 150,
                    },
                },
            }
        )
        self.assertFalse(disp_resp["result"]["isError"])
        sc = disp_resp["result"]["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertIn("output for: agent read reviewer --source recent-unwrapped --lines 150", sc["output"])

        # Test CLI error propagation into MCP isError=True structured response
        self.runner.mock_responses["agent prompt"] = HerdrCliError(
            "Agent is waiting on an approval dialog",
            code="agent_blocked",
            exit_code=1,
        )
        err_resp = dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "agent_prompt",
                    "arguments": {"target": "reviewer", "text": "hello"},
                },
            }
        )
        self.assertTrue(err_resp["result"]["isError"])
        self.assertEqual(
            err_resp["result"]["structuredContent"]["error"]["code"], "agent_blocked"
        )

    def test_read_only_mode_hides_and_blocks_mutating_tools(self) -> None:
        ro_dispatcher = McpDispatcher(self.tools, read_only_mode=True)
        listed = ro_dispatcher.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        listed_names = {t["name"] for t in listed["result"]["tools"]}
        self.assertIn("agent_list", listed_names)
        self.assertIn("agent_read", listed_names)
        self.assertNotIn("agent_prompt", listed_names)
        self.assertNotIn("pane_close", listed_names)

        blocked = ro_dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "agent_prompt", "arguments": {"target": "x", "text": "y"}},
            }
        )
        self.assertTrue(blocked["result"]["isError"])
        self.assertEqual(
            blocked["result"]["structuredContent"]["error"]["code"], "read_only_mode"
        )

    def test_stdio_newline_and_content_length_framing(self) -> None:
        dispatcher = McpDispatcher(self.tools)
        init_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": "init-1",
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "GeminiMacOS"}},
            }
        ).encode("utf-8")
        notif_msg = json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}
        ).encode("utf-8")
        ping_body = json.dumps(
            {"jsonrpc": "2.0", "id": "ping-1", "method": "ping"}
        ).encode("utf-8")
        cl_frame = f"Content-Length: {len(ping_body)}\r\n\r\n".encode("ascii") + ping_body

        stdin = io.BytesIO(init_msg + b"\n" + notif_msg + b"\n" + cl_frame)
        stdout = io.BytesIO()
        rc = run_stdio_server(dispatcher, stdin=stdin, stdout=stdout)
        self.assertEqual(rc, 0)

        raw_out = stdout.getvalue()
        first_line, rest = raw_out.split(b"\n", 1)
        init_resp = json.loads(first_line.decode("utf-8"))
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-06-18")
        self.assertTrue(rest.startswith(b"Content-Length:"))
        _, ping_json = rest.split(b"\r\n\r\n", 1)
        ping_resp = json.loads(ping_json.decode("utf-8"))
        self.assertEqual(ping_resp["id"], "ping-1")

    def test_oauth_2_1_dcr_pkce_s256_and_refresh_flow(self) -> None:
        store = OAuthStateStore(
            state_file=Path(self.tmpdir.name) / "oauth_test.json",
            auth_secret="local-admin-secret",
        )
        cb_uri = "https://example-callback.invalid/oauth/cb"
        self.assertTrue(is_allowed_redirect_uri(cb_uri))
        self.assertFalse(is_allowed_redirect_uri("http://evil.example.com/cb"))

        reg = store.register_client(
            {
                "client_name": "Gemini Connected App",
                "redirect_uris": [cb_uri],
                "token_endpoint_auth_method": "none",
            }
        )
        cid = reg["client_id"]

        verifier = "v_9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d2e1f0a9b8c7d"
        challenge = b64url_nopad(hashlib.sha256(verifier.encode("ascii")).digest())
        self.assertTrue(verify_pkce_s256(verifier, challenge))

        created, err = store.create_pending_consent(
            client_id=cid,
            redirect_uri=cb_uri,
            state="xyz-state",
            code_challenge=challenge,
            code_challenge_method="S256",
            scope="herdr:control",
        )
        self.assertIsNone(err)
        req_id, pin = created  # type: ignore[misc]

        # Wrong PIN rejected
        bad_outcome, bad_err = store.complete_pending_consent(
            req_id=req_id, verification_code="000000", approve=True
        )
        self.assertIsNone(bad_outcome)
        self.assertIsNotNone(bad_err)

        # Correct PIN issues single-use authorization code
        outcome, ok_err = store.complete_pending_consent(
            req_id=req_id, verification_code=pin, approve=True
        )
        self.assertIsNone(ok_err)
        auth_code = outcome["code"]  # type: ignore[index]

        # Exchange code with valid PKCE verifier
        tokens, tok_err = store.exchange_code(
            code=auth_code,
            client_id=cid,
            client_secret=None,
            redirect_uri=cb_uri,
            code_verifier=verifier,
        )
        self.assertIsNone(tok_err)
        assert tokens is not None
        self.assertTrue(store.verify_bearer_token(tokens["access_token"]))

        # Replay of single-use auth_code must fail
        replay_tokens, replay_err = store.exchange_code(
            code=auth_code,
            client_id=cid,
            client_secret=None,
            redirect_uri=cb_uri,
            code_verifier=verifier,
        )
        self.assertIsNone(replay_tokens)
        self.assertEqual(replay_err[0], "invalid_grant")  # type: ignore[index]

        # Rotate refresh token
        refreshed, ref_err = store.exchange_refresh_token(
            refresh_token=tokens["refresh_token"],
            client_id=cid,
            client_secret=None,
        )
        self.assertIsNone(ref_err)
        assert refreshed is not None
        self.assertTrue(store.verify_bearer_token(refreshed["access_token"]))

    def test_launcher_subprocess_stdio_roundtrip(self) -> None:
        launcher = REPO_ROOT / "bin" / "gemini-herdr-mcp"
        req_lines = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            ]
        ) + "\n"
        # Simulate stripped GUI PATH like com.google.GeminiMacOS
        minimal_env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": os.environ.get("HOME", "/tmp")}
        proc = subprocess.run(
            [str(launcher), "--transport", "stdio"],
            input=req_lines,
            text=True,
            capture_output=True,
            env=minimal_env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out_lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
        self.assertEqual(len(out_lines), 2)
        tools_msg = json.loads(out_lines[1])
        self.assertEqual(len(tools_msg["result"]["tools"]), 44)


if __name__ == "__main__":
    unittest.main()
