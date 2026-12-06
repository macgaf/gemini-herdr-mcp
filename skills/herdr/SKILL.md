---
name: herdr
description: Route external coding agent tasks (claude, codex, agy, grok, etc.) and local script or shell command executions into project-matched Herdr panels via the connected Herdr MCP server in the Gemini desktop app, keeping agent session names synchronized 1:1 with the Gemini session title plus a 3-letter suffix, isolating shell commands in a dedicated gemini-shell tab, and using in-turn chained watch-agent and watch-shell mirrors for long-running tasks without blocking MCP or losing the desktop bridge. Use whenever the user asks to delegate work or reviews to claude, codex, agy, grok, or another CLI agent, asks to run a script, test suite, build, or terminal command on a local project, or mentions Herdr spaces or panels.
---
# herdr

Bind external coding agent delegation and local script execution in the Gemini desktop app to dedicated, reusable panels inside the matching Herdr project space, isolating script/command runs inside a dedicated standalone `gemini-shell` tab (never splitting the user's current tab), keeping every agent's session name synchronized with the current Gemini session name plus a 3-letter anti-collision code, prompting the user at most once per category per session, and waiting for long-running agent or shell tasks directly inside the desktop turn via chained local `watch-agent` / `watch-shell` checks without triggering ~13.5s MCP timeouts or losing Mac bridge access.

## When to Use

- The user asks to delegate coding, debugging, or code review tasks to another CLI agent (`claude`, `codex`, `agy`, `grok`, or any other Herdr-supported agent).
- The user asks to run a script, test suite, build command, or terminal CLI workflow on a local project in the Gemini desktop app.
- The user explicitly asks to inspect, reuse, or interact with Herdr spaces, panels, or agents.

## Steps

### 1. Verify Gemini Desktop App + Herdr MCP Availability

1. Check `<mcp_servers>` in context for a connected Herdr MCP server (whose name is `herdr` or starts with `herdr-`, such as `herdr-13bdc0`).
2. Ensure `client:execute_mcp` (and `client:list_mcp` if needed) is loaded; if deferred, load it first via `retriever:expand_tools`.
3. Only operate this skill inside the Gemini desktop app where a local Herdr MCP server is connected. If no Herdr MCP server is present in the current session (for example on mobile, web, or a cloud-triggered wakeup turn without the local MCP bridge), skip Herdr routing and inform the user briefly if they explicitly requested Herdr.

### 2. Enforce Independent Once-Per-Session Routing Prompts

Maintain two **separate** session-level routing decisions across the current conversation history:

- **Decision A (External Agent Routing)**: Whether tasks for `claude`, `codex`, `agy`, `grok`, etc. run through Herdr panels.
- **Decision B (Script / Shell Execution Routing)**: Whether local scripts, tests, and shell commands run through a dedicated Herdr `gemini-shell` tab.

Follow these session memory rules strictly:

1. Before asking, inspect earlier messages in the current conversation:
   - If the user already answered Decision A earlier in this session (or explicitly instructed in their prompt to use Herdr for that agent), reuse Decision A silently for all subsequent external agent tasks in this session.
   - If the user already answered Decision B earlier in this session (or explicitly instructed in their prompt to run commands in Herdr), reuse Decision B silently for all subsequent script/command executions in this session.
   - Update a decision only if the user explicitly asks to change it mid-session.
2. When Decision A has **not** yet been established in this session and an external agent task arises, first compute `session_name` per Step 3, then ask the user once (via `ask_question`) whether external agent tasks in this session should run through Herdr using that unified `session_name`.
3. When Decision B has **not** yet been established in this session and a script or shell command needs to run, ask the user once (independently from Decision A, via `ask_question`) whether script and command executions in this session should run through a dedicated Herdr `gemini-shell` tab vs. Gemini's built-in command runner.
4. Keep pure file reads, searches, and edits (`client:view_file`, `client:grep_search`, `client:find_by_name`, `client:write_to_file`, `client:replace_file_content`) on native file tools rather than sending them to Herdr.

### 3. Establish Unified Cross-Agent `session_name` (`<GeminiTitle>-<3letters>`)

Every external CLI agent (`codex`, `claude`, `agy`, `grok`, etc.) invoked during this Gemini session must share the **exact same** `session_name` as the Gemini session itself:

1. Check earlier messages in the current conversation first: if `session_name` was already generated or confirmed in this session, reuse that exact `session_name` across all agents without generating a new suffix.
2. On first external agent use in this session, call `conversations:list` (`statuses: ["CONVERSATION_STATUS_ACTIVE"]`) to read the active Gemini conversation's `Title`:
   - If `Title` already ends with a 3-lowercase-letter suffix matching `-[a-z]{3}` (for example `motion-forge-001-kpx`), use `Title` verbatim as `session_name`.
   - Otherwise, generate one random 3-lowercase-letter suffix (for example `kpx`) and set `session_name = "<Title>-<3letters>"` (for example `motion-forge-001-kpx`).
3. Because Gemini's runtime does not expose a silent self-title-mutation API (avoid calling `send_message` to the current conversation, which would inject an unwanted user turn), display the exact `session_name` inline in a code span on first use and prompt the user once to copy it into the current Gemini conversation's title if `Title` did not yet carry the `-[a-z]{3}` suffix, keeping Gemini and every Herdr agent 100% identical.

### 4. Resolve Project Space Name (Never Auto-Create Missing Spaces)

1. Determine `project_name` (the project folder basename, e.g. `svg-motion-forge`) and `cwd` (the full local path) from the active Connected Folder or target project path.
2. If no Herdr space (workspace) matches `project_name`:
   - **Do NOT create a new space automatically.**
   - Present the currently available Herdr spaces to the user and ask whether they want you to create the `<project_name>` space (`workspace_create` with `focus: false`) or use one of the existing spaces.

### 5. Execute External Agent Delegation + In-Turn Chained `watch-agent` (When Decision A = Use Herdr)

**Two critical runtime rules in Gemini for macOS**:
1. **Never block inside MCP `agent_prompt --wait` / `agent_wait` / `pane_wait_output` / `events_wait`** for long tasks: Gemini's Local MCP call timeout (~13.5s) cuts off long waits and can trigger `Something went wrong. Please try again later.`
2. **Never delegate local Herdr watching or reading to `invoke_subagent`**: `invoke_subagent` spawns in Google's cloud container without the Mac desktop client bridge (`client:*` and Local MCP `herdr-*` are unavailable there, causing immediate exit), and its `<Automated subagent execution update>` wakeup turn also runs in the cloud without Mac bridge access. Always stay inside the **active user-initiated Mac desktop turn**.

#### Phase A: Non-Blocking Dispatch (`wait: false`)

- **Preferred single-call path (`herdr_delegate_agent` available)**:
  Call `client:execute_mcp` (`ServerName`: the connected `herdr*` server name, `ToolName`: `"herdr_delegate_agent"`, `destructiveHint`: `false`) with `project_name`, `cwd`, `agent_kind`, `session_name`, `prompt`, and **`wait: false`**.
  - Stops with `workspace_not_found` if the space is missing (ask user per Step 4).
  - Stops with `agent_busy_or_blocked` if an existing panel of that kind is busy or blocked (stop and wait; never spawn a duplicate panel).
  - Returns `pane_id`, `target`, `submitted_at`, and `watch_command` (`/opt/homebrew/bin/gemini-herdr-mcp watch-agent <pane_id> --after-ts <submitted_at>`).

- **Atomic fallback path (if `herdr_delegate_agent` is not listed on the running MCP server)**:
  1. Call `workspace_list` (`destructiveHint: false`) to find the matching `workspace_id` (stop and ask if missing).
  2. Call `pane_list` (`workspace_id`) and `agent_list` (`workspace_id`, `kind: <agent_kind>`):
     - If busy/blocked/unknown: **stop and wait**; report status and screen preview without creating a duplicate panel.
     - If absent: `pane_split` (`focus: false`) -> `agent_start` -> `agent_prompt` (`"/rename <session_name>"`, `wait: false`) -> `pane_rename` (`"<agent_kind> · <session_name>"`).
     - If idle/done and `label != "<agent_kind> · <session_name>"`: send reset slash command (`codex`/`grok`: `/new`, `claude`/`agy`: `/clear`) with `wait: false`, then `agent_prompt` (`"/rename <session_name>"`, `wait: false`), then `pane_rename`.
  3. Record `submitted_at` (current Unix epoch seconds **before** or at submission), call `agent_prompt` (`target`, `text: <prompt>`, **`wait: false`**), and build `watch_command`: `/opt/homebrew/bin/gemini-herdr-mcp watch-agent <pane_id> --after-ts <submitted_at>`.

#### Phase B: In-Turn Chained Local Watcher (3 Minutes per Step, Instant Early Wakeup)

Use this exact helper pattern for **both** `watch-agent` and `watch-shell`:

1. **Start the local watcher**: Call `client:run_command` (`RequiresNetworkAccess: false`, `WaitMsBeforeAsync: 10000`) with `watch_command`.
   - If the task finishes within 10s, `run_command` returns `exit_code: "0"` directly with JSON `stdout`.
2. **Wait via 4x chained `command_status` per reasoning step** (when `run_command` returns `status: "background"` and `command_id`):
   - In a **single model step**, emit **4 sequential `client:command_status` calls** on `command_id`:
     - Call 1: `WaitDurationSeconds: 45`, `OutputCharacterCount: 4000`
     - Call 2: `WaitDurationSeconds: 45`, `OutputCharacterCount: 4000`, `waitForPreviousTools: true`
     - Call 3: `WaitDurationSeconds: 45`, `OutputCharacterCount: 4000`, `waitForPreviousTools: true`
     - Call 4: `WaitDurationSeconds: 45`, `OutputCharacterCount: 4000`, `waitForPreviousTools: true`
   - Each single model step covers **`4 × 45s = 180s` (3 full minutes)** with **zero MCP calls**. The moment `watch-agent` or `watch-shell` exits, that call wakes early with `status: "done"`, and any remaining calls in the chain return immediately in 0ms.
   - Repeat another 4x chained step until one of the calls returns `status: "done"`.
3. **Read agent output immediately** (for `watch-agent`):
   - If `status == "blocked"` (`needs_user_action: true`): call `agent_read` (`target`, `source: "recent-unwrapped"`, `lines: 60`) and show the approval prompt to the user.
   - If `status` is `"idle"` or `"done"`: call `agent_read` (`target`, `source: "recent-unwrapped"`, `lines: 250`) and continue.

### 6. Execute Scripts and Commands + `watch-shell` (When Decision B = Use Herdr)

Keep all script and command executions bound to a **dedicated standalone tab** labeled `gemini-shell` (with its root shell panel also labeled `gemini-shell`) inside the project's Herdr space—**never split (`pane_split`) an existing tab** for `gemini-shell`:

- **Preferred path (`herdr_run_shell` + `watch-shell`)**:
  - **Quick commands (`<= 8s`, e.g. `git status`, quick unit check)**: Call `herdr_run_shell` with `project_name`, `cwd`, `command`, `panel_label: "gemini-shell"`, and `wait: true`. If it finishes within ~8s, `exit_code` and `output` return directly; if it takes longer, `herdr_run_shell` automatically hands off cleanly with `running: true` and `watch_command` instead of timing out MCP.
  - **Long-running scripts, builds, tests, or G5 benchmarks (`> 8s`)**: Call `herdr_run_shell` with **`wait: false`**. It dispatches immediately in `< 1s` and returns `job_id`, `log_file`, and `watch_command` (`/opt/homebrew/bin/gemini-herdr-mcp watch-shell <job_id>`). Then run `watch_command` via Phase B (`client:run_command` + 4x chained `command_status(WaitDurationSeconds: 45)`): `watch-shell` wakes within milliseconds of script exit and prints JSON with `exit_code`, `output`, and `log_file`.
  - If `herdr_run_shell` returns `workspace_not_found`: stop and ask the user per Step 4.
  - If `herdr_run_shell` returns `shell_panel_busy`: **stop and wait** (or watch the active `job_id` first) before sending the next command.

- **Atomic fallback path (if `herdr_run_shell` is not listed in `<mcp_servers>`)**:
  1. Verify `workspace_id` via `workspace_list` (stop and ask if missing), then find or create the standalone `gemini-shell` tab via `tab_list` / `tab_create` (`label: "gemini-shell"`, `focus: false`) + `pane_rename` (**never `pane_split`**). Confirm idle via `pane_process_info`.
  2. For long commands (`> 8s`), **never poll `pane_wait_output` in a loop**: wrap the command so it writes its exit code to a `/private/tmp/herdr-job-<tag>.done` file (or redirect output to a file), dispatch via `pane_run`, and wait on that `/private/tmp` file via `client:run_command` + 4x chained `command_status(45s)`. Only use `pane_wait_output` (`timeout_ms: 8000`) for short `< 8s` commands.

## Gotchas

- **Dedicated tab for shell commands**: Always isolate `gemini-shell` in its own standalone tab via `tab_create` (`label: "gemini-shell"`, `focus: false`) rather than splitting the user's active tab with `pane_split`.
- **Never block MCP on long shell commands or poll `pane_wait_output` repeatedly**: Always use `herdr_run_shell` (`wait: false`) + `gemini-herdr-mcp watch-shell <job_id>` (or `/private/tmp` sentinel file watching in atomic fallback) with 4x chained `command_status(45s)`.
- **Never use `invoke_subagent` for local Herdr tasks**: Gemini's background subagents and their automated wakeup turns execute in Google's cloud environment without the Mac desktop bridge (`client:*` / Local MCP).
- **Never pass `wait: true` on local TUI slash commands (`/new`, `/clear`, `/rename`)**: Always submit slash commands with `wait: false`.
- **Never clobber busy or blocked panels**: Always stop and report (or finish watching the active job) when the target panel is busy or waiting on an approval dialog.
- **Preserve user focus & topology**: Always keep `focus: false` when creating tabs or splitting panes, and never call `pane_close`, `tab_close`, or `workspace_close` unless explicitly requested.
