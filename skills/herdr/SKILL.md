---
name: herdr
description: Route external coding agent tasks (claude, codex, agy, grok, etc.) and local script or shell command executions into project-matched Herdr panels via the connected Herdr MCP server in the Gemini desktop app, keeping agent session names synchronized 1:1 with the Gemini session title plus a 3-letter suffix, isolating shell commands in a dedicated gemini-shell tab, and using in-turn chained event-mirror watching for long-running agent tasks without losing the desktop bridge. Use whenever the user asks to delegate work or reviews to claude, codex, agy, grok, or another CLI agent, asks to run a script, test suite, build, or terminal command on a local project, or mentions Herdr spaces or panels.
---
# herdr

Bind external coding agent delegation and local script execution in the Gemini desktop app to dedicated, reusable panels inside the matching Herdr project space, isolating script/command runs inside a dedicated standalone `gemini-shell` tab (never splitting the user's current tab), keeping every agent's session name synchronized with the current Gemini session name plus a 3-letter anti-collision code, prompting the user at most once per category per session, and waiting for long-running agent tasks directly inside the desktop turn via chained local event-mirror checks without triggering MCP short-timeout loops or losing Mac bridge access.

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

### 5. Execute External Agent Delegation + In-Turn Chained Event-Mirror Watch (When Decision A = Use Herdr)

**Two critical runtime rules in Gemini for macOS**:
1. **Never block inside MCP `agent_prompt --wait` / `agent_wait` / `events_wait`** for long tasks: Gemini's MCP call timeout (~13.5s) cuts off long waits and burns ~67 steps for a 15-minute review.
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

#### Phase B: In-Turn Chained Event-Mirror Watch (3 Minutes per Step, Instant Early Wakeup)

The host `launchd` bridge mirrors Herdr's live `pane_agent_status_changed` socket events into `/private/tmp/gemini-herdr-mcp-bridge-<uid>/agents.json` within milliseconds. `watch-agent` reads only that local `/private/tmp` file and exits immediately on `idle`, `done`, or `blocked`:

1. **Start the local watcher**: Call `client:run_command` (`RequiresNetworkAccess: false`, `WaitMsBeforeAsync: 10000`) with `watch_command`.
   - If the agent finishes within 10s, `run_command` returns `exit_code: "0"` directly; proceed straight to Step 3.
2. **Wait via 4x chained `command_status` per reasoning step** (when `run_command` returns `status: "background"` and `command_id`):
   - In a **single model step**, emit **4 sequential `client:command_status` calls** on `command_id`:
     - Call 1: `WaitDurationSeconds: 45`, `OutputCharacterCount: 2000`
     - Call 2: `WaitDurationSeconds: 45`, `OutputCharacterCount: 2000`, `waitForPreviousTools: true`
     - Call 3: `WaitDurationSeconds: 45`, `OutputCharacterCount: 2000`, `waitForPreviousTools: true`
     - Call 4: `WaitDurationSeconds: 45`, `OutputCharacterCount: 2000`, `waitForPreviousTools: true`
   - **Why this works cleanly**:
     - While `watch-agent` is still running, each single model step covers **`4 × 45s = 180s` (3 full minutes)**—a 15-minute Codex deep review uses **only 5 steps** (out of 120), and a 30-minute task uses **only 10 steps**.
     - The moment `watch-agent` exits (for example during Call 2), that call returns **early** with `status: "done"` and `stdout` containing the JSON result; any remaining calls in the chain (Calls 3–4) immediately return `"Command not found"` in **0ms** without blocking because the completed background handle was already reaped.
   - Repeat another 4x chained step until one of the calls returns `status: "done"`.
3. **Read agent output immediately in the same desktop turn** (with Mac bridge still attached):
   - Parse `stdout` from the `status: "done"` response:
     - If `status == "blocked"` (`needs_user_action: true`): call `agent_read` (`target`, `source: "recent-unwrapped"`, `lines: 60`) via Herdr MCP and present the approval prompt details to the user so they can approve it in Herdr.
     - If `status` is `"idle"` or `"done"`: call `agent_read` (`target`, `source: "recent-unwrapped"`, `lines: 250`) via Herdr MCP and proceed directly with code fixes, verification, or summarizing findings.

### 6. Execute Scripts and Commands (When Decision B = Use Herdr)

Keep all script and command executions bound to a **dedicated standalone tab** labeled `gemini-shell` (with its root shell panel also labeled `gemini-shell`) inside the project's Herdr space—**never split (`pane_split`) an existing tab** for `gemini-shell`:

- **Preferred single-call path (`herdr_run_shell` available)**:
  Call `client:execute_mcp` (`ServerName`: the connected `herdr*` server name, `ToolName`: `"herdr_run_shell"`, `destructiveHint`: `false`) with `project_name`, `cwd`, `command`, `panel_label: "gemini-shell"`, and `wait: true` (set `wait: false` only for long-running background dev servers).
  - Reuses the non-agent shell panel inside the existing `gemini-shell` tab, or creates a new standalone `gemini-shell` tab (`focus: false`) on first use without splitting the active tab.
  - If it returns `workspace_not_found`: stop and ask the user per Step 4.
  - If it returns `shell_panel_busy`: **stop and inform the user** that a foreground process is still running in `gemini-shell`; wait until it finishes before sending the next command.

- **Atomic fallback path (if `herdr_run_shell` is not yet listed on the running MCP server)**:
  1. Verify the matching `workspace_id` via `workspace_list` (stop and ask if missing).
  2. Call `tab_list` (`workspace_id`) and `pane_list` (`workspace_id`), and look for an existing tab with `label == "gemini-shell"` containing a non-agent shell pane:
     - If found: call `pane_process_info` (`pane_id`) to confirm no non-shell foreground job is running (stop and inform the user if busy), then reuse `pane_id`.
     - If absent (even if an older split `gemini-shell` pane exists inside another multi-pane tab): call `tab_create` (`workspace_id`, `cwd`, `label: "gemini-shell"`, `focus: false`) to open a dedicated tab, resolve its root `pane_id` (from `result.pane.pane_id` or via `pane_list` filtered by the new `tab_id`), and call `pane_rename` (`pane_id: <new_pane_id>`, `label: "gemini-shell"`). **Never call `pane_split` for `gemini-shell`.**
  3. Send the command with an exit-code sentinel via `pane_run`, wait on the sentinel via `pane_wait_output`, and read the output via `pane_read` (`source: "recent-unwrapped"`).

## Gotchas

- **Dedicated tab for shell commands**: Always isolate `gemini-shell` in its own standalone tab via `tab_create` (`label: "gemini-shell"`, `focus: false`) rather than splitting the user's active tab with `pane_split`.
- **Never use `invoke_subagent` for local Herdr tasks**: Gemini's background subagents and their automated wakeup turns execute in Google's cloud environment without the Mac desktop bridge (`client:*` / Local MCP). Always run `watch-agent` with 4x chained `command_status(WaitDurationSeconds: 45, waitForPreviousTools: true)` directly inside the desktop turn.
- **Never poll MCP `agent_wait` / `events_wait` in a short loop**: Always dispatch with `wait: false` and watch `/private/tmp/gemini-herdr-mcp-bridge-<uid>/agents.json` via `gemini-herdr-mcp watch-agent`.
- **Never pass `wait: true` on local TUI slash commands (`/new`, `/clear`, `/rename`)**: Those commands execute instantly inside the terminal UI without entering LLM `working` state, so `wait: true` would fail after 5 seconds with `agent_prompt_stalled`. Always submit slash commands with `wait: false`.
- **Never clobber busy or blocked panels**: Sending input to an agent in `blocked` state fails with `agent_blocked`, and typing into a busy shell corrupts stdin. Always stop and report when the target panel is busy or waiting on an approval dialog.
- **Preserve user focus**: Always keep `focus: false` when creating tabs or splitting panes so Herdr never steals terminal focus while the user is working.
- **Avoid closing user topology**: Never call `pane_close`, `tab_close`, or `workspace_close` unless the user explicitly asks to close a specific item.
