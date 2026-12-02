"""RFC 8414 / RFC 7591 / PKCE S256 state store for MCP Streamable HTTP."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("gemini_herdr_mcp")


def b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    if not code_verifier or not code_challenge:
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return hmac.compare_digest(b64url_nopad(digest), code_challenge)


def is_allowed_redirect_uri(
    uri: str, registered_uris: Optional[List[str]] = None
) -> bool:
    """Validate redirect URI per OAuth 2.1 / RFC 8252 (HTTPS or loopback HTTP, no fragments)."""
    if not uri:
        return False
    parsed = urllib.parse.urlsplit(uri)
    if parsed.fragment or not parsed.netloc:
        return False
    if registered_uris:
        return uri in registered_uris
    if parsed.scheme == "https":
        return True
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return True
    return False


class OAuthStateStore:
    """Thread-safe client registration, pairing code, and session state store."""

    def __init__(
        self,
        *,
        state_file: Optional[Path] = None,
        auth_secret: Optional[str] = None,
        pre_client_id: Optional[str] = None,
        pre_client_secret: Optional[str] = None,
    ) -> None:
        self._lock = threading.Lock()
        self.state_file = state_file
        self.clients: Dict[str, Dict[str, Any]] = {}
        self.pending_consents: Dict[str, Dict[str, Any]] = {}
        self.auth_codes: Dict[str, Dict[str, Any]] = {}
        self.access_tokens: Dict[str, Dict[str, Any]] = {}
        self.refresh_tokens: Dict[str, Dict[str, Any]] = {}
        self.sessions: Dict[str, float] = {}

        persisted = self._load_persisted()
        self.auth_secret: str = (
            auth_secret
            or persisted.get("auth_secret")
            or secrets.token_urlsafe(16)
        )
        self.default_client_id: str = (
            pre_client_id
            or persisted.get("default_client_id")
            or "herdr-mcp-local-client"
        )
        self.default_client_secret: str = (
            pre_client_secret
            or persisted.get("default_client_secret")
            or secrets.token_urlsafe(24)
        )
        self.clients.update(persisted.get("clients", {}))
        self.access_tokens.update(persisted.get("access_tokens", {}))
        self.refresh_tokens.update(persisted.get("refresh_tokens", {}))

        self.clients[self.default_client_id] = {
            "client_id": self.default_client_id,
            "client_secret": self.default_client_secret,
            "client_name": "Pre-Registered MCP Client",
            "redirect_uris": [],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
        }
        self._save_persisted()

    def _load_persisted(self) -> Dict[str, Any]:
        if not self.state_file or not self.state_file.exists():
            return {}
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Could not read state file %s: %s", self.state_file, exc)
            return {}

    def _save_persisted(self) -> None:
        if not self.state_file:
            return
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            now = time.time()
            active_access = {
                k: v for k, v in self.access_tokens.items() if v.get("expires_at", 0) > now
            }
            payload = {
                "auth_secret": self.auth_secret,
                "default_client_id": self.default_client_id,
                "default_client_secret": self.default_client_secret,
                "clients": self.clients,
                "access_tokens": active_access,
                "refresh_tokens": self.refresh_tokens,
            }
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.chmod(0o600)
            tmp.replace(self.state_file)
        except Exception as exc:
            logger.debug("Skipping state persistence (%s): %s", self.state_file, exc)

    def register_client(self, metadata: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            client_id = f"dcr_{secrets.token_urlsafe(12)}"
            auth_method = str(metadata.get("token_endpoint_auth_method") or "none")
            client_secret = (
                secrets.token_urlsafe(24)
                if auth_method in ("client_secret_post", "client_secret_basic")
                else None
            )
            redirect_uris = [str(u) for u in metadata.get("redirect_uris", []) if u]
            record: Dict[str, Any] = {
                "client_id": client_id,
                "client_id_issued_at": int(time.time()),
                "client_name": str(metadata.get("client_name") or "MCP Client"),
                "redirect_uris": redirect_uris,
                "grant_types": metadata.get("grant_types")
                or ["authorization_code", "refresh_token"],
                "response_types": metadata.get("response_types") or ["code"],
                "token_endpoint_auth_method": auth_method,
            }
            if client_secret:
                record["client_secret"] = client_secret
                record["client_secret_expires_at"] = 0
            self.clients[client_id] = record
            self._save_persisted()
            return record

    def create_pending_consent(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
        resource: Optional[str] = None,
    ) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
        with self._lock:
            self._prune_expired_locked()
            client = self.clients.get(client_id)
            registered_uris = client.get("redirect_uris") if client else None
            if not is_allowed_redirect_uri(redirect_uri, registered_uris or None):
                return None, f"Redirect URI '{redirect_uri}' is invalid or does not match registered URIs."

            if client is None:
                self.clients[client_id] = {
                    "client_id": client_id,
                    "client_name": "Dynamic MCP Client",
                    "redirect_uris": [redirect_uri],
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "token_endpoint_auth_method": "none",
                }
                self._save_persisted()

            req_id = secrets.token_urlsafe(18)
            pin = f"{secrets.randbelow(900000) + 100000}"
            self.pending_consents[req_id] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method or "S256",
                "scope": scope or "herdr:control",
                "resource": resource,
                "pin": pin,
                "expires_at": time.time() + 300.0,
            }
            sys.stderr.write(
                f"\n[gemini-herdr-mcp] Pairing request from client '{client_id}'.\n"
                f"[gemini-herdr-mcp] One-time terminal PIN: {pin}\n\n"
            )
            sys.stderr.flush()
            return (req_id, pin), None

    def complete_pending_consent(
        self, *, req_id: str, verification_code: str, approve: bool
    ) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
        with self._lock:
            self._prune_expired_locked()
            pending = self.pending_consents.get(req_id)
            if pending is None:
                return None, "Pairing request expired. Please retry from your MCP client."

            redirect_uri = pending["redirect_uri"]
            state = pending["state"]

            if not approve:
                self.pending_consents.pop(req_id, None)
                return {
                    "redirect_uri": redirect_uri,
                    "state": state,
                    "error": "access_denied",
                }, None

            cleaned = verification_code.strip()
            valid_pin = hmac.compare_digest(cleaned, pending["pin"]) or hmac.compare_digest(
                cleaned, self.auth_secret
            )
            if not valid_pin:
                return None, "PIN mismatch. Check the 6-digit PIN printed in your local terminal."

            self.pending_consents.pop(req_id, None)
            code = secrets.token_urlsafe(32)
            self.auth_codes[code] = {
                "client_id": pending["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": pending["code_challenge"],
                "code_challenge_method": pending["code_challenge_method"],
                "scope": pending["scope"],
                "resource": pending["resource"],
                "expires_at": time.time() + 300.0,
            }
            return {
                "redirect_uri": redirect_uri,
                "state": state,
                "code": code,
            }, None

    def exchange_code(
        self,
        *,
        code: str,
        client_id: Optional[str],
        client_secret: Optional[str],
        redirect_uri: Optional[str],
        code_verifier: str,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[str, str]]]:
        with self._lock:
            self._prune_expired_locked()
            record = self.auth_codes.pop(code, None)
            if record is None:
                return None, ("invalid_grant", "Authorization code is invalid, expired, or already used.")

            expected_client_id = record["client_id"]
            if client_id and client_id != expected_client_id:
                return None, ("invalid_client", "client_id does not match authorization code.")

            client = self.clients.get(expected_client_id, {})
            expected_secret = client.get("client_secret")
            auth_method = client.get("token_endpoint_auth_method", "none")
            if expected_secret and auth_method in ("client_secret_post", "client_secret_basic"):
                if client_secret is not None and not hmac.compare_digest(client_secret, expected_secret):
                    return None, ("invalid_client", "Invalid client_secret.")

            if redirect_uri and redirect_uri != record["redirect_uri"]:
                return None, ("invalid_grant", "redirect_uri mismatch.")

            if record["code_challenge_method"].upper() != "S256":
                return None, ("invalid_request", "Only PKCE S256 is supported.")
            if not verify_pkce_s256(code_verifier, record["code_challenge"]):
                return None, ("invalid_grant", "PKCE code_verifier verification failed.")

            tokens = self._issue_session_tokens_locked(
                client_id=expected_client_id,
                scope=record["scope"],
            )
            self._save_persisted()
            return tokens, None

    def exchange_refresh_token(
        self,
        *,
        refresh_token: str,
        client_id: Optional[str],
        client_secret: Optional[str],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[str, str]]]:
        with self._lock:
            self._prune_expired_locked()
            rt = self.refresh_tokens.pop(refresh_token, None)
            if rt is None:
                return None, ("invalid_grant", "Unknown or expired refresh_token.")

            expected_client_id = rt["client_id"]
            if client_id and client_id != expected_client_id:
                return None, ("invalid_client", "client_id mismatch for refresh_token.")

            client = self.clients.get(expected_client_id, {})
            expected_secret = client.get("client_secret")
            if expected_secret and client_secret is not None:
                if not hmac.compare_digest(client_secret, expected_secret):
                    return None, ("invalid_client", "Invalid client_secret.")

            tokens = self._issue_session_tokens_locked(
                client_id=expected_client_id,
                scope=rt.get("scope", "herdr:control"),
            )
            self._save_persisted()
            return tokens, None

    def verify_bearer_token(self, token: str) -> bool:
        if not token:
            return False
        with self._lock:
            if hmac.compare_digest(token, self.auth_secret):
                return True
            rec = self.access_tokens.get(token)
            if not rec:
                return False
            if rec.get("expires_at", 0) <= time.time():
                self.access_tokens.pop(token, None)
                return False
            return True

    def create_mcp_session(self) -> str:
        with self._lock:
            sid = secrets.token_hex(16)
            self.sessions[sid] = time.time()
            return sid

    def _issue_session_tokens_locked(self, *, client_id: str, scope: str) -> Dict[str, Any]:
        access_tok = secrets.token_urlsafe(32)
        refresh_tok = secrets.token_urlsafe(32)
        expires_in = 86400 * 30
        now = time.time()
        self.access_tokens[access_tok] = {
            "client_id": client_id,
            "scope": scope,
            "expires_at": now + expires_in,
        }
        self.refresh_tokens[refresh_tok] = {
            "client_id": client_id,
            "scope": scope,
            "created_at": now,
        }
        return {
            "access_token": access_tok,
            "token_type": "Bearer",
            "expires_in": expires_in,
            "refresh_token": refresh_tok,
            "scope": scope,
        }

    def _prune_expired_locked(self) -> None:
        now = time.time()
        for store in (self.pending_consents, self.auth_codes, self.access_tokens):
            for k in [k for k, v in store.items() if v.get("expires_at", 0) <= now]:
                store.pop(k, None)
