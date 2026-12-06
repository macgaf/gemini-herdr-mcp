"""CLI entrypoint for gemini-herdr-mcp (stdio + bridge + watch-agent + watch-shell + Streamable HTTP + doctor)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .bridge import (
    DEFAULT_OUTPUT_MAX_CHARS,
    AgentStateMirror,
    HostBridgeClient,
    HostBridgeDaemon,
    default_agent_state_file,
    default_bridge_dir,
    default_shell_jobs_dir,
    watch_agent_state,
    watch_shell_job,
)
from .cli_runner import HerdrCliError, HerdrCliRunner
from .config import ServerConfig, detect_real_user_home
from .event_tap import HerdrEventTap
from .http_server import create_http_server
from .mcp_protocol import McpDispatcher
from .oauth_provider import OAuthStateStore
from .stdio_server import run_stdio_server
from .tools import build_herdr_tools


def _configure_logging(level_name: str) -> None:
    lvl = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=lvl,
        stream=sys.stderr,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    )


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--transport",
        choices=["stdio", "http", "streamable-http"],
        default=None,
        help="MCP transport mode: 'stdio' (default, for Gemini Mac Local MCP) or 'http' (Streamable HTTP + OAuth 2.1 for Cloud MCP).",
    )
    parser.add_argument("--herdr-bin", default=None, help="Explicit path to herdr binary.")
    parser.add_argument("--socket-path", default=None, help="Explicit path to Herdr Unix socket.")
    parser.add_argument("--config-path", default=None, help="Explicit path to Herdr config.toml.")
    parser.add_argument("--session", default=None, help="Target a named Herdr session.")
    parser.add_argument("--machine", default=None, help="Target a saved Herdr SSH machine profile.")
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=None,
        help="Expose only read-only inspection tools.",
    )
    parser.add_argument("--timeout-ms", type=int, default=None, help="Default CLI timeout in ms.")
    parser.add_argument("--log-level", default=None, help="Stderr log level (DEBUG, INFO, WARNING, ERROR).")
    parser.add_argument("--host", default=None, help="HTTP bind address (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=None, help="HTTP bind port (default 8765).")
    parser.add_argument(
        "--public-url",
        default=None,
        help="External HTTPS URL when exposed via Tailscale Funnel / Cloudflare Tunnel.",
    )
    parser.add_argument(
        "--auth-secret",
        default=None,
        help="Admin passcode for OAuth 2.1 pairing screen (and static Bearer token).",
    )
    parser.add_argument("--oauth-client-id", default=None, help="Pre-registered OAuth Client ID.")
    parser.add_argument("--oauth-client-secret", default=None, help="Pre-registered OAuth Client Secret.")
    parser.add_argument(
        "--no-auth",
        action="store_true",
        default=None,
        help="Disable OAuth on 127.0.0.1 loopback HTTP for local testing.",
    )


def _config_from_ns(ns: argparse.Namespace) -> ServerConfig:
    transport = getattr(ns, "transport", None)
    if transport == "streamable-http":
        transport = "http"
    return ServerConfig.from_env_and_args(
        herdr_bin=getattr(ns, "herdr_bin", None),
        socket_path=getattr(ns, "socket_path", None),
        config_path=getattr(ns, "config_path", None),
        session=getattr(ns, "session", None),
        machine=getattr(ns, "machine", None),
        read_only=getattr(ns, "read_only", None),
        default_timeout_ms=getattr(ns, "timeout_ms", None),
        log_level=getattr(ns, "log_level", None),
        transport=transport,
        host=getattr(ns, "host", None),
        port=getattr(ns, "port", None),
        public_base_url=getattr(ns, "public_url", None),
        no_auth=getattr(ns, "no_auth", None),
        auth_secret=getattr(ns, "auth_secret", None),
        oauth_client_id=getattr(ns, "oauth_client_id", None),
        oauth_client_secret=getattr(ns, "oauth_client_secret", None),
    )


def _run_doctor(config: ServerConfig) -> int:
    runner = HerdrCliRunner(config)
    event_tap = HerdrEventTap(config)
    tools = build_herdr_tools(runner, event_tap)
    bridge_client = HostBridgeClient()
    state_file = default_agent_state_file()
    jobs_dir = default_shell_jobs_dir()

    report = {
        "version": __version__,
        "real_user_home": str(detect_real_user_home()),
        "installed_homebrew_bin_exists": Path("/opt/homebrew/bin/gemini-herdr-mcp").exists(),
        "herdr_bin": config.herdr_bin,
        "herdr_bin_exists": os.path.isfile(config.herdr_bin) and os.access(config.herdr_bin, os.X_OK),
        "socket_path": str(config.socket_path),
        "direct_socket_accessible": os.access(str(config.socket_path), os.R_OK | os.W_OK),
        "host_bridge_dir": str(default_bridge_dir()),
        "host_bridge_alive": bridge_client.is_alive(),
        "host_bridge_heartbeat": bridge_client.heartbeat_info(),
        "agent_state_file": str(state_file),
        "agent_state_file_exists": state_file.exists(),
        "shell_jobs_dir": str(jobs_dir),
        "shell_jobs_dir_exists": jobs_dir.exists(),
        "tool_count": len(tools),
        "read_only_tool_count": sum(1 for t in tools if t.read_only),
    }

    try:
        ver = runner.run(["--version"], expect_json=False, include_machine=False)
        report["herdr_version"] = ver.get("text", "").strip()
    except HerdrCliError as exc:
        report["herdr_version_error"] = str(exc)

    try:
        status = runner.run(["status", "--json"], include_machine=False)
        report["herdr_status"] = status
    except HerdrCliError as exc:
        if bridge_client.is_alive():
            report["herdr_status_via_bridge"] = bridge_client.call_tool("herdr_status", {})
        else:
            report["herdr_status_error"] = exc.to_dict()

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _run_print_config(config: ServerConfig) -> int:
    exe_path = (
        "/opt/homebrew/bin/gemini-herdr-mcp"
        if Path("/opt/homebrew/bin/gemini-herdr-mcp").exists()
        else "/opt/homebrew/bin/gemini-herdr-mcp (run ./install.sh first)"
    )
    oauth_store = OAuthStateStore(
        state_file=config.state_file,
        auth_secret=config.auth_secret,
        pre_client_id=config.oauth_client_id,
        pre_client_secret=config.oauth_client_secret,
    )

    output = {
        "1_gemini_macos_local_mcp_tab": {
            "name": "herdr",
            "command": "/opt/homebrew/bin/gemini-herdr-mcp --transport stdio",
        },
        "2_gemini_cloud_mcp_tab": {
            "step_1_start_server": "/opt/homebrew/bin/gemini-herdr-mcp --transport http --port 8765",
            "step_2_expose_https": f"tailscale funnel {config.port}",
            "step_3_url": "https://<your-machine>.<your-tailnet>.ts.net/mcp",
            "optional_oauth_credentials": {
                "client_id": oauth_store.default_client_id,
                "client_secret": oauth_store.default_client_secret,
            },
        },
        "installed_binary": exe_path,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _run_bridge(config: ServerConfig) -> int:
    runner = HerdrCliRunner(config)
    mirror = AgentStateMirror(fetch_agents=lambda: runner.run(["agent", "list"]))
    event_tap = HerdrEventTap(config, on_event=mirror.on_event)
    event_tap.ensure_started()
    tools = build_herdr_tools(runner, event_tap)
    host_dispatcher = McpDispatcher(
        tools,
        read_only_mode=config.read_only,
        socket_path=config.socket_path,
        enable_bridge_fallback=False,
    )
    daemon = HostBridgeDaemon(
        host_dispatcher.execute_tool_direct,
        metadata={
            "version": __version__,
            "herdr_bin": config.herdr_bin,
            "socket_path": str(config.socket_path),
        },
        state_mirror=mirror,
    )

    def _shutdown(_signum: int, _frame: object) -> None:
        daemon.stop()
        event_tap.stop()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        return daemon.serve_forever()
    finally:
        daemon.stop()
        event_tap.stop()


def _run_watch_agent(ns: argparse.Namespace) -> int:
    until_raw = str(getattr(ns, "until", "idle,done,blocked") or "idle,done,blocked")
    until_states = [s.strip() for s in until_raw.split(",") if s.strip()]
    bdir_arg = getattr(ns, "bridge_dir", None)
    bdir = Path(os.path.expanduser(bdir_arg)) if bdir_arg else None

    result = watch_agent_state(
        str(ns.target),
        bridge_dir=bdir,
        until=until_states,
        after_ts=float(getattr(ns, "after_ts", 0.0) or 0.0),
        min_activity_wait_ms=int(getattr(ns, "min_activity_wait_ms", 15_000) or 15_000),
        timeout_ms=int(getattr(ns, "watch_timeout_ms", 1_800_000) or 1_800_000),
        poll_ms=int(getattr(ns, "poll_ms", 250) or 250),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        return 2
    if result.get("timed_out"):
        return 124
    return 0


def _run_watch_shell(ns: argparse.Namespace) -> int:
    bdir_arg = getattr(ns, "bridge_dir", None)
    bdir = Path(os.path.expanduser(bdir_arg)) if bdir_arg else None

    result = watch_shell_job(
        str(ns.job),
        bridge_dir=bdir,
        timeout_ms=int(getattr(ns, "watch_timeout_ms", 1_800_000) or 1_800_000),
        poll_ms=int(getattr(ns, "poll_ms", 200) or 200),
        max_chars=int(getattr(ns, "max_chars", DEFAULT_OUTPUT_MAX_CHARS) or DEFAULT_OUTPUT_MAX_CHARS),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        return 2
    if result.get("timed_out"):
        return 124
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gemini-herdr-mcp",
        description="Gemini-compatible MCP server for controlling local Herdr workspaces, panes, and coding agents.",
    )
    parser.add_argument("--version", action="version", version=f"gemini-herdr-mcp {__version__}")
    _add_common_flags(parser)

    subparsers = parser.add_subparsers(dest="subcommand")

    p_serve = subparsers.add_parser("serve", help="Run the MCP server (default).")
    _add_common_flags(p_serve)

    p_bridge = subparsers.add_parser(
        "bridge",
        help="Run the host-side /private/tmp IPC bridge daemon (outside Gemini sandbox).",
    )
    _add_common_flags(p_bridge)

    p_watch = subparsers.add_parser(
        "watch-agent",
        help="Sandbox-safe local watcher that blocks on the bridge agents.json mirror until an agent settles.",
    )
    p_watch.add_argument("target", help="Agent pane_id (e.g. 'w1:p2') or unique agent name.")
    p_watch.add_argument(
        "--until",
        default="idle,done,blocked",
        help="Comma-separated settled states to match (default: idle,done,blocked).",
    )
    p_watch.add_argument(
        "--after-ts",
        type=float,
        default=0.0,
        help="Unix timestamp when the prompt was submitted (waits for working activity or post-submit transition).",
    )
    p_watch.add_argument(
        "--min-activity-wait-ms",
        type=int,
        default=15_000,
        help="Grace period in ms to observe working activity after --after-ts (default: 15000).",
    )
    p_watch.add_argument(
        "--timeout-ms",
        dest="watch_timeout_ms",
        type=int,
        default=1_800_000,
        help="Maximum watch duration in ms (default: 1800000 = 30 min).",
    )
    p_watch.add_argument(
        "--poll-ms",
        type=int,
        default=250,
        help="Local file check interval in ms (default: 250).",
    )
    p_watch.add_argument("--bridge-dir", default=None, help="Optional override for bridge directory.")
    p_watch.add_argument("--log-level", default="WARNING", help="Stderr log level.")

    p_watch_sh = subparsers.add_parser(
        "watch-shell",
        help="Sandbox-safe local watcher that blocks on jobs/<job_id>.json until a herdr_run_shell command exits.",
    )
    p_watch_sh.add_argument("job", help="Shell job_id returned by herdr_run_shell (or path to <job_id>.json).")
    p_watch_sh.add_argument(
        "--timeout-ms",
        dest="watch_timeout_ms",
        type=int,
        default=1_800_000,
        help="Maximum watch duration in ms (default: 1800000 = 30 min).",
    )
    p_watch_sh.add_argument(
        "--poll-ms",
        type=int,
        default=200,
        help="Local file check interval in ms (default: 200).",
    )
    p_watch_sh.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_OUTPUT_MAX_CHARS,
        help=f"Maximum output characters to print in JSON result (default: {DEFAULT_OUTPUT_MAX_CHARS}).",
    )
    p_watch_sh.add_argument("--bridge-dir", default=None, help="Optional override for bridge directory.")
    p_watch_sh.add_argument("--log-level", default="WARNING", help="Stderr log level.")

    p_doctor = subparsers.add_parser("doctor", help="Diagnose Herdr binary, socket path, and host bridge.")
    _add_common_flags(p_doctor)

    p_cfg = subparsers.add_parser("print-config", help="Print ready-to-paste Gemini Local MCP & Cloud MCP configs.")
    _add_common_flags(p_cfg)

    ns = parser.parse_args(argv)
    config = _config_from_ns(ns)
    _configure_logging(config.log_level)

    if ns.subcommand == "doctor":
        return _run_doctor(config)

    if ns.subcommand == "print-config":
        return _run_print_config(config)

    if ns.subcommand == "bridge":
        return _run_bridge(config)

    if ns.subcommand == "watch-agent":
        return _run_watch_agent(ns)

    if ns.subcommand == "watch-shell":
        return _run_watch_shell(ns)

    runner = HerdrCliRunner(config)
    event_tap = HerdrEventTap(config)
    tools = build_herdr_tools(runner, event_tap)
    dispatcher = McpDispatcher(
        tools,
        read_only_mode=config.read_only,
        socket_path=config.socket_path,
        enable_bridge_fallback=(config.transport != "http"),
    )
    readonly_dispatcher = McpDispatcher(
        tools,
        read_only_mode=True,
        socket_path=config.socket_path,
        enable_bridge_fallback=(config.transport != "http"),
    )

    try:
        if config.transport == "http":
            httpd = create_http_server(config, dispatcher, readonly_dispatcher)
            base_display = config.public_base_url or f"http://{config.host}:{config.port}"
            store = httpd.oauth_store
            sys.stderr.write(
                "\n============================================================\n"
                f" gemini-herdr-mcp v{__version__} (Streamable HTTP + OAuth 2.1)\n"
                "============================================================\n"
                f" Listening on       : http://{config.host}:{config.port}\n"
                f" MCP Endpoint       : {base_display.rstrip('/')}/mcp\n"
                f" Read-Only Endpoint : {base_display.rstrip('/')}/mcp/readonly\n"
                f" Herdr Binary       : {config.herdr_bin}\n"
                f" Herdr Socket       : {config.socket_path}\n"
                f" Auth Secret        : {store.auth_secret}\n"
                f" Pre-reg Client ID  : {store.default_client_id}\n"
                f" Pre-reg Secret     : {store.default_client_secret}\n"
                "============================================================\n\n"
            )
            sys.stderr.flush()
            httpd.serve_forever()
            return 0

        return run_stdio_server(dispatcher)
    except KeyboardInterrupt:
        return 0
    finally:
        event_tap.stop()


if __name__ == "__main__":
    raise SystemExit(main())
