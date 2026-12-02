---
name: herdr
description: Route external coding agent tasks (claude, codex, agy, grok, etc.) and local script or shell command executions into project-matched Herdr panels via the connected Herdr MCP server in the Gemini desktop app, keeping agent session names synchronized 1:1 with the Gemini session title plus a 3-letter suffix. Use whenever the user asks to delegate work or reviews to claude, codex, agy, grok, or another CLI agent, asks to run a script, test suite, build, or terminal command on a local project, or mentions Herdr spaces or panels.
---
# herdr

Bind external coding agent delegation and local script execution in the Gemini desktop app to dedicated, reusable panels inside the matching Herdr project space, keeping every agent's session name synchronized with the current Gemini session name plus a 3-letter anti-collision code, and prompting the user at most once per category per session.

## When to Use

- The user asks to delegate coding, debugging, or code review tasks to another CLI agent (`claude`, `codex`, `agy`, `grok`, or any other Herdr-supported agent).
- The user asks to run a script, test suite, build command, or terminal CLI workflow on a local project in the Gemini desktop app.
- The user explicitly asks to inspect, reuse, or interact with Herdr spaces, panels, or agents.

## Steps

### 1. Verify Gemini Desktop App + Herdr MCP Availability

1. Check `<mcp_servers>` in context for a connected Herdr MCP server (whose name is `herdr` or starts with `herdr-`, such as `herdr-13bdc0`).
2. Ensure `client:execute_mcp` (and `client:list_mcp` if needed) is loaded; if deferred, load it first via `retriever:expand_tools`.
3. Only operate this skill inside the Gemini desktop app where a local Herdr MCP server is connected. If no Herdr MCP server is present in the current session (for example on mobile or web without the local MCP bridge), skip Herdr routing and inform the user briefly if they explicitly requested Herdr.

### 2. Enforce Independent Once-Per-Session Routing Prompts

Maintain two **separate** session-level routing decisions across the current conversation history:

- **Decision A (External Agent Routing)**: Whether tasks for `claude`, `codex`, `agy`, `grok`, etc. run through Herdr panels.
- **Decision B (Script / Shell Execution Routing)**: Whether local scripts, tests, and shell commands run through a Herdr shell panel.

Follow these session memory rules strictly:

1. Before asking, inspect earlier messages in the current conversation:
   - If the user already answered Decision A earlier in this session (or explicitly instructed in their prompt to use Herdr for that agent), reuse Decision A silently for all subsequent external agent tasks in this session.
   - If the user already answered Decision B earlier in this session (or explicitly instructed in their prompt to run commands in Herdr), reuse Decision B silently for all subsequent script/command executions in this session.
   - Update a decision only if the user explicitly asks to change it mid-session.
2. When Decision A has **not** yet been established in this session and an external agent task arises, first compute `session_name` per Step 3, then ask the user once (via `ask_question`) whether external agent tasks in this session should run through Herdr using that unified `session_name`.
3. When Decision B has **not** yet been established in this session and a script or shell command needs to run, ask the user once (independently from Decision A, via `ask_question`) whether script and command executions in this session should run through a Herdr shell panel vs. Gemini's built-in command runner.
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

### 5. Execute External Agent Delegation + Session Alignment (When Decision A = Use Herdr)

Before sending a task prompt to a reused agent panel, always verify its active session matches `session_name`; if mismatched, create a fresh internal session inside that agent panel and rename it to `session_name`.

- **Preferred single-call path (`herdr_delegate_agent` available)**:
  Call `client:execute_mcp` (`ServerName`: the connected `herdr*` server name, `ToolName`: `"herdr_delegate_agent"`, `destructiveHint`: `false`) passing `project_name`, `cwd`, `agent_kind` (`"claude"`, `"codex"`, `"agy"`, `"grok"`, etc.), `session_name`, `prompt`, and `wait: true`.
  - `herdr_delegate_agent` automatically checks the panel label (`<agent_kind> · <session_name>`), reuses the current session when matched, sends the agent's new-session command + `/rename <session_name>` when mismatched, and stops with `workspace_not_found` or `agent_busy_or_blocked` per your rules.

