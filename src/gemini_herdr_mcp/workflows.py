"""High-level single-call Herdr workflows for Gemini App Skill orchestration."""

from __future__ import annotations

import os
import re
import secrets
import shlex
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .cli_runner import HerdrCliError, HerdrCliRunner

IDLE_SHELL_NAMES: Set[str] = {
    "zsh",
    "bash",
    "sh",
    "fish",
    "nu",
    "dash",
    "tcsh",
    "csh",
    "ksh",
    "login",
}

AGENT_NEW_SESSION_COMMANDS: Dict[str, str] = {
    "claude": "/clear",
    "agy": "/clear",
    "codex": "/new",
    "grok": "/new",
}


def get_new_session_slash_command(agent_kind: str) -> str:
    return AGENT_NEW_SESSION_COMMANDS.get(agent_kind.lower().strip(), "/new")


def format_session_pane_label(agent_kind: str, session_name: str) -> str:
    return f"{agent_kind} · {session_name.strip()}"


def extract_bound_session_name(pane_label: Optional[str], agent_kind: str) -> Optional[str]:
    if not pane_label:
        return None
    prefix = f"{agent_kind} · "
    if pane_label.startswith(prefix):
        val = pane_label[len(prefix) :].strip()
        return val or None
    return None


def sanitize_session_name(raw: str) -> str:
    """Clean control characters from a session title while preserving CJK, letters, digits, spaces, and hyphens."""
    cleaned = re.sub(r"[\r\n\t]+", " ", raw).strip()
    return cleaned[:96]


def _extract_list(resp: Dict[str, Any], key: str) -> List[Dict[str, Any]]:
    res = resp.get("result")
    if isinstance(res, dict) and isinstance(res.get(key), list):
        return [x for x in res[key] if isinstance(x, dict)]
    if isinstance(resp.get(key), list):
        return [x for x in resp[key] if isinstance(x, dict)]
    return []


def _norm_path(p: Optional[str]) -> str:
    if not p:
        return ""
    try:
        return os.path.normpath(os.path.expanduser(p.strip()))
    except Exception:
        return p.strip()


