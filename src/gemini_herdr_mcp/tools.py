"""Complete Herdr MCP tool catalog with Gemini-compatible flat JSON Schemas."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .cli_runner import HerdrCliRunner
from .event_tap import HerdrEventTap
from .mcp_protocol import ToolDefinition
from .workflows import delegate_to_agent, run_in_dedicated_shell


def _schema(
    properties: Optional[Dict[str, Dict[str, Any]]] = None,
    required: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build a strict, flat JSON Schema object without anyOf/oneOf/$defs/null unions.

    Gemini's MCP tool parser rejects or drops schemas that emit Pydantic-style
    ``anyOf: [{"type": "string"}, {"type": "null"}]`` or ``$defs`` references.
    """
    schema: Dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
    }
    if required:
        schema["required"] = required
    return schema


AGENT_KINDS = [
    "pi",
    "claude",
    "codex",
    "gemini",
    "cursor",
    "devin",
    "agy",
    "cline",
    "omp",
    "mastracode",
    "opencode",
    "copilot",
    "kimi",
    "kiro",
    "droid",
    "amp",
    "grok",
    "hermes",
    "kilo",
    "qodercli",
    "qwen",
    "letta",
    "maki",
    "muse",
]

AGENT_STATUSES = ["idle", "working", "blocked", "done", "unknown"]
READ_SOURCES = ["visible", "recent", "recent-unwrapped", "detection"]