- **Atomic fallback path (if the running MCP server has not yet reloaded `herdr_delegate_agent`)**:
  1. Call `workspace_list` (`destructiveHint: false`) to find the `workspace_id` whose `label` matches `project_name`. If none matches, stop and ask the user.
  2. Call `pane_list` (`workspace_id`) and `agent_list` (`workspace_id`, `kind: <agent_kind>`):
     - If an existing panel of that kind is `working`, `blocked`, or `unknown`: **stop and wait**; report its status and recent screen preview without creating a duplicate panel.
     - If **no** panel of that kind exists in that space: call `pane_split` (`pane_id`, `cwd`, `focus: false`), call `agent_start` (`name`, `kind`, `pane_id`), call `agent_prompt` (`target`, `text: "/rename <session_name>"`, `wait: false`), and call `pane_rename` (`pane_id`, `label: "<agent_kind> · <session_name>"`).
     - If an existing panel of that kind is `idle` or `done`: inspect its pane `label` from `pane_list`:
       - **Matches `"<agent_kind> · <session_name>"`**: keep the current agent session as-is.
       - **Does NOT match `"<agent_kind> · <session_name>"`**: start a fresh internal session inside that panel by calling `agent_prompt` with `wait: false` using the agent's official reset slash command:
         - `codex`: `/new`
         - `grok`: `/new`
         - `claude`: `/clear` (no arguments, preserving the previous saved session intact)
         - `agy`: `/clear`
         Then call `agent_prompt` (`target`, `text: "/rename <session_name>"`, `wait: false`) and call `pane_rename` (`pane_id`, `label: "<agent_kind> · <session_name>"`).
  3. Call `agent_dispatch_and_read` (`target`, `text`, `timeout_ms`, `lines`) to submit the actual task prompt, wait for completion, and read the unwrapped output.

### 6. Execute Scripts and Commands (When Decision B = Use Herdr)

Keep all script executions bound to a single dedicated shell panel labeled `gemini-shell` inside the project's Herdr space:

- **Preferred single-call path (`herdr_run_shell` available)**:
  Call `client:execute_mcp` (`ServerName`: the connected `herdr*` server name, `ToolName`: `"herdr_run_shell"`, `destructiveHint`: `false`) with `project_name`, `cwd`, `command`, `panel_label: "gemini-shell"`, and `wait: true` (set `wait: false` only for long-running background dev servers).
  - If it returns `workspace_not_found`: stop and ask the user per Step 4.
  - If it returns `shell_panel_busy`: **stop and inform the user** that a foreground process is still running in `gemini-shell`; wait until it finishes before sending the next command.

- **Atomic fallback path (if `herdr_run_shell` is not yet listed on the running MCP server)**:
  1. Verify the matching `workspace_id` via `workspace_list` (stop and ask if missing).
  2. Call `pane_list` (`workspace_id`) and look for an existing non-agent pane with `label == "gemini-shell"`:
     - If found: call `pane_process_info` (`pane_id`) to confirm no non-shell foreground job is running (stop and inform the user if busy), then reuse `pane_id`.
     - If absent: call `pane_split` (`pane_id` in that space, `cwd`, `focus: false`) and immediately call `pane_rename` (`pane_id: <new_pane_id>`, `label: "gemini-shell"`).
  3. Send the command with an exit-code sentinel via `pane_run`, wait on the sentinel via `pane_wait_output`, and read the output via `pane_read` (`source: "recent-unwrapped"`).

## Gotchas

- **Never pass `wait: true` on local TUI slash commands (`/new`, `/clear`, `/rename`)**: Those commands execute instantly inside the terminal UI without entering LLM `working` state, so `wait: true` would fail after 5 seconds with `agent_prompt_stalled`. Always submit slash commands with `wait: false`, then use `wait: true` on the real task prompt.
- **Never clobber busy or blocked panels**: Sending input to an agent in `blocked` state fails with `agent_blocked`, and typing into a busy shell corrupts stdin. Always stop and report when the target panel is busy or waiting on an approval dialog.
- **Preserve user focus**: Always keep `focus: false` when splitting panes so Herdr never steals terminal focus while the user is working.
- **Avoid closing user topology**: Never call `pane_close`, `tab_close`, or `workspace_close` unless the user explicitly asks to close a specific item.
