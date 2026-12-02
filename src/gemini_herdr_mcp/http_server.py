"""Streamable HTTP transport handler for gemini-herdr-mcp."""

from __future__ import annotations

import base64
import html
import http.server
import json
import logging
import socketserver
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from .config import ServerConfig
from .mcp_protocol import McpDispatcher
from .oauth_provider import OAuthStateStore, is_allowed_redirect_uri

logger = logging.getLogger("gemini_herdr_mcp")


class ThreadingMcpHttpServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        handler_cls: type[http.server.BaseHTTPRequestHandler],
        *,
        config: ServerConfig,
        dispatcher: McpDispatcher,
        readonly_dispatcher: McpDispatcher,
        oauth_store: OAuthStateStore,
    ) -> None:
        super().__init__(server_address, handler_cls)
        self.config = config
        self.dispatcher = dispatcher
        self.readonly_dispatcher = readonly_dispatcher
        self.oauth_store = oauth_store


class GeminiMcpHttpHandler(http.server.BaseHTTPRequestHandler):
    """HTTP/1.1 handler for MCP Streamable HTTP + OAuth 2.1 endpoints."""

    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> ThreadingMcpHttpServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _base_url(self) -> str:
        if self.app.config.public_base_url:
            return self.app.config.public_base_url.rstrip("/")
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        host = (
            self.headers.get("X-Forwarded-Host")
            or self.headers.get("Host")
            or f"{self.app.config.host}:{self.app.config.port}"
        ).split(",")[0].strip()
        return f"{proto}://{host}"

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, body: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_empty(
        self, status: int, *, extra_headers: Optional[Dict[str, str]] = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _check_mcp_auth(self) -> bool:
        if self.app.config.no_auth:
            return True
        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.lower().startswith("bearer "):
            token = auth_hdr[7:].strip()
            if self.app.oauth_store.verify_bearer_token(token):
                return True
        base = self._base_url()
        www_auth = (
            f'Bearer realm="gemini-herdr-mcp", '
            f'resource_metadata="{base}/.well-known/oauth-protected-resource"'
        )
        self._send_json(
            401,
            {"error": "unauthorized", "error_description": "Bearer access token required."},
            extra_headers={"WWW-Authenticate": www_auth},
        )
        return False

    def do_OPTIONS(self) -> None:
        self._send_empty(
            204,
            extra_headers={
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
                "Access-Control-Expose-Headers": "Mcp-Session-Id, WWW-Authenticate",
            },
        )

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        base = self._base_url()

        if path == "/healthz":
            self._send_json(200, {"ok": True, "service": "gemini-herdr-mcp"})
            return

        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-protected-resource/mcp/readonly",
        ):
            suffix = "/mcp/readonly" if path.endswith("/readonly") else "/mcp"
            self._send_json(
                200,
                {
                    "resource": f"{base}{suffix}",
                    "authorization_servers": [base],
                    "bearer_methods_supported": ["header"],
                    "scopes_supported": ["herdr:control", "herdr:read"],
                },
            )
            return

        if path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
        ):
            self._send_json(
                200,
                {
                    "issuer": base,
                    "authorization_endpoint": f"{base}/oauth/authorize",
                    "token_endpoint": f"{base}/oauth/token",
                    "registration_endpoint": f"{base}/oauth/register",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "token_endpoint_auth_methods_supported": [
                        "none",
                        "client_secret_post",
                        "client_secret_basic",
                    ],
                    "code_challenge_methods_supported": ["S256"],
                    "scopes_supported": ["herdr:control", "herdr:read"],
                },
            )
            return

        if path == "/oauth/authorize":
            self._handle_authorize_get(
                urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            )
            return

        if path in ("/mcp", "/mcp/readonly"):
            if not self._check_mcp_auth():
                return
            self._send_empty(405, extra_headers={"Allow": "POST, DELETE, OPTIONS"})
            return

        self._send_json(404, {"error": "not_found", "path": path})

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path in ("/mcp", "/mcp/readonly"):
            if not self._check_mcp_auth():
                return
            self._send_empty(200)
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/oauth/register":
            self._handle_dcr_post()
            return

        if path == "/oauth/authorize":
            self._handle_authorize_post()
            return

        if path == "/oauth/token":
            self._handle_token_post()
            return

        if path in ("/mcp", "/mcp/readonly"):
            if not self._check_mcp_auth():
                return
            dispatcher = (
                self.app.readonly_dispatcher
                if path == "/mcp/readonly"
                else self.app.dispatcher
            )
            self._handle_mcp_post(dispatcher)
            return

        self._send_json(404, {"error": "not_found", "path": path})

    def _handle_dcr_post(self) -> None:
        raw = self._read_body()
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            self._send_json(400, {"error": "invalid_client_metadata", "error_description": str(exc)})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"error": "invalid_client_metadata"})
            return

        redirect_uris = body.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris:
            self._send_json(
                400,
                {
                    "error": "invalid_redirect_uri",
                    "error_description": "redirect_uris must be a non-empty array.",
                },
            )
            return

        for uri in redirect_uris:
            if not is_allowed_redirect_uri(str(uri)):
                self._send_json(
                    400,
                    {
                        "error": "invalid_redirect_uri",
                        "error_description": f"Redirect URI not permitted: {uri}",
                    },
                )
                return

        registered = self.app.oauth_store.register_client(body)
        self._send_json(201, registered)

    def _handle_authorize_get(self, qs: Dict[str, List[str]]) -> None:
        client_id = (qs.get("client_id") or [""])[0]
        redirect_uri = (qs.get("redirect_uri") or [""])[0]
        response_type = (qs.get("response_type") or ["code"])[0]
        state = (qs.get("state") or [""])[0]
        code_challenge = (qs.get("code_challenge") or [""])[0]
        code_challenge_method = (qs.get("code_challenge_method") or ["S256"])[0]
        scope = (qs.get("scope") or ["herdr:control"])[0]
        resource = (qs.get("resource") or [""])[0]

        if response_type != "code" or not client_id or not redirect_uri or not code_challenge:
            self._send_html(400, "<h3>Invalid OAuth 2.1 request parameters.</h3>")
            return

        created, err = self.app.oauth_store.create_pending_consent(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            resource=resource or None,
        )
        if err is not None or created is None:
            self._send_html(400, f"<h3>{html.escape(err or 'Rejected')}</h3>")
            return

        req_id, _pin = created
        self._send_html(200, self._render_device_pin_page(req_id=req_id, client_id=client_id, msg=""))

    def _handle_authorize_post(self) -> None:
        raw = self._read_body().decode("utf-8", errors="replace")
        form = urllib.parse.parse_qs(raw, keep_blank_values=True)
        req_id = (form.get("req_id") or [""])[0]
        client_id = (form.get("client_id") or ["client"])[0]
        decision = (form.get("decision") or ["deny"])[0]
        pin_code = (form.get("verification_code") or [""])[0]

        outcome, err = self.app.oauth_store.complete_pending_consent(
            req_id=req_id,
            verification_code=pin_code,
            approve=(decision == "approve"),
        )
        if err is not None or outcome is None:
            self._send_html(
                401,
                self._render_device_pin_page(req_id=req_id, client_id=client_id, msg=err or "Invalid code"),
            )
            return

        redirect_uri = outcome["redirect_uri"]
        extra: Dict[str, str] = {}
        if "code" in outcome:
            extra["code"] = outcome["code"]
        if "error" in outcome:
            extra["error"] = outcome["error"]
        if outcome.get("state"):
            extra["state"] = outcome["state"]

        location = self._append_query(redirect_uri, extra)
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    @staticmethod
    def _append_query(url: str, extra: Dict[str, str]) -> str:
        parts = urllib.parse.urlsplit(url)
        existing = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        for k, v in extra.items():
            if v != "":
                existing.append((k, v))
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(existing), parts.fragment)
        )

    def _handle_token_post(self) -> None:
        raw = self._read_body().decode("utf-8", errors="replace")
        ctype = self.headers.get("Content-Type", "").lower()
        if "application/json" in ctype:
            try:
                parsed = json.loads(raw) if raw else {}
            except Exception:
                self._send_json(400, {"error": "invalid_request"})
                return
            params = {str(k): str(v) for k, v in parsed.items() if v is not None}
        else:
            qs = urllib.parse.parse_qs(raw, keep_blank_values=True)
            params = {k: v[0] for k, v in qs.items() if v}

        basic_id: Optional[str] = None
        basic_secret: Optional[str] = None
        auth_hdr = self.headers.get("Authorization", "")
        if auth_hdr.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
                if ":" in decoded:
                    basic_id, basic_secret = decoded.split(":", 1)
                    basic_id = urllib.parse.unquote(basic_id)
                    basic_secret = urllib.parse.unquote(basic_secret)
            except Exception:
                pass

        grant_type = params.get("grant_type", "")
        client_id = basic_id or params.get("client_id")
        client_secret = basic_secret if basic_secret is not None else params.get("client_secret")

        if grant_type == "authorization_code":
            tokens, err = self.app.oauth_store.exchange_code(
                code=params.get("code", ""),
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=params.get("redirect_uri"),
                code_verifier=params.get("code_verifier", ""),
            )
        elif grant_type == "refresh_token":
            tokens, err = self.app.oauth_store.exchange_refresh_token(
                refresh_token=params.get("refresh_token", ""),
                client_id=client_id,
                client_secret=client_secret,
            )
        else:
            tokens, err = None, ("unsupported_grant_type", f"Unsupported grant_type: {grant_type}")

        if err is not None:
            code_name, desc = err
            status = 401 if code_name == "invalid_client" else 400
            self._send_json(status, {"error": code_name, "error_description": desc})
            return

        self._send_json(200, tokens)

    def _handle_mcp_post(self, dispatcher: McpDispatcher) -> None:
        raw = self._read_body()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_json(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                },
            )
            return

        session_id = self.headers.get("Mcp-Session-Id")
        if isinstance(payload, dict) and payload.get("method") == "initialize" and not session_id:
            session_id = self.app.oauth_store.create_mcp_session()

        extra_headers: Dict[str, str] = {}
        if session_id:
            extra_headers["Mcp-Session-Id"] = session_id

        response = dispatcher.handle_message(payload)
        if response is None:
            self._send_empty(202, extra_headers=extra_headers)
            return

        self._send_json(200, response, extra_headers=extra_headers)

    @staticmethod
    def _render_device_pin_page(*, req_id: str, client_id: str, msg: str) -> str:
        alert = f"<p style='color:#b91c1c;font-weight:600;'>{html.escape(msg)}</p>" if msg else ""
        return (
            "<!doctype html><meta charset='utf-8'><title>Herdr Local Pairing</title>"
            "<main style='max-width:420px;margin:48px auto;font-family:system-ui,sans-serif;padding:24px;border:1px solid #ddd;border-radius:12px;'>"
            "<h2>Pair Local Herdr MCP</h2>"
            f"<p>Client <code>{html.escape(client_id)}</code> requested local Herdr tool access. "
            "Enter the 6-digit pairing PIN printed in your Mac terminal:</p>"
            f"{alert}"
            "<form method='post' action='/oauth/authorize'>"
            f"<input type='hidden' name='req_id' value='{html.escape(req_id)}'>"
            f"<input type='hidden' name='client_id' value='{html.escape(client_id)}'>"
            "<input type='text' name='verification_code' autocomplete='off' placeholder='6-digit terminal PIN' "
            "style='width:100%;box-sizing:border-box;padding:10px;margin:8px 0 16px 0;font-size:16px;'>"
            "<button type='submit' name='decision' value='approve' style='padding:10px 16px;margin-right:8px;'>Approve</button>"
            "<button type='submit' name='decision' value='deny'>Cancel</button>"
            "</form></main>"
        )


def create_http_server(
    config: ServerConfig,
    dispatcher: McpDispatcher,
    readonly_dispatcher: McpDispatcher,
) -> ThreadingMcpHttpServer:
    if config.no_auth and config.host not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError(
            "Refusing to start with --no-auth on non-loopback address. Keep host=127.0.0.1 or enable OAuth 2.1."
        )
    oauth_store = OAuthStateStore(
        state_file=config.state_file,
        auth_secret=config.auth_secret,
        pre_client_id=config.oauth_client_id,
        pre_client_secret=config.oauth_client_secret,
    )
    return ThreadingMcpHttpServer(
        (config.host, config.port),
        GeminiMcpHttpHandler,
        config=config,
        dispatcher=dispatcher,
        readonly_dispatcher=readonly_dispatcher,
        oauth_store=oauth_store,
    )
