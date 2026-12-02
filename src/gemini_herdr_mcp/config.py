"""Runtime configuration and macOS host path auto-discovery for gemini-herdr-mcp."""

from __future__ import annotations

import dataclasses
import os
import pwd
import shutil
from pathlib import Path
from typing import Optional


def detect_real_user_home() -> Path:
    """Return the real macOS/POSIX user home directory even inside sandboxed GUI apps.

    Gemini for macOS sets HOME to an isolated container path (for example
    ``~/.gemini/users/user1``), which hides the host user's ``~/.config/herdr/herdr.sock``.
    ``pwd.getpwuid(os.getuid()).pw_dir`` reliably resolves the real account home directory.
    """
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir:
            return Path(pw_dir)
    except Exception:
        pass
    env_home = os.environ.get("HOME", "")
    if "/.gemini/users/" in env_home:
        prefix = env_home.split("/.gemini/users/", 1)[0]
        if prefix:
            return Path(prefix)
    return Path.home()


def discover_herdr_binary(explicit: Optional[str] = None) -> str:
    """Locate the ``herdr`` executable across minimal GUI PATH environments."""
    if explicit:
        return os.path.expanduser(explicit)

    env_bin = os.environ.get("HERDR_BIN_PATH", "").strip()
    if env_bin:
        return os.path.expanduser(env_bin)

    real_home = detect_real_user_home()
    candidates = [
        shutil.which("herdr"),
        "/opt/homebrew/bin/herdr",
        "/usr/local/bin/herdr",
        str(real_home / ".local" / "bin" / "herdr"),
        str(real_home / ".cargo" / "bin" / "herdr"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "herdr"


def discover_socket_path(
    explicit: Optional[str] = None,
    session: Optional[str] = None,
) -> Path:
    """Resolve the Herdr Unix domain socket path on the host machine."""
    if explicit:
        return Path(os.path.expanduser(explicit))

    env_sock = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    if env_sock:
        return Path(os.path.expanduser(env_sock))

    real_home = detect_real_user_home()
    config_dir = real_home / ".config" / "herdr"

    sess = (session or os.environ.get("HERDR_SESSION", "")).strip()
    if sess and sess != "default":
        session_candidates = [
            config_dir / "sessions" / sess / "herdr.sock",
            config_dir / f"herdr-{sess}.sock",
            config_dir / f"{sess}.sock",
        ]
        for cand in session_candidates:
            if cand.exists():
                return cand

    return config_dir / "herdr.sock"


def discover_config_path(explicit: Optional[str] = None) -> Path:
    """Resolve the host user's Herdr config.toml path."""
    if explicit:
        return Path(os.path.expanduser(explicit))
    env_cfg = os.environ.get("HERDR_CONFIG_PATH", "").strip()
    if env_cfg:
        return Path(os.path.expanduser(env_cfg))
    return detect_real_user_home() / ".config" / "herdr" / "config.toml"


@dataclasses.dataclass
class ServerConfig:
    """Configuration for gemini-herdr-mcp across stdio and Streamable HTTP transports."""

    herdr_bin: str = dataclasses.field(default_factory=discover_herdr_binary)
    socket_path: Path = dataclasses.field(default_factory=discover_socket_path)
    config_path: Path = dataclasses.field(default_factory=discover_config_path)
    session: Optional[str] = None
    machine: Optional[str] = None
    read_only: bool = False
    default_timeout_ms: int = 120_000
    log_level: str = "INFO"

    # HTTP / OAuth 2.1 settings (for Gemini Connected Apps / Custom Apps)
    transport: str = "stdio"  # "stdio" or "http"
    host: str = "127.0.0.1"
    port: int = 8765
    public_base_url: Optional[str] = None
    no_auth: bool = False
    auth_secret: Optional[str] = None
    oauth_client_id: Optional[str] = None
    oauth_client_secret: Optional[str] = None
    state_file: Optional[Path] = None

    @classmethod
    def from_env_and_args(
        cls,
        *,
        herdr_bin: Optional[str] = None,
        socket_path: Optional[str] = None,
        config_path: Optional[str] = None,
        session: Optional[str] = None,
        machine: Optional[str] = None,
        read_only: Optional[bool] = None,
        default_timeout_ms: Optional[int] = None,
        log_level: Optional[str] = None,
        transport: Optional[str] = None,
        host: Optional[str] = None,
        port: Optional[int] = None,
        public_base_url: Optional[str] = None,
        no_auth: Optional[bool] = None,
        auth_secret: Optional[str] = None,
        oauth_client_id: Optional[str] = None,
        oauth_client_secret: Optional[str] = None,
        state_file: Optional[str] = None,
    ) -> "ServerConfig":
        resolved_session = (
            session if session is not None else os.environ.get("HERDR_SESSION", "").strip() or None
        )
        resolved_machine = (
            machine
            if machine is not None
            else os.environ.get("HERDR_MCP_MACHINE", "").strip() or None
        )
        env_ro = os.environ.get("HERDR_MCP_READ_ONLY", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        env_no_auth = os.environ.get("HERDR_MCP_NO_AUTH", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        real_home = detect_real_user_home()
        default_state = real_home / ".config" / "gemini-herdr-mcp" / "oauth_state.json"

        return cls(
            herdr_bin=discover_herdr_binary(herdr_bin),
            socket_path=discover_socket_path(socket_path, session=resolved_session),
            config_path=discover_config_path(config_path),
            session=resolved_session,
            machine=resolved_machine,
            read_only=bool(read_only) if read_only is not None else env_ro,
            default_timeout_ms=int(
                default_timeout_ms
                or os.environ.get("HERDR_MCP_TIMEOUT_MS", "120000")
            ),
            log_level=(
                log_level
                or os.environ.get("HERDR_MCP_LOG_LEVEL", "INFO")
            ).upper(),
            transport=(
                transport
                or os.environ.get("HERDR_MCP_TRANSPORT", "stdio")
            ).lower(),
            host=host or os.environ.get("HERDR_MCP_HOST", "127.0.0.1"),
            port=int(port or os.environ.get("HERDR_MCP_PORT", "8765")),
            public_base_url=(
                public_base_url
                or os.environ.get("HERDR_MCP_PUBLIC_URL", "").strip()
                or None
            ),
            no_auth=bool(no_auth) if no_auth is not None else env_no_auth,
            auth_secret=(
                auth_secret
                or os.environ.get("HERDR_MCP_AUTH_SECRET", "").strip()
                or None
            ),
            oauth_client_id=(
                oauth_client_id
                or os.environ.get("HERDR_MCP_OAUTH_CLIENT_ID", "").strip()
                or None
            ),
            oauth_client_secret=(
                oauth_client_secret
                or os.environ.get("HERDR_MCP_OAUTH_CLIENT_SECRET", "").strip()
                or None
            ),
            state_file=Path(os.path.expanduser(state_file))
            if state_file
            else Path(
                os.path.expanduser(
                    os.environ.get("HERDR_MCP_STATE_FILE", str(default_state))
                )
            ),
        )