def find_matching_workspace(
    runner: HerdrCliRunner,
    project_name: str,
    cwd: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Find a Herdr workspace matching ``project_name`` (or ``cwd`` worktree root).

    Never auto-creates a workspace so the caller can prompt the user when missing.
    """
    ws_resp = runner.run(["workspace", "list"])
    workspaces = _extract_list(ws_resp, "workspaces")
    available = [
        {
            "workspace_id": w.get("workspace_id"),
            "label": w.get("label"),
            "active_tab_id": w.get("active_tab_id"),
        }
        for w in workspaces
    ]

    target_name = project_name.strip().lower()
    norm_cwd = _norm_path(cwd)

    for ws in workspaces:
        label = str(ws.get("label") or "").strip()
        if label and label.lower() == target_name:
            return ws, available

    for ws in workspaces:
        wt = ws.get("worktree")
        if isinstance(wt, dict):
            repo_name = str(wt.get("repo_name") or "").strip()
            if repo_name and repo_name.lower() == target_name:
                return ws, available
            if norm_cwd:
                for k in ("checkout_path", "repo_root"):
                    if _norm_path(wt.get(k)) == norm_cwd:
                        return ws, available

    return None, available


def choose_split_anchor_and_direction(
    runner: HerdrCliRunner,
    workspace: Dict[str, Any],
    panes: List[Dict[str, Any]],
) -> Tuple[str, str, Optional[str]]:
    """Select an anchor pane in the workspace's active tab and compute split direction."""
    active_tab = str(workspace.get("active_tab_id") or "")
    tab_panes = [p for p in panes if str(p.get("tab_id") or "") == active_tab] if active_tab else []
    candidates = tab_panes or panes
    if not candidates:
        raise HerdrCliError(
            f"Workspace '{workspace.get('label')}' ({workspace.get('workspace_id')}) has no panes to split.",
            code="no_panes_in_workspace",
        )

    focused = [p for p in candidates if p.get("focused")]
    anchor = focused[0] if focused else candidates[0]
    anchor_id = str(anchor["pane_id"])
    anchor_cwd = str(anchor.get("cwd") or anchor.get("foreground_cwd") or "").strip() or None

    direction = "right"
    try:
        layout_resp = runner.run(["pane", "layout", "--pane", anchor_id])
        res = layout_resp.get("result", layout_resp)
        layout = res.get("layout", res) if isinstance(res, dict) else {}
        for lp in layout.get("panes", []) if isinstance(layout, dict) else []:
            if isinstance(lp, dict) and lp.get("pane_id") == anchor_id:
                rect = lp.get("rect") or {}
                w = int(rect.get("width") or 0)
                h = int(rect.get("height") or 0)
                if w > 0 and h > 0:
                    direction = "right" if w >= (h * 2) else "down"
                break
    except Exception:
        direction = "right"

    return anchor_id, direction, anchor_cwd


def _make_unique_agent_name(
    project_name: str,
    agent_kind: str,
    ws_id: str,
    existing_agents: List[Dict[str, Any]],
) -> str:
    taken = {
        str(a.get("name") or "").strip()
        for a in existing_agents
        if a.get("name")
    }
    slug = re.sub(r"[^a-z0-9_-]+", "-", project_name.lower()).strip("-_")
    if not slug or not slug[0].isalpha():
        slug = f"p-{slug}" if slug else "proj"
    base = f"{slug[:18]}-{agent_kind}"[:31].rstrip("-_")
    if base not in taken:
        return base
    with_ws = f"{slug[:14]}-{ws_id}-{agent_kind}"[:31].rstrip("-_")
    if with_ws not in taken:
        return with_ws
    return f"ag-{ws_id}-{secrets.token_hex(3)}"[:31]


def _safe_preview_read(
    runner: HerdrCliRunner,
    *,
    pane_id: str,
    is_agent: bool,
    lines: int = 40,
) -> str:
    try:
        cmd = (
            ["agent", "read", pane_id, "--source", "recent-unwrapped", "--lines", str(lines)]
            if is_agent
            else ["pane", "read", "--source", "recent-unwrapped", "--lines", str(lines), pane_id]
        )
        r = runner.run(cmd, expect_json=False)
        return str(r.get("text") or "").strip()
    except Exception:
        return ""


def _watch_bin_path() -> str:
    return (
        "/opt/homebrew/bin/gemini-herdr-mcp"
        if Path("/opt/homebrew/bin/gemini-herdr-mcp").exists()
        else "gemini-herdr-mcp"
    )


def _ensure_agent_session_aligned(
    runner: HerdrCliRunner,
    *,
    target: str,
    pane_id: str,
    agent_kind: str,
    desired_session_name: Optional[str],
    current_pane_label: Optional[str],
    reused_existing_panel: bool,
    command_delay_sec: float = 0.55,
) -> Dict[str, Any]:
    """Ensure the CLI agent inside ``pane_id`` is running a session named ``desired_session_name``."""
    if not desired_session_name:
        return {"aligned": False, "session_name": None, "session_action": "none"}

    clean_session = sanitize_session_name(desired_session_name)
    if not clean_session:
        return {"aligned": False, "session_name": None, "session_action": "none"}

    current_bound = extract_bound_session_name(current_pane_label, agent_kind)
    if reused_existing_panel and current_bound == clean_session:
        return {
            "aligned": True,
            "session_name": clean_session,
            "previous_session_name": current_bound,
            "session_action": "reused_matching_session",
        }

    actions_sent: List[str] = []
    if reused_existing_panel:
        reset_cmd = get_new_session_slash_command(agent_kind)
        runner.run(["agent", "prompt", target, reset_cmd], timeout_ms=15_000)
        actions_sent.append(reset_cmd)
        if command_delay_sec > 0:
            time.sleep(command_delay_sec)

    rename_cmd = f"/rename {clean_session}"
    runner.run(["agent", "prompt", target, rename_cmd], timeout_ms=15_000)
    actions_sent.append(rename_cmd)
    if command_delay_sec > 0:
        time.sleep(command_delay_sec)

    expected_label = format_session_pane_label(agent_kind, clean_session)
    runner.run(["pane", "rename", pane_id, expected_label])

    return {
        "aligned": True,
        "session_name": clean_session,
        "previous_session_name": current_bound,
        "session_action": "created_new_session_and_renamed"
        if reused_existing_panel
        else "named_initial_session",
        "commands_sent": actions_sent,
        "pane_label": expected_label,
    }


def delegate_to_agent(
    runner: HerdrCliRunner,
    *,
    project_name: str,
    agent_kind: str,
    prompt: str,
    session_name: Optional[str] = None,
    cwd: Optional[str] = None,
    wait: bool = True,
    timeout_ms: int = 300_000,
    lines: int = 200,
    agent_args: Optional[List[str]] = None,
    slash_delay_sec: float = 0.55,
) -> Dict[str, Any]:
    """Single-call workflow for Agent panel reuse/creation + session name alignment in matching Space."""
    ws, available = find_matching_workspace(runner, project_name, cwd)
    if ws is None:
        return {
            "ok": False,
            "error": {
                "code": "workspace_not_found",
                "message": (
                    f"No Herdr space matching project '{project_name}' was found. "
                    "Do not create a space automatically; ask the user first."
                ),
                "project_name": project_name,
                "available_workspaces": available,
            },
        }

    ws_id = str(ws["workspace_id"])
    ws_label = str(ws.get("label") or ws_id)

    panes_resp = runner.run(["pane", "list", "--workspace", ws_id])
    ws_panes = _extract_list(panes_resp, "panes")
    pane_by_id = {str(p.get("pane_id") or ""): p for p in ws_panes if p.get("pane_id")}

    ag_resp = runner.run(["agent", "list"])
    all_agents = _extract_list(ag_resp, "agents")
    ws_kind_agents = [
        ag
        for ag in all_agents
        if (
            str(ag.get("workspace_id") or "") == ws_id
            or str(ag.get("pane_id") or "").startswith(f"{ws_id}:")
        )
        and str(ag.get("agent") or ag.get("kind") or "") == agent_kind
    ]

    reused_existing = False
    target: str
    pane_id: str
    current_pane_label: Optional[str] = None

    if ws_kind_agents:
        ready_agents = [
            ag
            for ag in ws_kind_agents
            if str(ag.get("agent_status") or ag.get("status") or "") in ("idle", "done")
            and not ag.get("launch_pending", False)
        ]
        if not ready_agents:
            busy = ws_kind_agents[0]
            busy_pane = str(busy.get("pane_id") or "")
            busy_target = str(busy.get("name") or busy_pane)
            busy_status = str(busy.get("agent_status") or busy.get("status") or "unknown")
            return {
                "ok": False,
                "error": {
                    "code": "agent_busy_or_blocked",
                    "status": busy_status,
                    "workspace_id": ws_id,
                    "workspace_label": ws_label,
                    "pane_id": busy_pane,
                    "target": busy_target,
                    "agent_kind": agent_kind,
                    "message": (
                        f"Agent '{agent_kind}' ({busy_target}) in space '{ws_label}' is currently '{busy_status}'. "
                        "Stop and wait for it to finish (or for the user to resolve any dialog) before reusing this panel."
                    ),
                    "recent_screen": _safe_preview_read(runner, pane_id=busy_target, is_agent=True),
                },
            }

        chosen = ready_agents[0]
        pane_id = str(chosen.get("pane_id") or "")
        target = str(chosen.get("name") or pane_id)
        pinfo = pane_by_id.get(pane_id, {})
        current_pane_label = str(pinfo.get("label") or "").strip() or None
        reused_existing = True
    else:
        anchor_id, direction, anchor_cwd = choose_split_anchor_and_direction(runner, ws, ws_panes)
        effective_cwd = _norm_path(cwd) or anchor_cwd

        split_cmd = ["pane", "split", "--pane", anchor_id, "--direction", direction, "--no-focus"]
        if effective_cwd:
            split_cmd.extend(["--cwd", effective_cwd])
        split_resp = runner.run(split_cmd)
        split_res = split_resp.get("result", split_resp)
        pane_obj = split_res.get("pane", split_res) if isinstance(split_res, dict) else {}
        pane_id = str(pane_obj.get("pane_id") or "")
        if not pane_id:
            return {
                "ok": False,
                "error": {
                    "code": "pane_split_failed",
                    "message": "Failed to obtain new pane_id from herdr pane split.",
                    "details": split_resp,
                },
            }

        agent_name = _make_unique_agent_name(project_name, agent_kind, ws_id, all_agents)
        start_cmd = [
            "agent",
            "start",
            agent_name,
            "--kind",
            agent_kind,
            "--pane",
            pane_id,
            "--timeout",
            "45000",
        ]
        if agent_args:
            start_cmd.append("--")
            start_cmd.extend(str(a) for a in agent_args)

        try:
            runner.run(start_cmd, timeout_ms=45_000)
        except HerdrCliError as exc:
            if exc.code == "agent_not_ready":
                return {
                    "ok": False,
                    "error": {
                        "code": "agent_startup_blocked",
                        "workspace_id": ws_id,
                        "workspace_label": ws_label,
                        "pane_id": pane_id,
                        "target": agent_name,
                        "message": (
                            f"Started '{agent_kind}' in new panel {pane_id} ({agent_name}), "
                            "but it is waiting on an initial interactive prompt/dialog. Resolve it in Herdr first."
                        ),
                        "recent_screen": _safe_preview_read(runner, pane_id=pane_id, is_agent=False),
                    },
                }
            raise
        target = agent_name
        reused_existing = False

    session_sync = _ensure_agent_session_aligned(
        runner,
        target=target,
        pane_id=pane_id,
        agent_kind=agent_kind,
        desired_session_name=session_name,
        current_pane_label=current_pane_label,
        reused_existing_panel=reused_existing,
        command_delay_sec=slash_delay_sec,
    )

    submitted_at = round(time.time(), 3)
    prompt_cmd = ["agent", "prompt", target, prompt]
    if wait:
        prompt_cmd.extend(["--wait", "--timeout", str(timeout_ms)])
    prompt_resp = runner.run(prompt_cmd, timeout_ms=timeout_ms if wait else 30_000)

    if not wait:
        from .bridge import default_agent_state_file

        state_file = str(default_agent_state_file())
        watch_cmd = f"{_watch_bin_path()} watch-agent {shlex.quote(pane_id)} --after-ts {submitted_at}"
        return {
            "ok": True,
            "workspace_id": ws_id,
            "workspace_label": ws_label,
            "pane_id": pane_id,
            "target": target,
            "agent_kind": agent_kind,
            "reused_existing_panel": reused_existing,
            "session": session_sync,
            "waited": False,
            "submitted_at": submitted_at,
            "state_file": state_file,
            "watch_command": watch_cmd,
            "submission": prompt_resp.get("result", prompt_resp),
        }

    state_resp = runner.run(["agent", "get", target])
    read_resp = runner.run(
        ["agent", "read", target, "--source", "recent-unwrapped", "--lines", str(lines)],
        expect_json=False,
    )
    return {
        "ok": True,
        "workspace_id": ws_id,
        "workspace_label": ws_label,
        "pane_id": pane_id,
        "target": target,
        "agent_kind": agent_kind,
        "reused_existing_panel": reused_existing,
        "session": session_sync,
        "waited": True,
        "submission": prompt_resp.get("result", prompt_resp),
        "agent": state_resp.get("result", state_resp),
        "output": read_resp.get("text", ""),
    }


def _check_shell_pane_idle(runner: HerdrCliRunner, pane_id: str) -> Tuple[bool, List[Dict[str, Any]]]:
    """Verify that ``pane_id`` is at an idle shell prompt with no active foreground command."""
    try:
        proc_resp = runner.run(["pane", "process-info", "--pane", pane_id])
    except Exception:
        return True, []

    res = proc_resp.get("result", proc_resp)
    pinfo = res.get("process_info", res) if isinstance(res, dict) else {}
    if not isinstance(pinfo, dict):
        return True, []

    shell_pid = pinfo.get("shell_pid")
    fg_list = pinfo.get("foreground_processes")
    if not isinstance(fg_list, list) or not fg_list:
        return True, []

    busy_procs: List[Dict[str, Any]] = []
    for proc in fg_list:
        if not isinstance(proc, dict):
            continue
        pid = proc.get("pid")
        name = str(proc.get("name") or "").strip().lstrip("-").lower()
        base_name = os.path.basename(name)
        if shell_pid is not None and pid == shell_pid:
            continue
        if base_name in IDLE_SHELL_NAMES:
            continue
        busy_procs.append(proc)

    return len(busy_procs) == 0, busy_procs


def _prepare_tracked_shell_job(
    *,
    bridge_dir: Path,
    job_id: str,
    ws_id: str,
    ws_label: str,
    tab_id: Optional[str],
    pane_id: str,
    panel_label: str,
    norm_cwd: str,
    command: str,
) -> Tuple[Path, Path, Path]:
    """Create a self-cleaning job wrapper that tees output to log_file and writes atomic job_id.json on exit."""
    from .bridge import _atomic_write_json, default_shell_jobs_dir

    jobs_dir = default_shell_jobs_dir(bridge_dir)
    jobs_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    script_file = jobs_dir / f"{job_id}.sh"
    job_file = jobs_dir / f"{job_id}.json"
    log_file = jobs_dir / f"{job_id}.log"

    started_at = round(time.time(), 3)
    _atomic_write_json(
        job_file,
        {
            "job_id": job_id,
            "status": "running",
            "started_at": started_at,
            "workspace_id": ws_id,
            "workspace_label": ws_label,
            "tab_id": tab_id,
            "pane_id": pane_id,
            "panel_label": panel_label,
            "cwd": norm_cwd or None,
            "log_file": str(log_file),
        },
    )

    cd_line = f"  cd {shlex.quote(norm_cwd)} || exit $?\n" if norm_cwd else ""
    py_bin = "/opt/homebrew/bin/python3" if Path("/opt/homebrew/bin/python3").exists() else "python3"
    finalize_py = (
        "import json, os, sys, time; "
        "p = sys.argv[1]; ec = int(sys.argv[2]); tmp = p + '.tmp'; "
        "d = json.load(open(p, encoding='utf-8')) if os.path.exists(p) else {}; "
        "d.update({'status': 'done', 'exit_code': ec, 'finished_at': round(time.time(), 3)}); "
        "f = open(tmp, 'w', encoding='utf-8'); json.dump(d, f, ensure_ascii=False); f.close(); "
        "os.chmod(tmp, 0o600); os.replace(tmp, p)"
    )
    script_body = (
        "#!/usr/bin/env bash\n"
        f"rm -f {shlex.quote(str(script_file))}\n"
        f": > {shlex.quote(str(log_file))}\n"
        f"chmod 600 {shlex.quote(str(log_file))} 2>/dev/null || true\n"
        "(\n"
        f"{cd_line}"
        f"{command}\n"
        f") > >(tee -a {shlex.quote(str(log_file))}) 2>&1\n"
        "__herdr_ec=$?\n"
        "wait 2>/dev/null || true\n"
        f"{shlex.quote(py_bin)} -c {shlex.quote(finalize_py)} {shlex.quote(str(job_file))} \"$__herdr_ec\"\n"
    )
    fd = os.open(str(script_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
    try:
        os.write(fd, script_body.encode("utf-8"))
    finally:
        os.close(fd)

    return script_file, job_file, log_file


def run_in_dedicated_shell(
    runner: HerdrCliRunner,
    *,
    project_name: str,
    command: str,
    cwd: Optional[str] = None,
    panel_label: str = "gemini-shell",
    wait: bool = True,
    timeout_ms: int = 120_000,
    lines: int = 200,
    fast_wait_ms: Optional[int] = None,
    bridge_dir: Optional[Path] = None,
    max_chars: int = 16_000,
) -> Dict[str, Any]:
    """Single-call workflow for Dedicated reusable Shell tab/panel in matching Space.

    - Always isolates ``panel_label`` (default ``gemini-shell``) in its own standalone tab
      via ``tab create --no-focus`` rather than splitting the user's current tab.
    - Writes tracked job metadata & output log into `/private/tmp/gemini-herdr-mcp-bridge-<uid>/jobs/`
      so long-running scripts can be watched with zero MCP calls via `gemini-herdr-mcp watch-shell <job_id>`.
    - When ``fast_wait_ms`` is set (automatically enabled for sandboxed Local MCP calls), waits up to
      ~8s for quick commands and gracefully hands off to `watch_command` (`running=True`) instead of
      timing out the MCP pipe.
    """
    from .bridge import clamp_output_text, default_bridge_dir, watch_shell_job

    ws, available = find_matching_workspace(runner, project_name, cwd)
    if ws is None:
        return {
            "ok": False,
            "error": {
                "code": "workspace_not_found",
                "message": (
                    f"No Herdr space matching project '{project_name}' was found. "
                    "Do not create a space automatically; ask the user first."
                ),
                "project_name": project_name,
                "available_workspaces": available,
            },
        }

    ws_id = str(ws["workspace_id"])
    ws_label = str(ws.get("label") or ws_id)

    tabs_resp = runner.run(["tab", "list", "--workspace", ws_id])
    ws_tabs = _extract_list(tabs_resp, "tabs")
    matching_tab_ids = {
        str(t.get("tab_id") or "")
        for t in ws_tabs
        if str(t.get("label") or "").strip() == panel_label and t.get("tab_id")
    }

    panes_resp = runner.run(["pane", "list", "--workspace", ws_id])
    ws_panes = _extract_list(panes_resp, "panes")

    ag_resp = runner.run(["agent", "list"])
    agent_pane_ids = {
        str(a.get("pane_id") or "")
        for a in _extract_list(ag_resp, "agents")
        if a.get("pane_id")
    }

    matching_shells = [
        p
        for p in ws_panes
        if str(p.get("tab_id") or "") in matching_tab_ids
        and str(p.get("pane_id") or "") not in agent_pane_ids
        and not p.get("agent")
    ]
    matching_shells.sort(
        key=lambda p: 0 if str(p.get("label") or "").strip() == panel_label else 1
    )

    reused_existing = False
    pane_id: str
    tab_id: Optional[str] = None

    if matching_shells:
        chosen = matching_shells[0]
        pane_id = str(chosen["pane_id"])
        tab_id = str(chosen.get("tab_id") or "") or None
        is_idle, busy_procs = _check_shell_pane_idle(runner, pane_id)
        if not is_idle:
            return {
                "ok": False,
                "error": {
                    "code": "shell_panel_busy",
                    "workspace_id": ws_id,
                    "workspace_label": ws_label,
                    "tab_id": tab_id,
                    "pane_id": pane_id,
                    "panel_label": panel_label,
                    "foreground_processes": busy_procs,
                    "message": (
                        f"Dedicated shell tab '{panel_label}' ({pane_id}) in space '{ws_label}' "
                        "is still running a foreground process. Wait for it to finish before running another command."
                    ),
                    "recent_screen": _safe_preview_read(runner, pane_id=pane_id, is_agent=False),
                },
            }
        reused_existing = True
    else:
        fallback_cwd: Optional[str] = None
        if ws_panes:
            focused = [p for p in ws_panes if p.get("focused")]
            ref_pane = focused[0] if focused else ws_panes[0]
            fallback_cwd = str(ref_pane.get("cwd") or ref_pane.get("foreground_cwd") or "").strip() or None
        effective_cwd = _norm_path(cwd) or fallback_cwd

        tab_cmd = ["tab", "create", "--workspace", ws_id, "--label", panel_label, "--no-focus"]
        if effective_cwd:
            tab_cmd.extend(["--cwd", effective_cwd])
        tab_resp = runner.run(tab_cmd)
        tab_res = tab_resp.get("result", tab_resp)
        tab_obj = tab_res.get("tab", tab_res) if isinstance(tab_res, dict) else {}
        root_pane_obj = tab_res.get("root_pane", {}) if isinstance(tab_res, dict) else {}
        pane_obj = tab_res.get("pane", {}) if isinstance(tab_res, dict) else {}

        tab_id = str(
            (tab_obj.get("tab_id") if isinstance(tab_obj, dict) else None)
            or (tab_res.get("tab_id") if isinstance(tab_res, dict) else None)
            or ""
        ) or None
        pane_id = str(
            (root_pane_obj.get("pane_id") if isinstance(root_pane_obj, dict) else None)
            or (pane_obj.get("pane_id") if isinstance(pane_obj, dict) else None)
            or (tab_res.get("pane_id") if isinstance(tab_res, dict) else None)
            or (tab_obj.get("active_pane_id") if isinstance(tab_obj, dict) else None)
            or ""
        )

        if not pane_id and tab_id:
            refreshed = _extract_list(runner.run(["pane", "list", "--workspace", ws_id]), "panes")
            tab_panes = [p for p in refreshed if str(p.get("tab_id") or "") == tab_id and p.get("pane_id")]
            if tab_panes:
                pane_id = str(tab_panes[0]["pane_id"])

        if not pane_id:
            return {
                "ok": False,
                "error": {
                    "code": "tab_create_failed",
                    "message": "Failed to obtain root pane_id from herdr tab create.",
                    "details": tab_resp,
                },
            }
        runner.run(["pane", "rename", pane_id, panel_label])
        reused_existing = False

    norm_cwd = _norm_path(cwd)
    tok = secrets.token_hex(6)
    job_id = f"{int(time.time())}_{tok}"
    use_local_tmp_script = not bool(runner.config.machine)

    if use_local_tmp_script:
        eff_bdir = bridge_dir or default_bridge_dir()
        script_file, job_file, log_file = _prepare_tracked_shell_job(
            bridge_dir=eff_bdir,
            job_id=job_id,
            ws_id=ws_id,
            ws_label=ws_label,
            tab_id=tab_id,
            pane_id=pane_id,
            panel_label=panel_label,
            norm_cwd=norm_cwd,
            command=command,
        )
        watch_cmd = f"{_watch_bin_path()} watch-shell {shlex.quote(job_id)}"
        if bridge_dir is not None:
            watch_cmd += f" --bridge-dir {shlex.quote(str(eff_bdir))}"
        runner.run(["pane", "run", pane_id, f"bash {shlex.quote(str(script_file))}"])

        if not wait:
            return {
                "ok": True,
                "workspace_id": ws_id,
                "workspace_label": ws_label,
                "tab_id": tab_id,
                "pane_id": pane_id,
                "panel_label": panel_label,
                "reused_existing_panel": reused_existing,
                "waited": False,
                "running": True,
                "job_id": job_id,
                "job_file": str(job_file),
                "log_file": str(log_file),
                "watch_command": watch_cmd,
            }

        effective_wait_ms = fast_wait_ms if (fast_wait_ms is not None and fast_wait_ms > 0) else timeout_ms
        watched = watch_shell_job(
            str(job_file),
            bridge_dir=eff_bdir,
            timeout_ms=effective_wait_ms,
            poll_ms=80,
            max_chars=max_chars,
        )
        if watched.get("matched"):
            return {
                "ok": True,
                "workspace_id": ws_id,
                "workspace_label": ws_label,
                "tab_id": tab_id,
                "pane_id": pane_id,
                "panel_label": panel_label,
                "reused_existing_panel": reused_existing,
                "waited": True,
                "running": False,
                "job_id": job_id,
                "log_file": str(log_file),
                "exit_code": watched.get("exit_code"),
                "command_succeeded": watched.get("command_succeeded", False),
                "output_truncated": watched.get("output_truncated", False),
                "output_total_chars": watched.get("output_total_chars", 0),
                "output": watched.get("output", ""),
            }

        # Graceful handoff when command is still running past fast_wait_ms (never crash MCP pipe)
        if fast_wait_ms is not None:
            return {
                "ok": True,
                "workspace_id": ws_id,
                "workspace_label": ws_label,
                "tab_id": tab_id,
                "pane_id": pane_id,
                "panel_label": panel_label,
                "reused_existing_panel": reused_existing,
                "waited": False,
                "running": True,
                "handed_off_to_watch": True,
                "job_id": job_id,
                "job_file": str(job_file),
                "log_file": str(log_file),
                "watch_command": watch_cmd,
                "message": (
                    f"Command is still running in '{panel_label}' ({pane_id}) after {effective_wait_ms / 1000.0:.1f}s. "
                    f"Run `{watch_cmd}` via run_command + chained command_status to wait without MCP timeouts."
                ),
            }

        return {
            "ok": False,
            "error": {
                "code": "timeout",
                "workspace_id": ws_id,
                "workspace_label": ws_label,
                "tab_id": tab_id,
                "pane_id": pane_id,
                "job_id": job_id,
                "log_file": str(log_file),
                "watch_command": watch_cmd,
                "message": f"Command in '{panel_label}' ({pane_id}) timed out after {effective_wait_ms / 1000.0:.1f}s.",
            },
        }

    # Remote SSH (--machine) fallback where local /private/tmp is not shared with target host
    start_marker = f"__HERDR_START_{tok}__"
    end_prefix = f"__HERDR_END_{tok}:"
    if not wait:
        dispatch_line = f"cd {shlex.quote(norm_cwd)} && {command}" if norm_cwd else command
        runner.run(["pane", "run", pane_id, dispatch_line])
        time.sleep(0.3)
        preview = _safe_preview_read(runner, pane_id=pane_id, is_agent=False, lines=lines)
        return {
            "ok": True,
            "workspace_id": ws_id,
            "workspace_label": ws_label,
            "tab_id": tab_id,
            "pane_id": pane_id,
            "panel_label": panel_label,
            "reused_existing_panel": reused_existing,
            "waited": False,
            "running": True,
            "output": preview,
        }

    inner = f"cd {shlex.quote(norm_cwd)} && {command}" if norm_cwd else command
    dispatch_line = (
        f"printf '%s\\n' {shlex.quote(start_marker)}; "
        f"( {inner} ); __herdr_ec=$?; "
        f"printf '{end_prefix}%d__\\n' \"$__herdr_ec\""
    )
    runner.run(["pane", "run", pane_id, dispatch_line])
    runner.run(
        [
            "pane",
            "wait-output",
            "--match",
            end_prefix,
            "--source",
            "recent-unwrapped",
            "--timeout",
            str(timeout_ms),
            pane_id,
        ],
        timeout_ms=timeout_ms,
    )
    read_lines = max(lines, 200)
    read_resp = runner.run(
        ["pane", "read", "--source", "recent-unwrapped", "--lines", str(read_lines), pane_id],
        expect_json=False,
    )
    raw_output = str(read_resp.get("text") or "")
    exit_code: Optional[int] = None
    m = re.search(re.escape(end_prefix) + r"(-?\d+)__", raw_output)
    if m:
        exit_code = int(m.group(1))
    sliced = raw_output
    if start_marker in sliced:
        sliced = sliced.split(start_marker, 1)[-1]
    if end_prefix in sliced:
        sliced = sliced.rsplit(end_prefix, 1)[0]
    cleaned_output, trunc, total_chars = clamp_output_text(sliced.strip("\r\n"), max_chars=max_chars)
    return {
        "ok": True,
        "workspace_id": ws_id,
        "workspace_label": ws_label,
        "tab_id": tab_id,
        "pane_id": pane_id,
        "panel_label": panel_label,
        "reused_existing_panel": reused_existing,
        "waited": True,
        "running": False,
        "exit_code": exit_code,
        "command_succeeded": (exit_code == 0) if exit_code is not None else True,
        "output_truncated": trunc,
        "output_total_chars": total_chars,
        "output": cleaned_output,
    }