def build_herdr_tools(
    runner: HerdrCliRunner,
    event_tap: HerdrEventTap,
) -> List[ToolDefinition]:
    """Construct all 44 Herdr MCP tools with safety annotations and clean schemas."""

    tools: List[ToolDefinition] = []

    # ------------------------------------------------------------------
    # 1. Server & Session Inspection
    # ------------------------------------------------------------------
    def _herdr_status(_args: Dict[str, Any]) -> Dict[str, Any]:
        res = runner.run(["status", "--json"], include_machine=False)
        res["resolved_herdr_bin"] = runner.config.herdr_bin
        res["resolved_socket_path"] = str(runner.config.socket_path)
        res["socket_exists"] = runner.config.socket_path.exists()
        return res

    tools.append(
        ToolDefinition(
            name="herdr_status",
            title="Get Herdr Status",
            description=(
                "Check local Herdr client and running background server status, protocol compatibility, "
                "and resolved binary/socket paths."
            ),
            input_schema=_schema(),
            handler=_herdr_status,
            read_only=True,
            idempotent=True,
        )
    )

    def _session_snapshot(_args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["api", "snapshot"])

    tools.append(
        ToolDefinition(
            name="session_snapshot",
            title="Get Full Session Snapshot",
            description=(
                "Return the complete live Herdr snapshot including workspaces, tabs, panes, detected agents, "
                "layouts, and focus. Large payload; prefer workspace_list, pane_list, or agent_list for routine checks."
            ),
            input_schema=_schema(),
            handler=_session_snapshot,
            read_only=True,
            idempotent=True,
        )
    )

    # ------------------------------------------------------------------
    # 2. Agent Discovery, Orchestration & Control
    # ------------------------------------------------------------------
    def _agent_list(args: Dict[str, Any]) -> Dict[str, Any]:
        res = runner.run(["agent", "list"])
        ws_filter = str(args.get("workspace_id", "")).strip()
        kind_filter = str(args.get("kind", "")).strip()
        if (ws_filter or kind_filter) and isinstance(res.get("result"), dict):
            agents = res["result"].get("agents")
            if isinstance(agents, list):
                filtered = []
                for ag in agents:
                    if not isinstance(ag, dict):
                        continue
                    pane_id = str(ag.get("pane_id", ""))
                    ag_ws = str(ag.get("workspace_id", ""))
                    if ws_filter and ag_ws != ws_filter and not pane_id.startswith(f"{ws_filter}:"):
                        continue
                    if kind_filter and str(ag.get("kind", ag.get("agent", ""))) != kind_filter:
                        continue
                    filtered.append(ag)
                res["result"] = {**res["result"], "agents": filtered}
        return res

    tools.append(
        ToolDefinition(
            name="agent_list",
            title="List Herdr Agents",
            description=(
                "List all detected coding agents across panes with their live name, pane_id, kind "
                "(codex, claude, agy, gemini, etc.), and status (idle, working, blocked, done, unknown)."
            ),
            input_schema=_schema(
                {
                    "workspace_id": {
                        "type": "string",
                        "description": "Optional workspace ID filter (for example 'w1').",
                    },
                    "kind": {
                        "type": "string",
                        "description": "Optional agent kind filter (for example 'codex', 'claude', 'agy').",
                    },
                }
            ),
            handler=_agent_list,
            read_only=True,
            idempotent=True,
        )
    )

    def _agent_get(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["agent", "get", str(args["target"])])

    tools.append(
        ToolDefinition(
            name="agent_get",
            title="Inspect Agent",
            description="Inspect a single detected agent by its unique live name or hosting pane ID (for example 'w1:p2').",
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Unique live agent name or hosting pane ID (for example 'reviewer' or 'w1:p2').",
                    }
                },
                required=["target"],
            ),
            handler=_agent_get,
            read_only=True,
            idempotent=True,
        )
    )

    def _agent_explain(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["agent", "explain", "--json"]
        if args.get("verbose"):
            cmd.append("--verbose")
        target = str(args.get("target", "")).strip()
        if target:
            cmd.append(target)
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="agent_explain",
            title="Explain Agent Detection State",
            description="Explain how Herdr classified an agent's current screen detection state and matched manifest rules.",
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Unique live agent name or pane ID to inspect.",
                    },
                    "verbose": {
                        "type": "boolean",
                        "description": "Include full rule evaluation details and region evidence.",
                    },
                },
                required=["target"],
            ),
            handler=_agent_explain,
            read_only=True,
            idempotent=True,
        )
    )

    def _agent_read(args: Dict[str, Any]) -> Dict[str, Any]:
        source = str(args.get("source") or "recent-unwrapped")
        lines = int(args.get("lines") or 120)
        cmd = ["agent", "read", str(args["target"]), "--source", source, "--lines", str(lines)]
        if args.get("ansi"):
            cmd.extend(["--format", "ansi"])
        return runner.run(cmd, expect_json=False)

    tools.append(
        ToolDefinition(
            name="agent_read",
            title="Read Agent Output",
            description=(
                "Read terminal output from a coding agent. Defaults to 'recent-unwrapped' (soft wraps joined) "
                "and 120 lines, which is best for reading completed responses and code reviews."
            ),
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Unique live agent name or hosting pane ID (for example 'reviewer' or 'w1:p2').",
                    },
                    "source": {
                        "type": "string",
                        "enum": READ_SOURCES,
                        "description": "Snapshot source: 'recent-unwrapped' (default), 'recent', 'visible', or 'detection'.",
                    },
                    "lines": {
                        "type": "integer",
                        "description": "Number of lines/rows to read (default 120).",
                    },
                    "ansi": {
                        "type": "boolean",
                        "description": "Preserve ANSI color/style escape codes when true.",
                    },
                },
                required=["target"],
            ),
            handler=_agent_read,
            read_only=True,
            idempotent=True,
        )
    )

    def _agent_start(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = [
            "agent",
            "start",
            str(args["name"]),
            "--kind",
            str(args["kind"]),
            "--pane",
            str(args["pane_id"]),
        ]
        timeout_ms = int(args.get("timeout_ms") or 30_000)
        cmd.extend(["--timeout", str(timeout_ms)])
        extra_args = args.get("agent_args")
        if isinstance(extra_args, list) and extra_args:
            cmd.append("--")
            cmd.extend(str(a) for a in extra_args)
        return runner.run(cmd, timeout_ms=timeout_ms)

    tools.append(
        ToolDefinition(
            name="agent_start",
            title="Start Coding Agent in Pane",
            description=(
                "Start a supported interactive coding agent (such as codex, claude, agy, gemini, opencode) "
                "in an existing idle shell pane and assign it a unique agent name."
            ),
            input_schema=_schema(
                {
                    "name": {
                        "type": "string",
                        "description": "Unique agent name matching [a-z][a-z0-9_-]{0,31} (for example 'reviewer').",
                    },
                    "kind": {
                        "type": "string",
                        "enum": AGENT_KINDS,
                        "description": "Supported coding agent CLI kind (for example 'codex', 'claude', 'agy').",
                    },
                    "pane_id": {
                        "type": "string",
                        "description": "ID of an existing pane at an interactive shell prompt (for example 'w1:p2').",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "description": "Startup readiness timeout in milliseconds (default 30000, max 300000).",
                    },
                    "agent_args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional extra CLI arguments passed after '--' to the agent executable.",
                    },
                },
                required=["name", "kind", "pane_id"],
            ),
            handler=_agent_start,
            read_only=False,
            destructive=False,
        )
    )

    def _agent_prompt(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["agent", "prompt", str(args["target"]), str(args["text"])]
        wait = bool(args.get("wait", False))
        timeout_ms = int(args.get("timeout_ms") or 120_000)
        if wait:
            cmd.append("--wait")
            until = args.get("until")
            if isinstance(until, list):
                for st in until:
                    cmd.extend(["--until", str(st)])
            cmd.extend(["--timeout", str(timeout_ms)])
        return runner.run(cmd, timeout_ms=timeout_ms if wait else 30_000)

    tools.append(
        ToolDefinition(
            name="agent_prompt",
            title="Send Prompt to Agent",
            description=(
                "Submit a prompt with bracketed paste + Enter to an idle/done agent. Rejects immediately with "
                "'agent_blocked' if the agent is waiting on an approval dialog. Set wait=true to block until "
                "the agent settles into idle, done, or blocked."
            ),
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Unique live agent name or hosting pane ID (for example 'reviewer' or 'w1:p2').",
                    },
                    "text": {
                        "type": "string",
                        "description": "Prompt text to submit to the agent.",
                    },
                    "wait": {
                        "type": "boolean",
                        "description": "Wait for the agent to finish its turn (reach idle, done, or blocked). Default false.",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "description": "Timeout in milliseconds when wait=true (default 120000).",
                    },
                    "until": {
                        "type": "array",
                        "items": {"type": "string", "enum": AGENT_STATUSES},
                        "description": "Optional explicit target states after wait=true; omit to use Herdr defaults (idle, done, blocked).",
                    },
                },
                required=["target", "text"],
            ),
            handler=_agent_prompt,
            read_only=False,
            destructive=False,
        )
    )

    def _agent_dispatch_and_read(args: Dict[str, Any]) -> Dict[str, Any]:
        target = str(args["target"])
        text = str(args["text"])
        timeout_ms = int(args.get("timeout_ms") or 300_000)
        lines = int(args.get("lines") or 200)
        source = str(args.get("source") or "recent-unwrapped")

        prompt_res = runner.run(
            ["agent", "prompt", target, text, "--wait", "--timeout", str(timeout_ms)],
            timeout_ms=timeout_ms,
        )
        state_res = runner.run(["agent", "get", target])
        read_res = runner.run(
            ["agent", "read", target, "--source", source, "--lines", str(lines)],
            expect_json=False,
        )
        return {
            "ok": True,
            "target": target,
            "submission": prompt_res.get("result", prompt_res),
            "agent": state_res.get("result", state_res),
            "output": read_res.get("text", ""),
        }

    tools.append(
        ToolDefinition(
            name="agent_dispatch_and_read",
            title="Dispatch Prompt, Wait & Read Agent Output",
            description=(
                "High-level one-shot helper for Gemini: submit a prompt to a Herdr agent, wait until it reaches "
                "a settled state (idle, done, or blocked), and immediately return both its final status and "
                "unwrapped terminal output."
            ),
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Unique live agent name or hosting pane ID (for example 'reviewer' or 'w1:p2').",
                    },
                    "text": {
                        "type": "string",
                        "description": "Prompt text to submit to the agent.",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "description": "Maximum wait time in milliseconds (default 300000 = 5 minutes).",
                    },
                    "lines": {
                        "type": "integer",
                        "description": "Number of output lines to read back upon completion (default 200).",
                    },
                    "source": {
                        "type": "string",
                        "enum": READ_SOURCES,
                        "description": "Output snapshot source (default 'recent-unwrapped').",
                    },
                },
                required=["target", "text"],
            ),
            handler=_agent_dispatch_and_read,
            read_only=False,
            destructive=False,
        )
    )

    def _agent_wait(args: Dict[str, Any]) -> Dict[str, Any]:
        timeout_ms = int(args.get("timeout_ms") or 120_000)
        cmd = ["agent", "wait", str(args["target"]), "--timeout", str(timeout_ms)]
        until = args.get("until")
        if isinstance(until, list):
            for st in until:
                cmd.extend(["--until", str(st)])
        return runner.run(cmd, timeout_ms=timeout_ms)

    tools.append(
        ToolDefinition(
            name="agent_wait",
            title="Wait for Agent State",
            description="Block until an agent reaches idle, done, blocked (default), or one of the specified 'until' states.",
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Unique live agent name or hosting pane ID.",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "description": "Timeout in milliseconds (default 120000).",
                    },
                    "until": {
                        "type": "array",
                        "items": {"type": "string", "enum": AGENT_STATUSES},
                        "description": "Optional list of states to match; omit for settled states (idle, done, blocked).",
                    },
                },
                required=["target"],
            ),
            handler=_agent_wait,
            read_only=True,
            idempotent=True,
        )
    )

    def _agent_send_keys(args: Dict[str, Any]) -> Dict[str, Any]:
        keys = [str(k) for k in args["keys"]]
        return runner.run(["agent", "send-keys", str(args["target"]), *keys])

    tools.append(
        ToolDefinition(
            name="agent_send_keys",
            title="Send Keys to Agent",
            description=(
                "Send validated logical key presses to an agent's interactive UI, such as ['esc'], "
                "['ctrl+c'], ['enter'], ['up'], or ['y', 'enter']."
            ),
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Unique live agent name or hosting pane ID.",
                    },
                    "keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ordered list of logical key names (for example ['esc'] or ['ctrl+c']).",
                    },
                },
                required=["target", "keys"],
            ),
            handler=_agent_send_keys,
            read_only=False,
            destructive=False,
        )
    )

    def _agent_rename(args: Dict[str, Any]) -> Dict[str, Any]:
        name = str(args.get("name", "")).strip()
        if not name or args.get("clear"):
            return runner.run(["agent", "rename", str(args["target"]), "--clear"])
        return runner.run(["agent", "rename", str(args["target"]), name])

    tools.append(
        ToolDefinition(
            name="agent_rename",
            title="Rename Agent",
            description="Assign a unique name to a detected agent, or clear its name when 'clear' is true or 'name' is omitted.",
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Current agent name or hosting pane ID.",
                    },
                    "name": {
                        "type": "string",
                        "description": "New unique agent name matching [a-z][a-z0-9_-]{0,31}.",
                    },
                    "clear": {
                        "type": "boolean",
                        "description": "Set true to clear the agent's custom name.",
                    },
                },
                required=["target"],
            ),
            handler=_agent_rename,
            read_only=False,
            destructive=False,
        )
    )

    def _agent_focus(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["agent", "focus", str(args["target"])])

    tools.append(
        ToolDefinition(
            name="agent_focus",
            title="Focus Agent Pane",
            description="Switch the user's Herdr TUI view to the target agent's pane and mark its completion as seen.",
            input_schema=_schema(
                {
                    "target": {
                        "type": "string",
                        "description": "Unique live agent name or hosting pane ID.",
                    }
                },
                required=["target"],
            ),
            handler=_agent_focus,
            read_only=False,
            destructive=False,
        )
    )

    # ------------------------------------------------------------------
    # 3. Pane Management & Shell Execution
    # ------------------------------------------------------------------
    def _pane_list(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["pane", "list"]
        ws = str(args.get("workspace_id", "")).strip()
        if ws:
            cmd.extend(["--workspace", ws])
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="pane_list",
            title="List Panes",
            description="List terminal panes across all workspaces or within a single workspace.",
            input_schema=_schema(
                {
                    "workspace_id": {
                        "type": "string",
                        "description": "Optional workspace ID filter (for example 'w1').",
                    }
                }
            ),
            handler=_pane_list,
            read_only=True,
            idempotent=True,
        )
    )

    def _pane_get(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["pane", "get", str(args["pane_id"])])

    tools.append(
        ToolDefinition(
            name="pane_get",
            title="Get Pane Details",
            description="Inspect a single pane by its pane ID (for example 'w1:p1').",
            input_schema=_schema(
                {"pane_id": {"type": "string", "description": "Target pane ID (for example 'w1:p1')."}},
                required=["pane_id"],
            ),
            handler=_pane_get,
            read_only=True,
            idempotent=True,
        )
    )

    def _pane_layout(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["pane", "layout", "--pane", str(args["pane_id"])])

    tools.append(
        ToolDefinition(
            name="pane_layout",
            title="Get Pane Layout Geometry",
            description="Inspect a pane's dimensions and layout geometry to choose whether to split right or down.",
            input_schema=_schema(
                {"pane_id": {"type": "string", "description": "Target pane ID (for example 'w1:p1')."}},
                required=["pane_id"],
            ),
            handler=_pane_layout,
            read_only=True,
            idempotent=True,
        )
    )

    def _pane_process_info(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["pane", "process-info", "--pane", str(args["pane_id"])])

    tools.append(
        ToolDefinition(
            name="pane_process_info",
            title="Get Pane Process Info",
            description="Inspect the foreground process, PID, and working directory inside a pane.",
            input_schema=_schema(
                {"pane_id": {"type": "string", "description": "Target pane ID (for example 'w1:p1')."}},
                required=["pane_id"],
            ),
            handler=_pane_process_info,
            read_only=True,
            idempotent=True,
        )
    )

    def _pane_read(args: Dict[str, Any]) -> Dict[str, Any]:
        source = str(args.get("source") or "recent-unwrapped")
        lines = int(args.get("lines") or 120)
        cmd = ["pane", "read", "--source", source, "--lines", str(lines)]
        if args.get("ansi"):
            cmd.extend(["--format", "ansi"])
        if args.get("raw"):
            cmd.append("--raw")
        cmd.append(str(args["pane_id"]))
        return runner.run(cmd, expect_json=False)

    tools.append(
        ToolDefinition(
            name="pane_read",
            title="Read Pane Output",
            description="Read terminal text from any shell or process pane.",
            input_schema=_schema(
                {
                    "pane_id": {"type": "string", "description": "Target pane ID (for example 'w1:p1')."},
                    "source": {
                        "type": "string",
                        "enum": READ_SOURCES,
                        "description": "Snapshot source (default 'recent-unwrapped').",
                    },
                    "lines": {"type": "integer", "description": "Number of lines to read (default 120)."},
                    "ansi": {"type": "boolean", "description": "Keep ANSI color/style escape sequences."},
                    "raw": {"type": "boolean", "description": "Read raw output stream."},
                },
                required=["pane_id"],
            ),
            handler=_pane_read,
            read_only=True,
            idempotent=True,
        )
    )

    def _pane_split(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["pane", "split"]
        pane_id = str(args.get("pane_id", "")).strip()
        if pane_id:
            cmd.extend(["--pane", pane_id])
        direction = str(args.get("direction") or "right")
        cmd.extend(["--direction", direction])
        cwd = str(args.get("cwd", "")).strip()
        if cwd:
            cmd.extend(["--cwd", cwd])
        if args.get("ratio") is not None:
            cmd.extend(["--ratio", str(float(args["ratio"]))])
        if args.get("focus", False):
            cmd.append("--focus")
        else:
            cmd.append("--no-focus")
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="pane_split",
            title="Split Pane",
            description=(
                "Split an existing pane to create a new interactive shell pane beside or below it. "
                "Returns the new pane under result.pane.pane_id. Defaults to focus=false so user focus is not stolen."
            ),
            input_schema=_schema(
                {
                    "pane_id": {"type": "string", "description": "Pane ID to split (for example 'w1:p1')."},
                    "direction": {
                        "type": "string",
                        "enum": ["right", "down"],
                        "description": "Split direction: 'right' for wide panes (default), 'down' for tall panes.",
                    },
                    "cwd": {"type": "string", "description": "Absolute working directory for the new shell pane."},
                    "ratio": {"type": "number", "description": "Optional split ratio between 0.1 and 0.9."},
                    "focus": {"type": "boolean", "description": "Move UI focus to the new pane (default false)."},
                },
                required=["pane_id"],
            ),
            handler=_pane_split,
            read_only=False,
            destructive=False,
        )
    )

    def _pane_rename(args: Dict[str, Any]) -> Dict[str, Any]:
        label = str(args.get("label", "")).strip()
        if not label or args.get("clear"):
            return runner.run(["pane", "rename", "--clear", str(args["pane_id"])])
        return runner.run(["pane", "rename", str(args["pane_id"]), label])

    tools.append(
        ToolDefinition(
            name="pane_rename",
            title="Rename Pane",
            description="Set or clear the display title of a pane.",
            input_schema=_schema(
                {
                    "pane_id": {"type": "string", "description": "Target pane ID."},
                    "label": {"type": "string", "description": "New pane label."},
                    "clear": {"type": "boolean", "description": "Set true to clear custom pane label."},
                },
                required=["pane_id"],
            ),
            handler=_pane_rename,
            read_only=False,
            destructive=False,
        )
    )

    def _pane_run(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["pane", "run", str(args["pane_id"]), str(args["command"])])

    tools.append(
        ToolDefinition(
            name="pane_run",
            title="Run Shell Command in Pane",
            description="Submit a shell command followed by Enter into an ordinary shell pane.",
            input_schema=_schema(
                {
                    "pane_id": {"type": "string", "description": "Target shell pane ID (for example 'w1:p2')."},
                    "command": {"type": "string", "description": "Shell command line to run."},
                },
                required=["pane_id", "command"],
            ),
            handler=_pane_run,
            read_only=False,
            destructive=False,
        )
    )

    def _pane_send_text(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["pane", "send-text", str(args["pane_id"]), str(args["text"])])

    tools.append(
        ToolDefinition(
            name="pane_send_text",
            title="Send Literal Text to Pane",
            description="Send raw text into a pane without pressing Enter.",
            input_schema=_schema(
                {
                    "pane_id": {"type": "string", "description": "Target pane ID."},
                    "text": {"type": "string", "description": "Literal text to write to the pane."},
                },
                required=["pane_id", "text"],
            ),
            handler=_pane_send_text,
            read_only=False,
            destructive=False,
        )
    )

    def _pane_send_keys(args: Dict[str, Any]) -> Dict[str, Any]:
        keys = [str(k) for k in args["keys"]]
        return runner.run(["pane", "send-keys", str(args["pane_id"]), *keys])

    tools.append(
        ToolDefinition(
            name="pane_send_keys",
            title="Send Keys to Pane",
            description="Send logical key presses (such as ['ctrl+c'], ['esc'], ['enter']) to a pane.",
            input_schema=_schema(
                {
                    "pane_id": {"type": "string", "description": "Target pane ID."},
                    "keys": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ordered list of logical key names.",
                    },
                },
                required=["pane_id", "keys"],
            ),
            handler=_pane_send_keys,
            read_only=False,
            destructive=False,
        )
    )

    def _pane_wait_output(args: Dict[str, Any]) -> Dict[str, Any]:
        timeout_ms = int(args.get("timeout_ms") or 60_000)
        cmd = ["pane", "wait-output", "--timeout", str(timeout_ms)]
        match_str = str(args.get("match", "")).strip()
        regex_str = str(args.get("regex", "")).strip()
        if match_str:
            cmd.extend(["--match", match_str])
        elif regex_str:
            cmd.extend(["--regex", regex_str])
        else:
            return {
                "ok": False,
                "error": {
                    "code": "invalid_arguments",
                    "message": "Provide either 'match' (literal substring) or 'regex' (Rust regular expression).",
                },
            }
        source = str(args.get("source", "")).strip()
        if source:
            cmd.extend(["--source", source])
        if args.get("lines"):
            cmd.extend(["--lines", str(int(args["lines"]))])
        cmd.append(str(args["pane_id"]))
        return runner.run(cmd, timeout_ms=timeout_ms)

    tools.append(
        ToolDefinition(
            name="pane_wait_output",
            title="Wait for Pane Output",
            description=(
                "Block until a pane's terminal output contains a literal substring ('match') or matches a "
                "Rust regular expression ('regex'). Output already on screen matches immediately."
            ),
            input_schema=_schema(
                {
                    "pane_id": {"type": "string", "description": "Target pane ID."},
                    "match": {"type": "string", "description": "Literal substring to wait for."},
                    "regex": {"type": "string", "description": "Rust regular expression to wait for (if 'match' is omitted)."},
                    "source": {
                        "type": "string",
                        "enum": ["visible", "recent", "recent-unwrapped"],
                        "description": "Snapshot source (default 'recent').",
                    },
                    "lines": {"type": "integer", "description": "Optional row limit to search."},
                    "timeout_ms": {"type": "integer", "description": "Timeout in milliseconds (default 60000)."},
                },
                required=["pane_id"],
            ),
            handler=_pane_wait_output,
            read_only=True,
            idempotent=True,
        )
    )

    def _pane_close(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["pane", "close", str(args["pane_id"])])

    tools.append(
        ToolDefinition(
            name="pane_close",
            title="Close Pane",
            description="Close a terminal pane and terminate its foreground process. Only close panes you created or the user named.",
            input_schema=_schema(
                {"pane_id": {"type": "string", "description": "Pane ID to close (for example 'w1:p2')."}},
                required=["pane_id"],
            ),
            handler=_pane_close,
            read_only=False,
            destructive=True,
        )
    )

    # ------------------------------------------------------------------
    # 4. Workspace, Tab & Git Worktree Management
    # ------------------------------------------------------------------
    def _workspace_list(_args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["workspace", "list"])

    tools.append(
        ToolDefinition(
            name="workspace_list",
            title="List Workspaces",
            description="List all Herdr workspaces (spaces) with their IDs, labels, working directories, and aggregate agent states.",
            input_schema=_schema(),
            handler=_workspace_list,
            read_only=True,
            idempotent=True,
        )
    )

    def _workspace_get(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["workspace", "get", str(args["workspace_id"])])

    tools.append(
        ToolDefinition(
            name="workspace_get",
            title="Get Workspace",
            description="Inspect one workspace by ID (for example 'w1').",
            input_schema=_schema(
                {"workspace_id": {"type": "string", "description": "Workspace ID (for example 'w1')."}},
                required=["workspace_id"],
            ),
            handler=_workspace_get,
            read_only=True,
            idempotent=True,
        )
    )

    def _workspace_create(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["workspace", "create"]
        cwd = str(args.get("cwd", "")).strip()
        if cwd:
            cmd.extend(["--cwd", cwd])
        label = str(args.get("label", "")).strip()
        if label:
            cmd.extend(["--label", label])
        if args.get("focus", False):
            cmd.append("--focus")
        else:
            cmd.append("--no-focus")
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="workspace_create",
            title="Create Workspace",
            description="Create a new Herdr workspace with one initial tab and root shell pane.",
            input_schema=_schema(
                {
                    "cwd": {"type": "string", "description": "Absolute working directory for the workspace."},
                    "label": {"type": "string", "description": "Optional workspace display label."},
                    "focus": {"type": "boolean", "description": "Switch user view to the new workspace (default false)."},
                }
            ),
            handler=_workspace_create,
            read_only=False,
            destructive=False,
        )
    )

    def _workspace_focus(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["workspace", "focus", str(args["workspace_id"])])

    tools.append(
        ToolDefinition(
            name="workspace_focus",
            title="Focus Workspace",
            description="Switch the user's Herdr TUI view to a workspace.",
            input_schema=_schema(
                {"workspace_id": {"type": "string", "description": "Workspace ID (for example 'w1')."}},
                required=["workspace_id"],
            ),
            handler=_workspace_focus,
            read_only=False,
            destructive=False,
        )
    )

    def _workspace_rename(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["workspace", "rename", str(args["workspace_id"]), str(args["label"])])

    tools.append(
        ToolDefinition(
            name="workspace_rename",
            title="Rename Workspace",
            description="Rename an existing Herdr workspace.",
            input_schema=_schema(
                {
                    "workspace_id": {"type": "string", "description": "Workspace ID (for example 'w1')."},
                    "label": {"type": "string", "description": "New workspace label."},
                },
                required=["workspace_id", "label"],
            ),
            handler=_workspace_rename,
            read_only=False,
            destructive=False,
        )
    )

    def _workspace_close(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["workspace", "close", str(args["workspace_id"])])

    tools.append(
        ToolDefinition(
            name="workspace_close",
            title="Close Workspace",
            description="Close a workspace and terminate all pane processes inside it. Only close workspaces you created or the user named.",
            input_schema=_schema(
                {"workspace_id": {"type": "string", "description": "Workspace ID to close."}},
                required=["workspace_id"],
            ),
            handler=_workspace_close,
            read_only=False,
            destructive=True,
        )
    )

    def _tab_list(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["tab", "list"]
        ws = str(args.get("workspace_id", "")).strip()
        if ws:
            cmd.extend(["--workspace", ws])
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="tab_list",
            title="List Tabs",
            description="List tabs across all workspaces or within a specific workspace.",
            input_schema=_schema(
                {"workspace_id": {"type": "string", "description": "Optional workspace ID filter (for example 'w1')."}}
            ),
            handler=_tab_list,
            read_only=True,
            idempotent=True,
        )
    )

    def _tab_create(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["tab", "create"]
        ws = str(args.get("workspace_id", "")).strip()
        if ws:
            cmd.extend(["--workspace", ws])
        cwd = str(args.get("cwd", "")).strip()
        if cwd:
            cmd.extend(["--cwd", cwd])
        label = str(args.get("label", "")).strip()
        if label:
            cmd.extend(["--label", label])
        if args.get("focus", False):
            cmd.append("--focus")
        else:
            cmd.append("--no-focus")
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="tab_create",
            title="Create Tab",
            description="Create a new tab with one root shell pane inside a workspace.",
            input_schema=_schema(
                {
                    "workspace_id": {"type": "string", "description": "Target workspace ID (for example 'w1')."},
                    "cwd": {"type": "string", "description": "Optional working directory path."},
                    "label": {"type": "string", "description": "Optional tab label."},
                    "focus": {"type": "boolean", "description": "Switch view to the new tab (default false)."},
                }
            ),
            handler=_tab_create,
            read_only=False,
            destructive=False,
        )
    )

    def _tab_focus(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["tab", "focus", str(args["tab_id"])])

    tools.append(
        ToolDefinition(
            name="tab_focus",
            title="Focus Tab",
            description="Switch the user's Herdr view to a specific tab (for example 'w1:t2').",
            input_schema=_schema(
                {"tab_id": {"type": "string", "description": "Tab ID (for example 'w1:t2')."}},
                required=["tab_id"],
            ),
            handler=_tab_focus,
            read_only=False,
            destructive=False,
        )
    )

    def _tab_rename(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["tab", "rename", str(args["tab_id"]), str(args["label"])])

    tools.append(
        ToolDefinition(
            name="tab_rename",
            title="Rename Tab",
            description="Rename a tab.",
            input_schema=_schema(
                {
                    "tab_id": {"type": "string", "description": "Tab ID (for example 'w1:t2')."},
                    "label": {"type": "string", "description": "New tab label."},
                },
                required=["tab_id", "label"],
            ),
            handler=_tab_rename,
            read_only=False,
            destructive=False,
        )
    )

    def _tab_close(args: Dict[str, Any]) -> Dict[str, Any]:
        return runner.run(["tab", "close", str(args["tab_id"])])

    tools.append(
        ToolDefinition(
            name="tab_close",
            title="Close Tab",
            description="Close a tab and terminate all pane processes inside it. Only close tabs you created or the user named.",
            input_schema=_schema(
                {"tab_id": {"type": "string", "description": "Tab ID to close."}},
                required=["tab_id"],
            ),
            handler=_tab_close,
            read_only=False,
            destructive=True,
        )
    )

    def _worktree_list(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["worktree", "list"]
        ws = str(args.get("workspace_id", "")).strip()
        cwd = str(args.get("cwd", "")).strip()
        if ws:
            cmd.extend(["--workspace", ws])
        elif cwd:
            cmd.extend(["--cwd", cwd])
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="worktree_list",
            title="List Git Worktrees",
            description="List Git worktrees known to a Herdr workspace or repository path.",
            input_schema=_schema(
                {
                    "workspace_id": {"type": "string", "description": "Optional workspace ID (mutually exclusive with cwd)."},
                    "cwd": {"type": "string", "description": "Optional repository directory path."},
                }
            ),
            handler=_worktree_list,
            read_only=True,
            idempotent=True,
        )
    )

    def _worktree_create(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["worktree", "create"]
        ws = str(args.get("workspace_id", "")).strip()
        cwd = str(args.get("cwd", "")).strip()
        if ws:
            cmd.extend(["--workspace", ws])
        elif cwd:
            cmd.extend(["--cwd", cwd])
        for flag, key in (("--branch", "branch"), ("--base", "base"), ("--path", "path"), ("--label", "label")):
            val = str(args.get(key, "")).strip()
            if val:
                cmd.extend([flag, val])
        if args.get("focus", False):
            cmd.append("--focus")
        else:
            cmd.append("--no-focus")
        if args.get("trust_repository", False):
            cmd.append("--trust-repository")
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="worktree_create",
            title="Create Git Worktree Workspace",
            description="Create a Git worktree and open it as a linked Herdr workspace.",
            input_schema=_schema(
                {
                    "workspace_id": {"type": "string", "description": "Source workspace ID (mutually exclusive with cwd)."},
                    "cwd": {"type": "string", "description": "Source Git repository directory path."},
                    "branch": {"type": "string", "description": "Branch name for the new worktree."},
                    "base": {"type": "string", "description": "Optional base commit or ref."},
                    "path": {"type": "string", "description": "Optional explicit target checkout path."},
                    "label": {"type": "string", "description": "Optional workspace label."},
                    "focus": {"type": "boolean", "description": "Switch view to the new worktree workspace (default false)."},
                    "trust_repository": {
                        "type": "boolean",
                        "description": "Grant per-request Git repository trust only if the user explicitly verified the repository.",
                    },
                },
                required=["branch"],
            ),
            handler=_worktree_create,
            read_only=False,
            destructive=False,
        )
    )

    # ------------------------------------------------------------------
    # 5. Toast Notifications & Live Socket Event Stream
    # ------------------------------------------------------------------
    def _notification_show(args: Dict[str, Any]) -> Dict[str, Any]:
        cmd = ["notification", "show", str(args["title"])]
        body = str(args.get("body", "")).strip()
        if body:
            cmd.extend(["--body", body])
        pos = str(args.get("position", "")).strip()
        if pos:
            cmd.extend(["--position", pos])
        sound = str(args.get("sound", "")).strip()
        if sound:
            cmd.extend(["--sound", sound])
        return runner.run(cmd)

    tools.append(
        ToolDefinition(
            name="notification_show",
            title="Show Herdr Toast Notification",
            description="Display a toast notification inside the user's Herdr terminal UI.",
            input_schema=_schema(
                {
                    "title": {"type": "string", "description": "Notification title."},
                    "body": {"type": "string", "description": "Optional notification body text."},
                    "position": {
                        "type": "string",
                        "enum": ["top-left", "top-right", "bottom-left", "bottom-right"],
                        "description": "Toast screen corner position.",
                    },
                    "sound": {
                        "type": "string",
                        "enum": ["none", "done", "request"],
                        "description": "Optional notification sound cue.",
                    },
                },
                required=["title"],
            ),
            handler=_notification_show,
            read_only=False,
            destructive=False,
        )
    )

    def _events_status(_args: Dict[str, Any]) -> Dict[str, Any]:
        return event_tap.status()

    tools.append(
        ToolDefinition(
            name="events_status",
            title="Get Live Event Tap Status",
            description="Check whether the background Unix-socket event tap is connected and inspect sequence numbers.",
            input_schema=_schema(),
            handler=_events_status,
            read_only=True,
            idempotent=True,
        )
    )

    def _events_recent(args: Dict[str, Any]) -> Dict[str, Any]:
        return event_tap.recent(
            after_seq=int(args.get("after_seq") or 0),
            limit=int(args.get("limit") or 50),
            kinds=[str(k) for k in args["kinds"]] if isinstance(args.get("kinds"), list) else None,
            workspace_id=str(args.get("workspace_id", "")).strip() or None,
            tab_id=str(args.get("tab_id", "")).strip() or None,
            pane_id=str(args.get("pane_id", "")).strip() or None,
            agent_status=str(args.get("agent_status", "")).strip() or None,
        )

    tools.append(
        ToolDefinition(
            name="events_recent",
            title="Poll Recent Herdr Events",
            description=(
                "Return buffered live lifecycle and agent status change events after 'after_seq'. "
                "Event names use underscore form such as 'pane_agent_status_changed', 'pane_created', 'workspace_created'."
            ),
            input_schema=_schema(
                {
                    "after_seq": {"type": "integer", "description": "Return events with seq strictly greater than this number (default 0)."},
                    "limit": {"type": "integer", "description": "Maximum number of events to return (default 50)."},
                    "kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of event kinds to filter (for example ['pane_agent_status_changed']).",
                    },
                    "workspace_id": {"type": "string", "description": "Optional workspace ID filter."},
                    "tab_id": {"type": "string", "description": "Optional tab ID filter."},
                    "pane_id": {"type": "string", "description": "Optional pane ID filter."},
                    "agent_status": {
                        "type": "string",
                        "enum": AGENT_STATUSES,
                        "description": "Optional agent_status filter for pane_agent_status_changed events.",
                    },
                }
            ),
            handler=_events_recent,
            read_only=True,
            idempotent=True,
        )
    )

    def _events_wait(args: Dict[str, Any]) -> Dict[str, Any]:
        after_seq = int(args["after_seq"]) if "after_seq" in args and args["after_seq"] is not None else None
        return event_tap.wait(
            after_seq=after_seq,
            timeout_ms=int(args.get("timeout_ms") or 30_000),
            kinds=[str(k) for k in args["kinds"]] if isinstance(args.get("kinds"), list) else None,
            workspace_id=str(args.get("workspace_id", "")).strip() or None,
            tab_id=str(args.get("tab_id", "")).strip() or None,
            pane_id=str(args.get("pane_id", "")).strip() or None,
            agent_status=str(args.get("agent_status", "")).strip() or None,
        )

    tools.append(
        ToolDefinition(
            name="events_wait",
            title="Wait for Live Herdr Event",
            description=(
                "Block until a matching Herdr lifecycle or agent status event arrives on the Unix socket "
                "(after 'after_seq' if given, or from now if omitted)."
            ),
            input_schema=_schema(
                {
                    "after_seq": {
                        "type": "integer",
                        "description": "Optional sequence cursor; if omitted, waits for the next matching event arriving from now.",
                    },
                    "timeout_ms": {"type": "integer", "description": "Wait timeout in milliseconds (default 30000)."},
                    "kinds": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional event kinds to match (for example ['pane_agent_status_changed']).",
                    },
                    "workspace_id": {"type": "string", "description": "Optional workspace ID filter."},
                    "tab_id": {"type": "string", "description": "Optional tab ID filter."},
                    "pane_id": {"type": "string", "description": "Optional pane ID filter."},
                    "agent_status": {
                        "type": "string",
                        "enum": AGENT_STATUSES,
                        "description": "Optional agent_status filter (for example 'idle', 'done', 'blocked').",
                    },
                }
            ),
            handler=_events_wait,
            read_only=True,
            idempotent=True,
        )
    )

    # ------------------------------------------------------------------
    # 6. High-Level One-Shot Orchestration Macro Tools for Gemini App
    # ------------------------------------------------------------------
    def _herdr_delegate_agent(args: Dict[str, Any]) -> Dict[str, Any]:
        wait = bool(args.get("wait", True))
        return delegate_to_agent(
            runner,
            project_name=str(args["project_name"]),
            agent_kind=str(args["agent_kind"]),
            prompt=str(args["prompt"]),
            session_name=str(args.get("session_name", "")).strip() or None,
            cwd=str(args.get("cwd", "")).strip() or None,
            wait=wait,
            timeout_ms=int(args.get("timeout_ms") or 300_000),
            lines=int(args.get("lines") or 200),
            agent_args=[str(x) for x in args["agent_args"]] if isinstance(args.get("agent_args"), list) else None,
        )

    tools.append(
        ToolDefinition(
            name="herdr_delegate_agent",
            title="Delegate Task to Project Space Agent Panel",
            description=(
                "One-shot workflow for delegating tasks to claude, codex, agy, grok, etc. in the Herdr space "
                "matching 'project_name': stops with 'workspace_not_found' if the space does not exist; "
                "reuses an existing idle/done panel of 'agent_kind' in that space; stops with 'agent_busy_or_blocked' "
                "if an existing panel of that kind is busy/blocked; splits and starts a new agent panel only if none "
                "exists yet; aligns the agent's internal session name to 'session_name' (sending '/new' or '/clear' "
                "plus '/rename <session_name>' without --wait when mismatched); then submits 'prompt' and reads output."
            ),
            input_schema=_schema(
                {
                    "project_name": {
                        "type": "string",
                        "description": "Project directory name matching the target Herdr space label (for example 'svg-motion-forge').",
                    },
                    "agent_kind": {
                        "type": "string",
                        "enum": AGENT_KINDS,
                        "description": "Coding agent kind to use (for example 'claude', 'codex', 'agy', 'grok').",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Task instructions or prompt text to send to the agent.",
                    },
                    "session_name": {
                        "type": "string",
                        "description": "Unified session name matching the Gemini session title + 3-letter suffix (for example 'motion-forge-001-kpx').",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Optional absolute project working directory path.",
                    },
                    "wait": {
                        "type": "boolean",
                        "description": "Wait for the agent turn to settle (default true).",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "description": "Maximum wait duration in milliseconds (default 300000 = 5 minutes).",
                    },
                    "lines": {
                        "type": "integer",
                        "description": "Number of output lines to read back upon completion (default 200).",
                    },
                    "agent_args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional extra CLI arguments passed if starting a new agent panel.",
                    },
                },
                required=["project_name", "agent_kind", "prompt"],
            ),
            handler=_herdr_delegate_agent,
            read_only=False,
            destructive=False,
        )
    )

    def _herdr_run_shell(args: Dict[str, Any]) -> Dict[str, Any]:
        wait = bool(args.get("wait", True))
        fast_wait_raw = args.get("_fast_wait_ms")
        fast_wait_ms = int(fast_wait_raw) if isinstance(fast_wait_raw, int) and fast_wait_raw > 0 else None
        max_chars = int(args.get("max_chars") or 16_000)
        return run_in_dedicated_shell(
            runner,
            project_name=str(args["project_name"]),
            command=str(args["command"]),
            cwd=str(args.get("cwd", "")).strip() or None,
            panel_label=str(args.get("panel_label") or "gemini-shell").strip() or "gemini-shell",
            wait=wait,
            timeout_ms=int(args.get("timeout_ms") or 120_000),
            lines=int(args.get("lines") or 200),
            fast_wait_ms=fast_wait_ms,
            max_chars=max_chars,
        )

    tools.append(
        ToolDefinition(
            name="herdr_run_shell",
            title="Run Command or Script in Dedicated Project Shell Tab",
            description=(
                "One-shot workflow for executing commands or scripts in a dedicated standalone shell tab "
                "(default label 'gemini-shell', never splitting the user's active tab) inside the Herdr space "
                "matching 'project_name': stops with 'workspace_not_found' if the space does not exist; reuses "
                "the shell pane inside the existing 'gemini-shell' tab if idle (or stops with 'shell_panel_busy' "
                "if a foreground process is still running); creates a new background 'gemini-shell' tab on first "
                "use; executes 'command' and tracks completion in '/private/tmp/.../jobs/<job_id>.json'. "
                "Pass wait=false for long-running scripts (>8s) and watch locally via 'gemini-herdr-mcp watch-shell <job_id>'."
            ),
            input_schema=_schema(
                {
                    "project_name": {
                        "type": "string",
                        "description": "Project directory name matching the target Herdr space label (for example 'svg-motion-forge').",
                    },
                    "command": {
                        "type": "string",
                        "description": "Shell command or script invocation to run in the dedicated shell tab.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Optional absolute working directory to cd into before running.",
                    },
                    "panel_label": {
                        "type": "string",
                        "description": "Label of the dedicated shell tab and its root panel in that space (default 'gemini-shell').",
                    },
                    "wait": {
                        "type": "boolean",
                        "description": "Set false for commands >8s to return job_id + watch_command immediately without blocking MCP (default true; auto-hands off after ~8s in Local MCP).",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "description": "Timeout in milliseconds when wait=true (default 120000).",
                    },
                    "lines": {
                        "type": "integer",
                        "description": "Number of output lines to read back (default 200).",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Maximum characters of command output returned inline (default 16000; full log saved to log_file).",
                    },
                },
                required=["project_name", "command"],
            ),
            handler=_herdr_run_shell,
            read_only=False,
            destructive=False,
        )
    )

    return tools
