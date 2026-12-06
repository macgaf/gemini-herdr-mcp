"""Safe, cancellable structured wrapper over the local ``herdr`` CLI."""

from __future__ import annotations

import contextvars
import json
import os
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Sequence

from .config import ServerConfig

ACTIVE_CANCEL_EVENT: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "active_cancel_event", default=None
)


class HerdrCliError(RuntimeError):
    """Raised when a ``herdr`` CLI command returns a non-zero exit code, is cancelled, or times out."""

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
    """Executes ``herdr`` CLI subcommands with host-resolved socket/config paths and cancellation."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config

    def build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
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
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Run a ``herdr`` command and return a normalized dictionary payload."""
        effective_cancel = cancel_event or ACTIVE_CANCEL_EVENT.get()
        if effective_cancel is not None and effective_cancel.is_set():
            raise HerdrCliError(
                f"Herdr command cancelled before start: {' '.join(args)}",
                exit_code=130,
                code="cancelled",
                cmd=args,
            )

        effective_timeout_ms = (
            timeout_ms if timeout_ms is not None else self.config.default_timeout_ms
        )
        proc_timeout_sec = max(3.0, (effective_timeout_ms / 1000.0) + 3.0)
        cmd = self.build_base_argv(include_machine=include_machine) + list(args)

        try:
            proc = subprocess.Popen(
                cmd,
                env=self.build_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError as exc:
            raise HerdrCliError(
                f"Cannot find herdr binary at '{self.config.herdr_bin}'. Install Herdr or set HERDR_BIN_PATH / --herdr-bin.",
                exit_code=127,
                code="herdr_binary_not_found",
                cmd=cmd,
            ) from exc

        if effective_cancel is None:
            try:
                out_raw, err_raw = proc.communicate(timeout=proc_timeout_sec)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                proc.communicate()
                raise HerdrCliError(
                    f"Herdr command timed out after {proc_timeout_sec:.1f}s: {' '.join(args)}",
                    exit_code=124,
                    code="timeout",
                    cmd=cmd,
                ) from exc
        else:
            deadline = time.monotonic() + proc_timeout_sec
            out_raw = ""
            err_raw = ""
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    proc.communicate()
                    raise HerdrCliError(
                        f"Herdr command timed out after {proc_timeout_sec:.1f}s: {' '.join(args)}",
                        exit_code=124,
                        code="timeout",
                        cmd=cmd,
                    )
                if effective_cancel.is_set():
                    proc.terminate()
                    try:
                        proc.communicate(timeout=0.3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                    raise HerdrCliError(
                        f"Herdr command cancelled by client: {' '.join(args)}",
                        exit_code=130,
                        code="cancelled",
                        cmd=cmd,
                    )
                try:
                    out_raw, err_raw = proc.communicate(timeout=min(0.15, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue

        stdout = (out_raw or "").strip()
        stderr = (err_raw or "").strip()

        if proc.returncode != 0:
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
            return {"ok": True, "text": out_raw or ""}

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
