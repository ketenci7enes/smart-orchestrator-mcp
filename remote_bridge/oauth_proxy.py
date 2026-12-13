#!/usr/bin/env python3
"""Stdlib-only OAuth 2.0 + Streamable-HTTP MCP reverse proxy for Gemini Web.

Exposes RFC 9728 / RFC 8414 discovery, RFC 7591 dynamic client registration,
PKCE S256 authorization code + non-rotating refresh token flow with owner-code
approval, and transparent streaming reverse proxy to a local MCP server.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import html
from http import HTTPStatus
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

logger = logging.getLogger("smart_orchestrator_oauth_proxy")

MAX_OAUTH_BODY_BYTES = 64 * 1024
MAX_MCP_BODY_BYTES = 16 * 1024 * 1024
AUTH_CODE_TTL_SECONDS = 600
CSRF_TTL_SECONDS = 900
DCR_RATE_LIMIT_MAX = 30
DCR_RATE_LIMIT_WINDOW_SECONDS = 3600
MAX_REGISTERED_CLIENTS = 200
STREAM_CHUNK_SIZE = 8192
UPSTREAM_CONNECT_TIMEOUT_SECONDS = 10.0

PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
HOST_HEADER_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

PROXY_STRIPPED_REQUEST_HEADERS = HOP_BY_HOP_HEADERS | frozenset(
    {
        "host",
        "authorization",
        "origin",
        "content-length",
    }
)

PROXY_STRIPPED_RESPONSE_HEADERS = HOP_BY_HOP_HEADERS | frozenset(
    {
        "content-length",
        "access-control-allow-origin",
        "access-control-allow-methods",
        "access-control-allow-headers",
        "access-control-expose-headers",
        "access-control-max-age",
    }
)

SUPPORTED_AUTH_METHODS = frozenset({"none", "client_secret_post", "client_secret_basic"})
SUPPORTED_GRANT_TYPES = frozenset({"authorization_code", "refresh_token"})
SUPPORTED_RESPONSE_TYPES = frozenset({"code"})
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _parse_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _parse_trusted_hosts(raw: str | None) -> frozenset[str]:
    if raw is None:
        raw = "oauth-redirect.googleusercontent.com,gemini.google.com"
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    if not code_verifier or not code_challenge:
        return False
    if not PKCE_VERIFIER_RE.fullmatch(code_verifier):
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, code_challenge)


def _validate_redirect_uri(uri: Any) -> str | None:
    if not isinstance(uri, str):
        return "redirect_uris entries must be strings"
    if not uri or len(uri) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in uri):
        return "redirect_uri contains invalid characters or length"
    parsed = urlsplit(uri)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        return f"Unsupported redirect_uri scheme: {parsed.scheme!r}"
    if parsed.fragment:
        return "redirect_uri must not contain a URL fragment"
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return "redirect_uri must include a hostname"
    if scheme == "http" and hostname not in LOOPBACK_HOSTS:
        return "Non-loopback redirect_uri must use https"
    return None


def _build_redirect_url(redirect_uri: str, params: dict[str, str]) -> str:
    parts = urlsplit(redirect_uri)
    existing = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in params]
    existing.extend(params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(existing), parts.fragment))


@dataclass(frozen=True)
class ProxyConfig:
    """Configuration loaded from environment variables."""

    proxy_host: str
    proxy_port: int
    upstream_host: str
    upstream_port: int
    public_base_url: str | None
    state_dir: Path
    access_ttl: int
    refresh_ttl: int
    trusted_redirect_hosts: frozenset[str]

    @classmethod
    def from_env(cls) -> ProxyConfig:
        proxy_host = (os.environ.get("PROXY_HOST") or "127.0.0.1").strip()
        proxy_port = _parse_int_env("PROXY_PORT", 8765)
        upstream_host = (os.environ.get("UPSTREAM_HOST") or "127.0.0.1").strip()
        upstream_port = _parse_int_env("UPSTREAM_PORT", 8766)
        raw_public = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
        public_base_url = raw_public or None
        raw_state_dir = os.environ.get("MCP_STATE_DIR") or "~/.config/smart-orchestrator-bridge"
        state_dir = Path(raw_state_dir).expanduser().resolve()
        access_ttl = _parse_int_env("MCP_ACCESS_TTL", 2592000)
        refresh_ttl = _parse_int_env("MCP_REFRESH_TTL", 0)
        trusted_redirect_hosts = _parse_trusted_hosts(os.environ.get("MCP_TRUSTED_REDIRECT_HOSTS"))
        return cls(
            proxy_host=proxy_host,
            proxy_port=proxy_port,
            upstream_host=upstream_host,
            upstream_port=upstream_port,
            public_base_url=public_base_url,
            state_dir=state_dir,
            access_ttl=access_ttl,
            refresh_ttl=refresh_ttl,
            trusted_redirect_hosts=trusted_redirect_hosts,
        )


class OAuthError(Exception):
    """Structured OAuth 2.0 HTTP error."""

    def __init__(self, status: HTTPStatus, error: str, description: str) -> None:
        super().__init__(description)
        self.status = status
        self.error = error
        self.description = description


class OAuthStateStore:
    """Thread-safe persistent store for owner_code, clients, codes, and tokens."""

    STATE_KEYS = ("clients", "codes", "access_tokens", "refresh_tokens", "approved_clients")

    def __init__(self, config: ProxyConfig) -> None:
        self._config = config
        self._lock = threading.Lock()
        self._state_dir = config.state_dir
        self._owner_code_path = self._state_dir / "owner_code"
        self._state_path = self._state_dir / "state.json"
        self._registration_timestamps: list[float] = []
        self._csrf_tokens: dict[str, dict[str, Any]] = {}

        self._ensure_state_dir()
        self.owner_code = self._load_or_create_owner_code()
        self._state = self._load_state()

    def _ensure_state_dir(self) -> None:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self._state_dir, 0o700)
        except OSError:
            pass

    def _atomic_write_text(self, path: Path, content: str) -> None:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(self._state_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, path)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _load_or_create_owner_code(self) -> str:
        if self._owner_code_path.exists():
            existing = self._owner_code_path.read_text(encoding="utf-8").strip()
            if existing:
                return existing
        code = secrets.token_urlsafe(24)
        self._atomic_write_text(self._owner_code_path, f"{code}\n")
        return code

    def _empty_state(self) -> dict[str, dict[str, Any]]:
        return {key: {} for key in self.STATE_KEYS}

    def _load_state(self) -> dict[str, dict[str, Any]]:
        if not self._state_path.exists():
            state = self._empty_state()
            self._atomic_write_text(self._state_path, json.dumps(state, indent=2) + "\n")
            return state
        raw = self._state_path.read_text(encoding="utf-8").strip()
        if not raw:
            state = self._empty_state()
            self._atomic_write_text(self._state_path, json.dumps(state, indent=2) + "\n")
            return state
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            raise ValueError(f"Corrupted state file {self._state_path}: expected JSON object")
        state = self._empty_state()
        for key in self.STATE_KEYS:
            value = loaded.get(key)
            if isinstance(value, dict):
                state[key] = value
        return state

    def _save_locked(self) -> None:
        payload = json.dumps(self._state, indent=2, sort_keys=True) + "\n"
        self._atomic_write_text(self._state_path, payload)

    def _prune_expired_locked(self, now: float) -> bool:
        changed = False
        for bucket in ("codes", "access_tokens", "refresh_tokens"):
            entries = self._state[bucket]
            expired_keys = [
                key
                for key, item in entries.items()
                if item.get("expires_at") is not None and now > float(item["expires_at"])
            ]
            for key in expired_keys:
                del entries[key]
                changed = True
        expired_csrf = [
            token for token, item in self._csrf_tokens.items() if now > float(item["expires_at"])
        ]
        for token in expired_csrf:
            del self._csrf_tokens[token]
        return changed

    def register_client(self, metadata: dict[str, Any]) -> dict[str, Any]:
        redirect_uris = metadata.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > 20:
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_redirect_uri",
                "redirect_uris must be a non-empty list of 1 to 20 URIs",
            )
        normalized_uris: list[str] = []
        for uri in redirect_uris:
            err = _validate_redirect_uri(uri)
            if err:
                raise OAuthError(HTTPStatus.BAD_REQUEST, "invalid_redirect_uri", err)
            if uri not in normalized_uris:
                normalized_uris.append(uri)

        auth_method = metadata.get("token_endpoint_auth_method", "client_secret_basic")
        if not isinstance(auth_method, str) or auth_method not in SUPPORTED_AUTH_METHODS:
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_client_metadata",
                "token_endpoint_auth_method must be one of none, client_secret_post, client_secret_basic",
            )

        grant_types = metadata.get("grant_types", ["authorization_code", "refresh_token"])
        if (
            not isinstance(grant_types, list)
            or not grant_types
            or any(not isinstance(g, str) or g not in SUPPORTED_GRANT_TYPES for g in grant_types)
        ):
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_client_metadata",
                "grant_types must be a non-empty subset of [authorization_code, refresh_token]",
            )
        grant_types = list(dict.fromkeys(grant_types))

        response_types = metadata.get("response_types", ["code"])
        if (
            not isinstance(response_types, list)
            or any(not isinstance(r, str) or r not in SUPPORTED_RESPONSE_TYPES for r in response_types)
        ):
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_client_metadata",
                "response_types must be a subset of [code]",
            )
        if "authorization_code" in grant_types and "code" not in response_types:
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_client_metadata",
                "response_types must include 'code' when authorization_code grant is enabled",
            )
        response_types = list(dict.fromkeys(response_types))

        client_name = metadata.get("client_name")
        if client_name is not None and not isinstance(client_name, str):
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_client_metadata",
                "client_name must be a string",
            )

        now = time.time()
        with self._lock:
            cutoff = now - DCR_RATE_LIMIT_WINDOW_SECONDS
            self._registration_timestamps = [ts for ts in self._registration_timestamps if ts > cutoff]
            if len(self._registration_timestamps) >= DCR_RATE_LIMIT_MAX:
                raise OAuthError(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    "too_many_requests",
                    "Dynamic client registration rate limit exceeded (30 per hour)",
                )
            if len(self._state["clients"]) >= MAX_REGISTERED_CLIENTS:
                raise OAuthError(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    "too_many_clients",
                    f"Maximum registered clients limit ({MAX_REGISTERED_CLIENTS}) reached",
                )

            client_id = f"mcp_{secrets.token_urlsafe(18)}"
            client_secret: str | None = None
            secret_hash: str | None = None
            if auth_method != "none":
                client_secret = secrets.token_urlsafe(32)
                secret_hash = _hash_secret(client_secret)

            issued_at = int(now)
            record: dict[str, Any] = {
                "client_id": client_id,
                "client_secret_hash": secret_hash,
                "redirect_uris": normalized_uris,
                "grant_types": grant_types,
                "response_types": response_types,
                "token_endpoint_auth_method": auth_method,
                "client_id_issued_at": issued_at,
            }
            if client_name:
                record["client_name"] = client_name[:120]

            self._state["clients"][client_id] = record
            self._registration_timestamps.append(now)
            self._save_locked()

        response_body: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": issued_at,
            "redirect_uris": normalized_uris,
            "grant_types": grant_types,
            "response_types": response_types,
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret is not None:
            response_body["client_secret"] = client_secret
            response_body["client_secret_expires_at"] = 0
        if client_name:
            response_body["client_name"] = client_name[:120]
        return response_body

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            client = self._state["clients"].get(client_id)
            return dict(client) if client is not None else None

    def can_quick_approve(self, client_id: str, redirect_uri: str) -> bool:
        redirect_host = (urlsplit(redirect_uri).hostname or "").lower()
        if redirect_host not in self._config.trusted_redirect_hosts:
            return False
        with self._lock:
            return client_id in self._state["approved_clients"]

    def create_csrf_session(self, auth_params: dict[str, Any]) -> str:
        now = time.time()
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_expired_locked(now)
            if len(self._csrf_tokens) >= 1000:
                oldest = next(iter(self._csrf_tokens))
                del self._csrf_tokens[oldest]
            self._csrf_tokens[token] = {
                **auth_params,
                "expires_at": now + CSRF_TTL_SECONDS,
            }
        return token

    def consume_csrf_session(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.time()
        with self._lock:
            self._prune_expired_locked(now)
            entry = self._csrf_tokens.pop(token, None)
            if entry is None or now > float(entry["expires_at"]):
                return None
            return dict(entry)

    def verify_owner_code(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.encode("utf-8"), self.owner_code.encode("utf-8"))

    def approve_and_issue_code(
        self,
        client_id: str,
        redirect_uri: str,
        scope: str,
        code_challenge: str | None,
        code_challenge_method: str | None,
    ) -> str:
        now = time.time()
        code = secrets.token_urlsafe(32)
        redirect_host = (urlsplit(redirect_uri).hostname or "").lower()
        with self._lock:
            self._prune_expired_locked(now)
            approved = self._state["approved_clients"].get(client_id)
            hosts = set(approved.get("redirect_hosts", [])) if isinstance(approved, dict) else set()
            if redirect_host:
                hosts.add(redirect_host)
            self._state["approved_clients"][client_id] = {
                "approved_at": int(now),
                "redirect_hosts": sorted(hosts),
            }
            self._state["codes"][code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scope,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "created_at": int(now),
                "expires_at": now + AUTH_CODE_TTL_SECONDS,
            }
            self._save_locked()
        return code

    def _authenticate_client_locked(
        self,
        client_id: str,
        client_secret: str | None,
    ) -> dict[str, Any]:
        client = self._state["clients"].get(client_id)
        if client is None:
            raise OAuthError(HTTPStatus.UNAUTHORIZED, "invalid_client", "Unknown client_id")
        auth_method = client.get("token_endpoint_auth_method", "client_secret_basic")
        if auth_method == "none":
            if client_secret:
                raise OAuthError(
                    HTTPStatus.UNAUTHORIZED,
                    "invalid_client",
                    "Public client must not provide client_secret",
                )
            return client
        stored_hash = client.get("client_secret_hash")
        if not client_secret or not stored_hash:
            raise OAuthError(HTTPStatus.UNAUTHORIZED, "invalid_client", "Missing client_secret")
        if not hmac.compare_digest(_hash_secret(client_secret), stored_hash):
            raise OAuthError(HTTPStatus.UNAUTHORIZED, "invalid_client", "Invalid client credentials")
        return client

    def _issue_token_pair_locked(
        self,
        client: dict[str, Any],
        scope: str,
        now: float,
        existing_refresh_token: str | None = None,
    ) -> dict[str, Any]:
        access_token = secrets.token_urlsafe(32)
        access_expires_at = (now + self._config.access_ttl) if self._config.access_ttl > 0 else None
        self._state["access_tokens"][access_token] = {
            "client_id": client["client_id"],
            "scope": scope,
            "created_at": int(now),
            "expires_at": access_expires_at,
        }

        refresh_token = existing_refresh_token
        if refresh_token is None and "refresh_token" in client.get("grant_types", []):
            refresh_token = secrets.token_urlsafe(32)
            refresh_expires_at = (
                (now + self._config.refresh_ttl) if self._config.refresh_ttl > 0 else None
            )
            self._state["refresh_tokens"][refresh_token] = {
                "client_id": client["client_id"],
                "scope": scope,
                "created_at": int(now),
                "expires_at": refresh_expires_at,
            }

        payload: dict[str, Any] = {
            "access_token": access_token,
            "token_type": "Bearer",
        }
        if self._config.access_ttl > 0:
            payload["expires_in"] = self._config.access_ttl
        if refresh_token is not None:
            payload["refresh_token"] = refresh_token
        if scope:
            payload["scope"] = scope
        return payload

    def exchange_authorization_code(
        self,
        client_id: str,
        client_secret: str | None,
        code: str,
        redirect_uri: str | None,
        code_verifier: str | None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            changed = self._prune_expired_locked(now)
            client = self._authenticate_client_locked(client_id, client_secret)
            if "authorization_code" not in client.get("grant_types", []):
                if changed:
                    self._save_locked()
                raise OAuthError(
                    HTTPStatus.BAD_REQUEST,
                    "unauthorized_client",
                    "Client is not authorized for authorization_code grant",
                )

            code_record = self._state["codes"].pop(code, None)
            if code_record is None:
                if changed:
                    self._save_locked()
                raise OAuthError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_grant",
                    "Invalid or already used authorization code",
                )
            changed = True

            if now > float(code_record["expires_at"]):
                self._save_locked()
                raise OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "Authorization code expired")

            if code_record["client_id"] != client_id:
                self._save_locked()
                raise OAuthError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_grant",
                    "Authorization code was not issued to this client",
                )

            if not redirect_uri or code_record["redirect_uri"] != redirect_uri:
                self._save_locked()
                raise OAuthError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_grant",
                    "redirect_uri does not match authorization request",
                )

            requires_pkce = bool(code_record.get("code_challenge")) or (
                client.get("token_endpoint_auth_method") == "none"
            )
            if requires_pkce:
                if code_record.get("code_challenge_method") != "S256" or not code_record.get(
                    "code_challenge"
                ):
                    self._save_locked()
                    raise OAuthError(
                        HTTPStatus.BAD_REQUEST,
                        "invalid_grant",
                        "Missing S256 code_challenge on authorization code",
                    )
                if not code_verifier or not _verify_pkce_s256(
                    code_verifier, code_record["code_challenge"]
                ):
                    self._save_locked()
                    raise OAuthError(
                        HTTPStatus.BAD_REQUEST,
                        "invalid_grant",
                        "PKCE code_verifier verification failed",
                    )

            token_payload = self._issue_token_pair_locked(
                client=client,
                scope=code_record.get("scope", ""),
                now=now,
            )
            self._save_locked()
            return token_payload

    def exchange_refresh_token(
        self,
        client_id: str,
        client_secret: str | None,
        refresh_token: str,
        requested_scope: str | None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            changed = self._prune_expired_locked(now)
            client = self._authenticate_client_locked(client_id, client_secret)
            if "refresh_token" not in client.get("grant_types", []):
                if changed:
                    self._save_locked()
                raise OAuthError(
                    HTTPStatus.BAD_REQUEST,
                    "unauthorized_client",
                    "Client is not authorized for refresh_token grant",
                )

            record = self._state["refresh_tokens"].get(refresh_token)
            if record is None:
                if changed:
                    self._save_locked()
                raise OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "Invalid refresh_token")

            expires_at = record.get("expires_at")
            if expires_at is not None and now > float(expires_at):
                del self._state["refresh_tokens"][refresh_token]
                self._save_locked()
                raise OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "refresh_token expired")

            if record["client_id"] != client_id:
                if changed:
                    self._save_locked()
                raise OAuthError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_grant",
                    "refresh_token was not issued to this client",
                )

            granted_scope = record.get("scope", "")
            if requested_scope is not None and requested_scope.strip():
                req_set = set(requested_scope.split())
                granted_set = set(granted_scope.split())
                if granted_set and not req_set.issubset(granted_set):
                    if changed:
                        self._save_locked()
                    raise OAuthError(
                        HTTPStatus.BAD_REQUEST,
                        "invalid_scope",
                        "Requested scope exceeds originally granted scope",
                    )
                effective_scope = requested_scope.strip()
            else:
                effective_scope = granted_scope

            token_payload = self._issue_token_pair_locked(
                client=client,
                scope=effective_scope,
                now=now,
                existing_refresh_token=refresh_token,
            )
            self._save_locked()
            return token_payload

    def validate_access_token(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.time()
        with self._lock:
            record = self._state["access_tokens"].get(token)
            if record is None:
                return None
            expires_at = record.get("expires_at")
            if expires_at is not None and now > float(expires_at):
                del self._state["access_tokens"][token]
                self._save_locked()
                return None
            return dict(record)


class OAuthProxyServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying proxy config and shared OAuth state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        config: ProxyConfig,
        state_store: OAuthStateStore,
    ) -> None:
        self.config = config
        self.state_store = state_store
        super().__init__(server_address, request_handler_class)


class OAuthProxyHandler(BaseHTTPRequestHandler):
    """HTTP/1.1 handler for OAuth endpoints and streaming MCP reverse proxy."""

    protocol_version = "HTTP/1.1"
    server: OAuthProxyServer

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    def _public_base_url(self) -> str:
        if self.server.config.public_base_url:
            return self.server.config.public_base_url
        raw_proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        proto = raw_proto if raw_proto in ("http", "https") else "http"
        raw_host = (self.headers.get("Host") or "").strip()
        if not raw_host or not HOST_HEADER_RE.fullmatch(raw_host):
            raw_host = f"{self.server.config.proxy_host}:{self.server.config.proxy_port}"
        return f"{proto}://{raw_host}"

    def _cors_headers(self) -> list[tuple[str, str]]:
        return [
            ("Access-Control-Allow-Origin", "*"),
            ("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS"),
            (
                "Access-Control-Allow-Headers",
                "Authorization, Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version, Last-Event-ID",
            ),
            ("Access-Control-Expose-Headers", "Mcp-Session-Id"),
        ]

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        extra_headers: list[tuple[str, str]] | None = None,
        include_cors: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if include_cors:
            for key, value in self._cors_headers():
                self.send_header(key, value)
        if extra_headers:
            for key, value in extra_headers:
                self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.wfile.flush()

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: list[tuple[str, str]] | None = None,
        include_cors: bool = False,
    ) -> None:
        encoded = json.dumps(payload, indent=2).encode("utf-8")
        self._send_bytes(
            status=status,
            content_type="application/json; charset=utf-8",
            body=encoded,
            extra_headers=extra_headers,
            include_cors=include_cors,
        )

    def _send_html(self, status: int, document: str) -> None:
        self._send_bytes(
            status=status,
            content_type="text/html; charset=utf-8",
            body=document.encode("utf-8"),
            extra_headers=[
                (
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
                ),
                ("X-Frame-Options", "DENY"),
                ("X-Content-Type-Options", "nosniff"),
                ("Referrer-Policy", "no-referrer"),
            ],
        )

    def _send_redirect(self, location: str) -> None:
        self.send_response(HTTPStatus.FOUND)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.flush()

    def _send_oauth_error(
        self,
        err: OAuthError,
        extra_headers: list[tuple[str, str]] | None = None,
        include_cors: bool = True,
    ) -> None:
        self._send_json(
            status=int(err.status),
            payload={"error": err.error, "error_description": err.description},
            extra_headers=extra_headers,
            include_cors=include_cors,
        )

    def _read_request_body(self, max_bytes: int) -> bytes:
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            return self._read_chunked_body(max_bytes)

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            content_length = int(raw_length.strip())
        except ValueError as exc:
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "Invalid Content-Length header",
            ) from exc
        if content_length < 0:
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "Negative Content-Length header",
            )
        if content_length > max_bytes:
            raise OAuthError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "invalid_request",
                f"Request body exceeds maximum size ({max_bytes} bytes)",
            )
        if content_length == 0:
            return b""
        body = self.rfile.read(content_length)
        if len(body) != content_length:
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "Incomplete request body",
            )
        return body

    def _read_chunked_body(self, max_bytes: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = self.rfile.readline(1024)
            if not size_line:
                raise OAuthError(HTTPStatus.BAD_REQUEST, "invalid_request", "Truncated chunked body")
            size_token = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_token, 16)
            except ValueError as exc:
                raise OAuthError(
                    HTTPStatus.BAD_REQUEST, "invalid_request", "Malformed chunk size"
                ) from exc
            if chunk_size < 0:
                raise OAuthError(HTTPStatus.BAD_REQUEST, "invalid_request", "Negative chunk size")
            if chunk_size == 0:
                while True:
                    trailer = self.rfile.readline(4096)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            total += chunk_size
            if total > max_bytes:
                raise OAuthError(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    "invalid_request",
                    f"Request body exceeds maximum size ({max_bytes} bytes)",
                )
            data = self.rfile.read(chunk_size)
            if len(data) != chunk_size:
                raise OAuthError(HTTPStatus.BAD_REQUEST, "invalid_request", "Truncated chunk data")
            chunks.append(data)
            crlf = self.rfile.read(2)
            if crlf != b"\r\n":
                raise OAuthError(HTTPStatus.BAD_REQUEST, "invalid_request", "Malformed chunk terminator")
        return b"".join(chunks)

    def do_OPTIONS(self) -> None:
        path = urlsplit(self.path).path
        if self._is_mcp_path(path) or path.startswith("/oauth/") or path.startswith("/.well-known/"):
            self.send_response(HTTPStatus.NO_CONTENT)
            for key, value in self._cors_headers():
                self.send_header(key, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.wfile.flush()
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path

        if path == "/healthz":
            self._handle_healthz()
            return
        if path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            self._handle_protected_resource_metadata()
            return
        if path == "/.well-known/oauth-authorization-server":
            self._handle_authorization_server_metadata()
            return
        if path == "/oauth/authorize":
            self._handle_authorize_get(parsed.query)
            return
        if self._is_mcp_path(path):
            self._handle_mcp_proxy("GET")
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/oauth/register":
            self._handle_register()
            return
        if path == "/oauth/authorize":
            self._handle_authorize_post()
            return
        if path == "/oauth/token":
            self._handle_token()
            return
        if self._is_mcp_path(path):
            self._handle_mcp_proxy("POST")
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    def do_DELETE(self) -> None:
        path = urlsplit(self.path).path
        if self._is_mcp_path(path):
            self._handle_mcp_proxy("DELETE")
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    @staticmethod
    def _is_mcp_path(path: str) -> bool:
        return path == "/mcp" or path.startswith("/mcp/")

    def _handle_healthz(self) -> None:
        cfg = self.server.config
        self._send_json(
            HTTPStatus.OK,
            {
                "status": "ok",
                "upstream": f"{cfg.upstream_host}:{cfg.upstream_port}",
                "mode": "gemini-web-oauth-proxy",
            },
        )

    def _handle_protected_resource_metadata(self) -> None:
        base = self._public_base_url()
        self._send_json(
            HTTPStatus.OK,
            {
                "resource": f"{base}/mcp",
                "authorization_servers": [base],
                "bearer_methods_supported": ["header"],
            },
            include_cors=True,
        )

    def _handle_authorization_server_metadata(self) -> None:
        base = self._public_base_url()
        self._send_json(
            HTTPStatus.OK,
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": [
                    "none",
                    "client_secret_post",
                    "client_secret_basic",
                ],
            },
            include_cors=True,
        )

    def _handle_register(self) -> None:
        try:
            body = self._read_request_body(MAX_OAUTH_BODY_BYTES)
            payload = json.loads(body.decode("utf-8"))
        except OAuthError as err:
            self._send_oauth_error(err)
            return
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_oauth_error(
                OAuthError(HTTPStatus.BAD_REQUEST, "invalid_client_metadata", "Invalid JSON body")
            )
            return

        if not isinstance(payload, dict):
            self._send_oauth_error(
                OAuthError(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_client_metadata",
                    "Registration body must be a JSON object",
                )
            )
            return

        try:
            registered = self.server.state_store.register_client(payload)
        except OAuthError as err:
            extra = [("Retry-After", "3600")] if err.status == HTTPStatus.TOO_MANY_REQUESTS else None
            self._send_oauth_error(err, extra_headers=extra)
            return

        self._send_json(HTTPStatus.CREATED, registered, include_cors=True)

    def _validate_authorize_request(
        self,
        params: dict[str, list[str]],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
        """Validate /oauth/authorize parameters.

        Returns (parsed_params, redirect_error, fatal_html_error).
        Fatal HTML errors are shown directly when client_id or redirect_uri cannot be trusted.
        """

        def first(name: str) -> str | None:
            values = params.get(name)
            return values[0] if values else None

        client_id = (first("client_id") or "").strip()
        if not client_id:
            return None, None, "Missing required parameter: client_id."

        client = self.server.state_store.get_client(client_id)
        if client is None:
            return None, None, f"Unknown client_id: {client_id}."

        redirect_uri = first("redirect_uri")
        registered_uris: list[str] = client.get("redirect_uris", [])
        if redirect_uri is None:
            if len(registered_uris) == 1:
                redirect_uri = registered_uris[0]
            else:
                return None, None, "Missing required parameter: redirect_uri."
        elif redirect_uri not in registered_uris:
            return None, None, "redirect_uri is not registered for this client."

        state = first("state")
        response_type = first("response_type")
        if response_type != "code":
            return (
                None,
                {
                    "redirect_uri": redirect_uri,
                    "error": "unsupported_response_type",
                    "error_description": "Only response_type=code is supported",
                    "state": state,
                },
                None,
            )

        scope = (first("scope") or "").strip()
        code_challenge = (first("code_challenge") or "").strip() or None
        code_challenge_method = (first("code_challenge_method") or "").strip() or None

        if code_challenge is not None and code_challenge_method != "S256":
            return (
                None,
                {
                    "redirect_uri": redirect_uri,
                    "error": "invalid_request",
                    "error_description": "Only code_challenge_method=S256 is supported",
                    "state": state,
                },
                None,
            )

        if client.get("token_endpoint_auth_method") == "none" and not code_challenge:
            return (
                None,
                {
                    "redirect_uri": redirect_uri,
                    "error": "invalid_request",
                    "error_description": "PKCE code_challenge (S256) is required for public clients",
                    "state": state,
                },
                None,
            )

        return (
            {
                "client": client,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scope,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
            },
            None,
            None,
        )

    def _render_error_page(self, title: str, message: str) -> str:
        safe_title = html.escape(title, quote=True)
        safe_msg = html.escape(message, quote=True)
        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_title}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
           background: #0f172a; color: #e2e8f0; margin: 0; padding: 32px 16px; }}
    .card {{ max-width: 540px; margin: 40px auto; background: #1e293b; border: 1px solid #334155;
             border-radius: 12px; padding: 28px; box-shadow: 0 12px 32px rgba(0,0,0,0.35); }}
    h1 {{ margin: 0 0 12px; font-size: 20px; color: #f87171; }}
    p {{ margin: 0; line-height: 1.55; color: #cbd5e1; }}
  </style>
</head>
<body>
  <main class="card">
    <h1>{safe_title}</h1>
    <p>{safe_msg}</p>
  </main>
</body>
</html>"""

    def _render_approval_page(
        self,
        auth_req: dict[str, Any],
        csrf_token: str,
        can_quick_approve: bool,
        error_message: str | None = None,
    ) -> str:
        client = auth_req["client"]
        client_id = auth_req["client_id"]
        client_name = client.get("client_name") or ""
        redirect_uri = auth_req["redirect_uri"]
        redirect_host = (urlsplit(redirect_uri).hostname or "").lower()
        scope_display = auth_req["scope"] or "(default)"
        state_val = auth_req["state"]
        code_challenge = auth_req["code_challenge"] or ""
        code_challenge_method = auth_req["code_challenge_method"] or ""

        safe_client_id = html.escape(client_id, quote=True)
        safe_client_name = html.escape(client_name, quote=True)
        safe_redirect_uri = html.escape(redirect_uri, quote=True)
        safe_redirect_host = html.escape(redirect_host, quote=True)
        safe_scope = html.escape(scope_display, quote=True)
        safe_csrf = html.escape(csrf_token, quote=True)
        safe_state_attr = html.escape(state_val, quote=True) if state_val is not None else ""
        safe_challenge = html.escape(code_challenge, quote=True)
        safe_challenge_method = html.escape(code_challenge_method, quote=True)

        error_block = ""
        if error_message:
            error_block = (
                f'<div class="alert error" role="alert">'
                f"{html.escape(error_message, quote=True)}</div>"
            )

        client_name_row = (
            f"<dt>Client Name</dt><dd>{safe_client_name}</dd>" if client_name else ""
        )
        trusted_badge = (
            '<span class="badge trusted">Trusted host</span>'
            if redirect_host in self.server.config.trusted_redirect_hosts
            else '<span class="badge">Untrusted host</span>'
        )

        if can_quick_approve:
            auth_section = f"""
            <div class="alert info">
              Previously approved client redirecting to trusted host
              <strong>{safe_redirect_host}</strong>. One-click approval enabled.
            </div>
            <div class="actions">
              <button type="submit" name="decision" value="approve" class="btn primary">
                Approve Access
              </button>
              <button type="submit" name="decision" value="deny" class="btn secondary">
                Deny
              </button>
            </div>"""
        else:
            auth_section = """
            <div class="field">
              <label for="owner_code">Owner Code</label>
              <input id="owner_code" name="owner_code" type="password"
                     placeholder="Paste owner code from bridge state dir"
                     autocomplete="off" required autofocus>
            </div>
            <div class="actions">
              <button type="submit" name="decision" value="approve" class="btn primary">
                Approve Access
              </button>
              <button type="submit" name="decision" value="deny" class="btn secondary" formnovalidate>
                Deny
              </button>
            </div>"""

        state_hidden = (
            f'<input type="hidden" name="state" value="{safe_state_attr}">'
            if state_val is not None
            else ""
        )

        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Authorize Smart Orchestrator MCP</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
           background: #0f172a; color: #e2e8f0; margin: 0; padding: 32px 16px; }}
    .card {{ max-width: 580px; margin: 24px auto; background: #1e293b; border: 1px solid #334155;
             border-radius: 14px; padding: 28px; box-shadow: 0 16px 40px rgba(0,0,0,0.4); }}
    h1 {{ margin: 0 0 8px; font-size: 21px; color: #f8fafc; }}
    .subtitle {{ margin: 0 0 20px; font-size: 14px; color: #94a3b8; }}
    dl {{ display: grid; grid-template-columns: 120px 1fr; gap: 10px 14px; margin: 0 0 22px;
          background: #0f172a; border: 1px solid #334155; border-radius: 10px; padding: 16px; }}
    dt {{ font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; color: #94a3b8;
          align-self: start; padding-top: 2px; }}
    dd {{ margin: 0; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
          font-size: 13px; color: #f1f5f9; word-break: break-all; }}
    .badge {{ display: inline-block; margin-left: 8px; padding: 2px 8px; border-radius: 999px;
              font-family: sans-serif; font-size: 11px; font-weight: 600;
              background: #334155; color: #cbd5e1; }}
    .badge.trusted {{ background: #064e3b; color: #6ee7b7; }}
    .alert {{ border-radius: 8px; padding: 12px 14px; margin-bottom: 16px; font-size: 13px;
              line-height: 1.45; }}
    .alert.info {{ background: #0c4a6e; border: 1px solid #0284c7; color: #e0f2fe; }}
    .alert.error {{ background: #7f1d1d; border: 1px solid #ef4444; color: #fee2e2; }}
    .field {{ margin-bottom: 18px; }}
    label {{ display: block; font-size: 13px; font-weight: 600; margin-bottom: 6px; color: #cbd5e1; }}
    input[type="password"] {{ width: 100%; box-sizing: border-box; padding: 11px 12px;
                              border-radius: 8px; border: 1px solid #475569; background: #0f172a;
                              color: #f8fafc; font-size: 14px; }}
    input[type="password"]:focus {{ outline: 2px solid #38bdf8; border-color: #38bdf8; }}
    .actions {{ display: flex; gap: 12px; }}
    .btn {{ flex: 1; padding: 11px 16px; border-radius: 8px; border: none; font-size: 14px;
            font-weight: 600; cursor: pointer; }}
    .btn.primary {{ background: #2563eb; color: #ffffff; }}
    .btn.primary:hover {{ background: #1d4ed8; }}
    .btn.secondary {{ background: #334155; color: #e2e8f0; }}
    .btn.secondary:hover {{ background: #475569; }}
  </style>
</head>
<body>
  <main class="card">
    <h1>Authorize MCP Access</h1>
    <p class="subtitle">Review the OAuth client details before granting access to Smart Orchestrator.</p>
    {error_block}
    <dl>
      {client_name_row}
      <dt>Client ID</dt><dd>{safe_client_id}</dd>
      <dt>Redirect URI</dt><dd>{safe_redirect_uri} {trusted_badge}</dd>
      <dt>Scope</dt><dd>{safe_scope}</dd>
    </dl>
    <form method="POST" action="/oauth/authorize">
      <input type="hidden" name="csrf_token" value="{safe_csrf}">
      <input type="hidden" name="client_id" value="{safe_client_id}">
      <input type="hidden" name="redirect_uri" value="{safe_redirect_uri}">
      <input type="hidden" name="scope" value="{html.escape(auth_req['scope'], quote=True)}">
      {state_hidden}
      <input type="hidden" name="code_challenge" value="{safe_challenge}">
      <input type="hidden" name="code_challenge_method" value="{safe_challenge_method}">
      {auth_section}
    </form>
  </main>
</body>
</html>"""

    def _handle_authorize_get(self, query: str) -> None:
        params = parse_qs(query, keep_blank_values=True)
        auth_req, redirect_err, fatal_err = self._validate_authorize_request(params)
        if fatal_err:
            self._send_html(
                HTTPStatus.BAD_REQUEST,
                self._render_error_page("Invalid Authorization Request", fatal_err),
            )
            return
        if redirect_err:
            err_params = {
                "error": redirect_err["error"],
                "error_description": redirect_err["error_description"],
            }
            if redirect_err["state"] is not None:
                err_params["state"] = redirect_err["state"]
            self._send_redirect(_build_redirect_url(redirect_err["redirect_uri"], err_params))
            return

        assert auth_req is not None
        csrf_token = self.server.state_store.create_csrf_session(
            {
                "client_id": auth_req["client_id"],
                "redirect_uri": auth_req["redirect_uri"],
                "scope": auth_req["scope"],
                "state": auth_req["state"],
                "code_challenge": auth_req["code_challenge"],
                "code_challenge_method": auth_req["code_challenge_method"],
            }
        )
        can_quick = self.server.state_store.can_quick_approve(
            auth_req["client_id"], auth_req["redirect_uri"]
        )
        self._send_html(
            HTTPStatus.OK,
            self._render_approval_page(auth_req, csrf_token, can_quick),
        )

    def _handle_authorize_post(self) -> None:
        try:
            body = self._read_request_body(MAX_OAUTH_BODY_BYTES)
            form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
        except OAuthError as err:
            self._send_html(
                int(err.status),
                self._render_error_page("Authorization Error", err.description),
            )
            return
        except UnicodeDecodeError:
            self._send_html(
                HTTPStatus.BAD_REQUEST,
                self._render_error_page("Invalid Request", "Form body must be valid UTF-8."),
            )
            return

        def first(name: str) -> str:
            values = form.get(name)
            return values[0] if values else ""

        csrf_token = first("csrf_token").strip()
        session = self.server.state_store.consume_csrf_session(csrf_token)
        if session is None:
            self._send_html(
                HTTPStatus.BAD_REQUEST,
                self._render_error_page(
                    "Session Expired",
                    "Invalid or expired CSRF token. Please restart authorization from your client.",
                ),
            )
            return

        client_id = session["client_id"]
        redirect_uri = session["redirect_uri"]
        submitted_client_id = first("client_id").strip()
        submitted_redirect_uri = first("redirect_uri")
        if (submitted_client_id and submitted_client_id != client_id) or (
            submitted_redirect_uri and submitted_redirect_uri != redirect_uri
        ):
            self._send_html(
                HTTPStatus.BAD_REQUEST,
                self._render_error_page("Request Mismatch", "Authorization parameters were modified."),
            )
            return

        client = self.server.state_store.get_client(client_id)
        if client is None or redirect_uri not in client.get("redirect_uris", []):
            self._send_html(
                HTTPStatus.BAD_REQUEST,
                self._render_error_page("Invalid Client", "Client or redirect_uri is no longer valid."),
            )
            return

        state_val = session.get("state")
        decision = first("decision").strip().lower()
        if decision == "deny":
            err_params = {
                "error": "access_denied",
                "error_description": "The resource owner denied the authorization request",
            }
            if state_val is not None:
                err_params["state"] = state_val
            self._send_redirect(_build_redirect_url(redirect_uri, err_params))
            return

        if decision != "approve":
            self._send_html(
                HTTPStatus.BAD_REQUEST,
                self._render_error_page("Invalid Action", "Unsupported authorization decision."),
            )
            return

        can_quick = self.server.state_store.can_quick_approve(client_id, redirect_uri)
        if not can_quick:
            submitted_owner_code = first("owner_code").strip()
            if not submitted_owner_code or not self.server.state_store.verify_owner_code(
                submitted_owner_code
            ):
                new_csrf = self.server.state_store.create_csrf_session(
                    {
                        "client_id": client_id,
                        "redirect_uri": redirect_uri,
                        "scope": session.get("scope", ""),
                        "state": state_val,
                        "code_challenge": session.get("code_challenge"),
                        "code_challenge_method": session.get("code_challenge_method"),
                    }
                )
                auth_req = {
                    "client": client,
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "scope": session.get("scope", ""),
                    "state": state_val,
                    "code_challenge": session.get("code_challenge"),
                    "code_challenge_method": session.get("code_challenge_method"),
                }
                self._send_html(
                    HTTPStatus.FORBIDDEN,
                    self._render_approval_page(
                        auth_req,
                        new_csrf,
                        can_quick_approve=False,
                        error_message="Invalid owner code. Verify the code in MCP_STATE_DIR/owner_code and try again.",
                    ),
                )
                return

        code = self.server.state_store.approve_and_issue_code(
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=session.get("scope", ""),
            code_challenge=session.get("code_challenge"),
            code_challenge_method=session.get("code_challenge_method"),
        )
        redirect_params: dict[str, str] = {"code": code}
        if state_val is not None:
            redirect_params["state"] = state_val
        self._send_redirect(_build_redirect_url(redirect_uri, redirect_params))

    def _extract_token_client_credentials(
        self, form: dict[str, str]
    ) -> tuple[str, str | None, bool]:
        """Extract client_id and client_secret from Basic auth or form body."""
        auth_header = (self.headers.get("Authorization") or "").strip()
        basic_client_id: str | None = None
        basic_client_secret: str | None = None
        used_basic = False

        if auth_header:
            parts = auth_header.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "basic":
                used_basic = True
                try:
                    decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
                except (ValueError, UnicodeDecodeError) as exc:
                    raise OAuthError(
                        HTTPStatus.UNAUTHORIZED,
                        "invalid_client",
                        "Malformed HTTP Basic Authorization header",
                    ) from exc
                if ":" not in decoded:
                    raise OAuthError(
                        HTTPStatus.UNAUTHORIZED,
                        "invalid_client",
                        "HTTP Basic credentials must contain client_id:client_secret",
                    )
                raw_id, raw_secret = decoded.split(":", 1)
                basic_client_id = unquote_plus(raw_id) if "%" in raw_id else raw_id
                basic_client_secret = unquote_plus(raw_secret) if "%" in raw_secret else raw_secret
            else:
                raise OAuthError(
                    HTTPStatus.UNAUTHORIZED,
                    "invalid_client",
                    "Unsupported Authorization header scheme on token endpoint",
                )

        body_client_id = form.get("client_id")
        body_client_secret = form.get("client_secret")

        if used_basic and body_client_id is not None and body_client_id != basic_client_id:
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "Conflicting client_id in Authorization header and request body",
            )
        if used_basic and body_client_secret is not None and body_client_secret != basic_client_secret:
            raise OAuthError(
                HTTPStatus.BAD_REQUEST,
                "invalid_request",
                "Conflicting client_secret in Authorization header and request body",
            )

        client_id = (basic_client_id if used_basic else body_client_id) or ""
        client_secret = basic_client_secret if used_basic else body_client_secret
        if not client_id:
            raise OAuthError(HTTPStatus.UNAUTHORIZED, "invalid_client", "Missing client_id")
        return client_id, client_secret, used_basic

    def _handle_token(self) -> None:
        try:
            body = self._read_request_body(MAX_OAUTH_BODY_BYTES)
            content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type == "application/json":
                parsed_json = json.loads(body.decode("utf-8"))
                if not isinstance(parsed_json, dict):
                    raise OAuthError(
                        HTTPStatus.BAD_REQUEST, "invalid_request", "JSON body must be an object"
                    )
                form = {str(k): str(v) for k, v in parsed_json.items() if v is not None}
            else:
                parsed_form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
                form = {k: v[0] for k, v in parsed_form.items() if v}
        except OAuthError as err:
            self._send_oauth_error(err)
            return
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_oauth_error(
                OAuthError(HTTPStatus.BAD_REQUEST, "invalid_request", "Malformed token request body")
            )
            return

        used_basic = False
        try:
            client_id, client_secret, used_basic = self._extract_token_client_credentials(form)
            grant_type = form.get("grant_type", "").strip()
            if grant_type == "authorization_code":
                code = form.get("code", "").strip()
                if not code:
                    raise OAuthError(
                        HTTPStatus.BAD_REQUEST, "invalid_request", "Missing code parameter"
                    )
                token_payload = self.server.state_store.exchange_authorization_code(
                    client_id=client_id,
                    client_secret=client_secret,
                    code=code,
                    redirect_uri=form.get("redirect_uri"),
                    code_verifier=form.get("code_verifier"),
                )
            elif grant_type == "refresh_token":
                refresh_token = form.get("refresh_token", "").strip()
                if not refresh_token:
                    raise OAuthError(
                        HTTPStatus.BAD_REQUEST,
                        "invalid_request",
                        "Missing refresh_token parameter",
                    )
                token_payload = self.server.state_store.exchange_refresh_token(
                    client_id=client_id,
                    client_secret=client_secret,
                    refresh_token=refresh_token,
                    requested_scope=form.get("scope"),
                )
            else:
                raise OAuthError(
                    HTTPStatus.BAD_REQUEST,
                    "unsupported_grant_type",
                    f"Unsupported grant_type: {grant_type!r}",
                )
        except OAuthError as err:
            extra = (
                [("WWW-Authenticate", 'Basic realm="mcp-oauth"')]
                if err.status == HTTPStatus.UNAUTHORIZED and used_basic
                else None
            )
            self._send_oauth_error(err, extra_headers=extra)
            return

        self._send_json(HTTPStatus.OK, token_payload, include_cors=True)

    def _validate_bearer_token(self) -> dict[str, Any] | None:
        auth_header = (self.headers.get("Authorization") or "").strip()
        parts = auth_header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        if not token:
            return None
        return self.server.state_store.validate_access_token(token)

    def _handle_mcp_proxy(self, method: str) -> None:
        public_base = self._public_base_url()
        if self._validate_bearer_token() is None:
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"error": "unauthorized", "error_description": "Missing or invalid bearer token"},
                extra_headers=[
                    (
                        "WWW-Authenticate",
                        f'Bearer resource_metadata="{public_base}/.well-known/oauth-protected-resource"',
                    )
                ],
                include_cors=True,
            )
            return

        try:
            body = self._read_request_body(MAX_MCP_BODY_BYTES)
        except OAuthError as err:
            self._send_oauth_error(err, include_cors=True)
            return

        connection_tokens = self._parse_connection_tokens(self.headers.get("Connection"))
        forward_headers: dict[str, str] = {}
        for key, value in self.headers.items():
            lower_key = key.lower()
            if lower_key in PROXY_STRIPPED_REQUEST_HEADERS or lower_key in connection_tokens:
                continue
            forward_headers[key] = value
        if body or method == "POST":
            forward_headers["Content-Length"] = str(len(body))
        if self.client_address:
            prior_xff = self.headers.get("X-Forwarded-For")
            client_ip = self.client_address[0]
            forward_headers["X-Forwarded-For"] = (
                f"{prior_xff}, {client_ip}" if prior_xff else client_ip
            )

        cfg = self.server.config
        conn = http.client.HTTPConnection(
            cfg.upstream_host,
            cfg.upstream_port,
            timeout=UPSTREAM_CONNECT_TIMEOUT_SECONDS,
        )
        headers_sent = False
        try:
            conn.connect()
            if conn.sock is not None:
                # Allow long-lived SSE streams (GET) and long-running orchestrator tool calls.
                conn.sock.settimeout(None)
            conn.putrequest(method, self.path, skip_host=False, skip_accept_encoding=True)
            for key, value in forward_headers.items():
                conn.putheader(key, value)
            conn.endheaders(body if body else None)

            upstream_resp = conn.getresponse()
            resp_conn_tokens = self._parse_connection_tokens(
                upstream_resp.getheader("Connection")
            )
            upstream_content_length = upstream_resp.getheader("Content-Length")
            has_body = (
                method != "HEAD"
                and upstream_resp.status not in (HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED)
            )
            use_chunked = (
                has_body
                and upstream_content_length is None
                and self.request_version == "HTTP/1.1"
            )
            close_after_raw_stream = (
                has_body and upstream_content_length is None and not use_chunked
            )

            self.send_response(upstream_resp.status, upstream_resp.reason)
            for key, value in upstream_resp.getheaders():
                lower_key = key.lower()
                if lower_key in PROXY_STRIPPED_RESPONSE_HEADERS or lower_key in resp_conn_tokens:
                    continue
                self.send_header(key, value)
            for key, value in self._cors_headers():
                self.send_header(key, value)
            if upstream_content_length is not None:
                self.send_header("Content-Length", upstream_content_length)
            elif use_chunked:
                self.send_header("Transfer-Encoding", "chunked")
            elif close_after_raw_stream:
                self.close_connection = True
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            headers_sent = True

            if has_body:
                self._stream_upstream_body(upstream_resp, use_chunked)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (OSError, http.client.HTTPException) as exc:
            if not headers_sent:
                self._send_json(
                    HTTPStatus.BAD_GATEWAY,
                    {
                        "error": "bad_gateway",
                        "error_description": f"Upstream MCP server error: {exc}",
                    },
                    include_cors=True,
                )
            else:
                logger.warning("Upstream stream interrupted: %s", exc)
                self.close_connection = True
        finally:
            conn.close()

    def _stream_upstream_body(
        self, upstream_resp: http.client.HTTPResponse, use_chunked: bool
    ) -> None:
        while True:
            try:
                chunk = upstream_resp.read1(STREAM_CHUNK_SIZE)
            except http.client.IncompleteRead as exc:
                if exc.partial:
                    self._write_stream_chunk(exc.partial, use_chunked)
                break
            if not chunk:
                break
            self._write_stream_chunk(chunk, use_chunked)

        if use_chunked:
            self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _write_stream_chunk(self, chunk: bytes, use_chunked: bool) -> None:
        if use_chunked:
            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
            self.wfile.write(chunk)
            self.wfile.write(b"\r\n")
        else:
            self.wfile.write(chunk)
        self.wfile.flush()

    @staticmethod
    def _parse_connection_tokens(header_value: str | None) -> set[str]:
        if not header_value:
            return set()
        return {token.strip().lower() for token in header_value.split(",") if token.strip()}


def run_server(config: ProxyConfig | None = None) -> None:
    """Initialize persistent state and run the OAuth + MCP reverse proxy."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    cfg = config or ProxyConfig.from_env()
    store = OAuthStateStore(cfg)
    server = OAuthProxyServer((cfg.proxy_host, cfg.proxy_port), OAuthProxyHandler, cfg, store)

    def _shutdown_handler(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s, shutting down proxy...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown_handler)
            except ValueError:
                pass

    logger.info(
        "OAuth MCP proxy listening on http://%s:%d -> http://%s:%d/mcp",
        cfg.proxy_host,
        cfg.proxy_port,
        cfg.upstream_host,
        cfg.upstream_port,
    )
    logger.info("State directory: %s", cfg.state_dir)
    logger.info("Owner code file: %s (code: %s)", cfg.state_dir / "owner_code", store.owner_code)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    sys.exit(run_server())
