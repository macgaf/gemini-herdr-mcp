"""Safe, structured wrapper over the local ``herdr`` CLI."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Dict, List, Optional, Sequence

from .config import ServerConfig


class HerdrCliError(RuntimeError):
    """Raised when a ``herdr`` CLI command returns a non-zero exit code or times out."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = 1,
        code: Optional[str] = None,
        details: Optional[Any] = None,
        cmd: Optional[Sequence[str]] = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code or "herdr_cli_error"
        self.details = details
        self.cmd = list(cmd) if cmd else []

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "ok": False,
            "error": {
                "code": self.code,
                "message": str(self),
                "exit_code": self.exit_code,
            },
        }
        if self.details is not None:
            payload["error"]["details"] = self.details
        return payload


class HerdrCliRunner:
    """Executes ``herdr`` CLI subcommands with host-resolved socket/config paths."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config

    def build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        # Ensure Homebrew and /usr/local are on PATH for child agent helpers (codex, claude, agy, git)
        extra_paths = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        current_parts = [p for p in env.get("PATH", "").split(":") if p]
        for p in reversed(extra_paths):
            if p not in current_parts:
                current_parts.insert(0, p)
        env["PATH"] = ":".join(current_parts)

        if not self.config.machine:
            env["HERDR_SOCKET_PATH"] = str(self.config.socket_path)
            if self.config.config_path:
                env["HERDR_CONFIG_PATH"] = str(self.config.config_path)
        if self.config.session:
            env["HERDR_SESSION"] = self.config.session
        return env

    def build_base_argv(self, *, include_machine: bool = True) -> List[str]:
        argv = [self.config.herdr_bin]
        if self.config.machine and include_machine:
            argv.extend(["--machine", self.config.machine])
        elif self.config.session:
            argv.extend(["--session", self.config.session])
        return argv

    def run(
        self,
        args: Sequence[str],
        *,
        timeout_ms: Optional[int] = None,
        expect_json: bool = True,
        include_machine: bool = True,
    ) -> Dict[str, Any]:
        """Run a ``herdr`` command and return a normalized dictionary payload."""
        effective_timeout_ms = (
            timeout_ms if timeout_ms is not None else self.config.default_timeout_ms
        )
        # Add 5s grace above Herdr's internal --timeout so Herdr can report clean JSON timeout errors first
        proc_timeout_sec = max(5.0, (effective_timeout_ms / 1000.0) + 5.0)
        cmd = self.build_base_argv(include_machine=include_machine) + list(args)

        try:
            proc = subprocess.run(
                cmd,
                env=self.build_env(),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=proc_timeout_sec,
            )
        except FileNotFoundError as exc:
            raise HerdrCliError(
                f"Cannot find herdr binary at '{self.config.herdr_bin}'. Install Herdr or set HERDR_BIN_PATH / --herdr-bin.",
                exit_code=127,
                code="herdr_binary_not_found",
                cmd=cmd,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise HerdrCliError(
                f"Herdr command timed out after {proc_timeout_sec:.1f}s: {' '.join(args)}",
                exit_code=124,
                code="timeout",
                cmd=cmd,
            ) from exc

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()

        if proc.returncode != 0:
            # Herdr server errors are emitted as JSON on stderr (or stdout) with exit code 1
            for raw in (stderr, stdout):
                if raw.startswith("{"):
                    try:
                        parsed_err = json.loads(raw)
                        err_obj = parsed_err.get("error", parsed_err)
                        if isinstance(err_obj, dict):
                            code = str(err_obj.get("code", "herdr_error"))
                            msg = str(err_obj.get("message", raw))
                            raise HerdrCliError(
                                msg,
                                exit_code=proc.returncode,
                                code=code,
                                details=err_obj,
                                cmd=cmd,
                            )
                    except json.JSONDecodeError:
                        pass
            msg = stderr or stdout or f"herdr exited with status {proc.returncode}"
            raise HerdrCliError(
                msg,
                exit_code=proc.returncode,
                code="cli_syntax_error" if proc.returncode == 2 else "herdr_cli_error",
                cmd=cmd,
            )

        if not expect_json:
            return {"ok": True, "text": proc.stdout or ""}

        if not stdout:
            return {"ok": True, "result": {}}

        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                if "ok" not in parsed:
                    parsed = {"ok": True, **parsed}
                return parsed
            return {"ok": True, "result": parsed}
        except json.JSONDecodeError:
            return {"ok": True, "text": stdout}
