"""HTTP-layer authentication: JWT issuance, request dependencies, bootstrap.

Password hashing lives in `greenhouse_core.auth` because it touches the User
model. Anything that needs FastAPI / `Request` / cookies lives here.

The auth model is single-user with optional multi-user expansion later:
- POST /api/v1/auth/login → JWT in JSON + HTTPOnly cookie for the web UI.
- Every /api/v1 route (except /auth/login and /.well-known/*) requires the
  JWT; the dependency reads it from either the bearer header or the cookie,
  so the same login works for API clients and browser sessions.
- Web routes use the same dependency but redirect to /login on missing/invalid
  credentials instead of returning 401 JSON.
- /mcp keeps its own bearer token (`require_mcp_token` in app.py) for the
  outer gate. The MCP transport then re-issues each tools/call as an inner
  /api/v1 request whose client sends `Authorization: Bearer <MCP_TOKEN>` (the
  server's configured token; the caller's own headers are never forwarded),
  so `require_user` ALSO accepts that token (as a synthetic `mcp`
  principal) — otherwise every MCP tool would 401 trying to decode the
  static token as a JWT.

When `Settings.auth_enabled` is False the dependency short-circuits to a
synthetic system user. The flag exists so a single-process restart can
recover from a lost admin password (the operator can set
GREENHOUSE_AUTH_ENABLED=false, log in to the host, change the password, then
re-enable) — not as a permanent state.
"""

from __future__ import annotations

import functools
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import quote

import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.engine import Engine  # noqa: TC002 — pinned public name (golden contracts/imports.json)
from sqlalchemy.orm import Session

from greenhouse_core.auth import hash_password, needs_rehash, verify_password
from greenhouse_core.models import User  # noqa: TC001 — pinned public name (golden contracts/imports.json)
from greenhouse_core.repository import IrrigationRepository
from greenhouse_server.config import Settings
from greenhouse_server.state import get_session, get_settings

logger = logging.getLogger(__name__)

JWT_ALGORITHM = "HS256"
JWT_AUDIENCE = "greenhouse-session"
SYSTEM_USER_ID = -1
SYSTEM_USER_NAME = "system"
# MCP gets its own synthetic principal so audit logs can tell apart
# "auth disabled, falling back to system" from "real MCP tool call".
MCP_USER_ID = -2
MCP_USER_NAME = "mcp"


class AuthError(HTTPException):
    """401 with a WWW-Authenticate hint."""

    def __init__(self, detail: str = "Not authenticated") -> None:
        """Build the 401; the ``WWW-Authenticate: Bearer`` header tells clients which scheme to retry with."""
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        )


class AuthConfigError(HTTPException):
    """503 — auth is on but misconfigured (e.g. no secret key)."""

    def __init__(self, detail: str = "Auth not configured") -> None:
        """Build the 503: a server-side misconfiguration, so no client credential can fix it."""
        super().__init__(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)


@dataclass(frozen=True)
class AuthenticatedUser:
    """Lightweight view of the authenticated principal. Returned by `require_user`."""

    id: int
    username: str
    is_system: bool = False


# ── JWT helpers ─────────────────────────────────────────────────────────────


def _require_secret(settings: Settings) -> str:
    if not settings.auth_secret_key:
        msg = "auth_secret_key is not set"
        raise AuthConfigError(msg)
    return settings.auth_secret_key


def issue_token(settings: Settings, user: User, *, now: int | None = None) -> str:
    """Mint a session JWT for `user`. Expiry comes from settings.auth_token_ttl_minutes."""
    secret = _require_secret(settings)
    iat = now if now is not None else int(time.time())
    exp = iat + settings.auth_token_ttl_minutes * 60
    payload = {
        "sub": str(user.id),
        "preferred_username": user.username,
        "iat": iat,
        "exp": exp,
        "aud": JWT_AUDIENCE,
    }
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def decode_token(settings: Settings, token: str) -> dict[str, Any]:
    """Decode and validate a session JWT. Raises AuthError on any failure."""
    secret = _require_secret(settings)
    try:
        return jwt.decode(
            token,
            secret,
            algorithms=[JWT_ALGORITHM],
            audience=JWT_AUDIENCE,
            options={"require": ["sub", "iat", "exp", "aud"]},
        )
    except jwt.ExpiredSignatureError as exc:
        msg = "Session expired"
        raise AuthError(msg) from exc
    except jwt.InvalidTokenError as exc:
        msg = "Invalid session"
        raise AuthError(msg) from exc


# ── FastAPI dependencies ────────────────────────────────────────────────────


_bearer = HTTPBearer(auto_error=False)


# The route dependencies' own providers: FastAPI caches a dependency per request by callable
# identity, so the auth lookup and the handler share one session (and its identity map).
_get_settings = get_settings
_session_from_app = get_session

# Spelled once, as the ``deps`` aliases are; module-level, so the names they carry exist at runtime
# when FastAPI resolves the dependencies' string annotations.
_BearerCredentialsDep = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
_SettingsDep = Annotated[Settings, Depends(_get_settings)]
_SessionDep = Annotated[Session, Depends(_session_from_app)]


def _extract_token(
    request: Request,
    creds: HTTPAuthorizationCredentials | None,
    settings: Settings,
) -> str | None:
    """Pull a token from Authorization header first, then the session cookie."""
    if creds and creds.credentials:
        return creds.credentials
    cookie = request.cookies.get(settings.auth_cookie_name)
    return cookie or None


def _resolve_user(token: str, settings: Settings, repo: IrrigationRepository) -> AuthenticatedUser:
    payload = decode_token(settings, token)
    try:
        user_id = int(payload["sub"])
    except (KeyError, TypeError, ValueError) as exc:
        msg = "Malformed session"
        raise AuthError(msg) from exc
    user = repo.get_user(user_id)
    if user is None or not user.is_active:
        msg = "User no longer active"
        raise AuthError(msg)
    return AuthenticatedUser(id=user.id, username=user.username)


def is_mcp_token(token: str, settings: Settings) -> bool:
    """Constant-time check of `token` against `settings.mcp_token`.

    Shared by the outer `/mcp` gate (`app.require_mcp_token`) and the inner
    MCP principal in `require_user`, so neither leaks a timing side channel.
    Both sides are compared as UTF-8 bytes: `hmac.compare_digest` refuses
    non-ASCII `str`, and a header can carry any Latin-1 text.

    Returns False when the MCP token is unconfigured so a missing setting can
    never accidentally satisfy this gate.
    """
    expected = settings.mcp_token
    if not expected:
        return False
    return hmac.compare_digest(token.encode(), expected.encode())


def require_user(
    request: Request,
    creds: _BearerCredentialsDep,
    settings: _SettingsDep,
    session: _SessionDep,
) -> AuthenticatedUser:
    """API dependency — returns the authenticated user or raises 401.

    Two authentication modes are accepted on `/api/v1` routes:

    1. The session JWT issued by `/api/v1/auth/login` (bearer header or
       session cookie). This is the human/API client path.
    2. The static MCP bearer token, from the Authorization header only
       (never the cookie). The MCP transport reuses the `/api/v1` routes
       internally to fulfil `tools/call`; its inner client sends the
       configured MCP token in the `Authorization` header of each inner
       request. The outer `/mcp` route is already gated by `require_mcp_token`, so a request that reaches
       this dependency carrying the MCP token has already passed that gate;
       we accept it here as a synthetic `mcp` principal (id `MCP_USER_ID`)
       so audit logs can distinguish MCP-driven calls from the
       `auth_enabled=False` system fallback.

    Skips entirely when `auth_enabled` is False, returning a synthetic system
    user so route code can keep depending on the principal without
    conditional branches.
    """
    if not settings.auth_enabled:
        return AuthenticatedUser(id=SYSTEM_USER_ID, username=SYSTEM_USER_NAME, is_system=True)
    token = _extract_token(request, creds, settings)
    if not token:
        raise AuthError
    # The MCP token is a bearer credential only: the MCP transport's inner client
    # sends it in the Authorization header. A cookie carrying it is decoded as a session JWT
    # (and rejected), so the root credential can't ride along in a browser jar.
    from_header = bool(creds and creds.credentials)
    if from_header and is_mcp_token(token, settings):
        return AuthenticatedUser(id=MCP_USER_ID, username=MCP_USER_NAME, is_system=True)
    return _resolve_user(token, settings, IrrigationRepository(session))


def require_web_user(
    request: Request,
    settings: _SettingsDep,
    session: _SessionDep,
) -> AuthenticatedUser:
    """Web-page dependency — same as require_user but redirects to /login.

    Browsers don't carry an Authorization header, so cookies are the only
    source. Returning a 401 page in a browser is hostile; redirect instead.
    """
    if not settings.auth_enabled:
        return AuthenticatedUser(id=SYSTEM_USER_ID, username=SYSTEM_USER_NAME, is_system=True)
    token = request.cookies.get(settings.auth_cookie_name)
    if not token:
        raise _redirect_to_login(request)
    try:
        return _resolve_user(token, settings, IrrigationRepository(session))
    except AuthError as exc:
        raise _redirect_to_login(request) from exc


def _redirect_to_login(request: Request) -> HTTPException:
    """Build a 303 redirect that the web exception handler converts to a Response."""
    next_url = request.url.path
    if request.url.query:
        next_url += "?" + request.url.query
    return _RedirectAuthError(next_url)


class _RedirectAuthError(HTTPException):
    """Sentinel — the web exception handler catches this and serves a real redirect."""

    def __init__(self, next_url: str) -> None:
        super().__init__(status_code=status.HTTP_303_SEE_OTHER, detail="Redirect to login")
        self.next_url = next_url


def render_login_redirect(err: _RedirectAuthError, request: Request) -> Response:
    """Convert the sentinel into a redirect to /login?next=<original-path>.

    A plain 303 is correct for full-page browser navigation, but HTMX follows
    a 303 via AJAX and swaps the *body* (the login page) into the triggering
    target. On pages whose chrome auto-polls (``hx-trigger="load"``), that
    injects the login page into a fragment and recurses. For HTMX requests we
    instead return an empty 204 carrying ``HX-Redirect`` so HTMX performs a
    top-level browser navigation. Non-HTMX requests keep the 303.
    """
    target = f"/login?next={quote(err.next_url)}"
    if request.headers.get("HX-Request", "").lower() == "true":
        response = Response(status_code=204)
        response.headers["HX-Redirect"] = target
        return response
    return RedirectResponse(url=target, status_code=303)


# ── Cookie helpers ──────────────────────────────────────────────────────────


def set_session_cookie(response: Response, settings: Settings, token: str) -> None:
    """Set the session JWT as an HTTPOnly cookie. Used by login endpoints."""
    response.set_cookie(
        key=settings.auth_cookie_name,
        value=token,
        max_age=settings.auth_token_ttl_minutes * 60,
        httponly=True,
        samesite="lax",
        secure=settings.auth_cookie_secure,
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    """Delete the session cookie. Used by the logout endpoints."""
    response.delete_cookie(key=settings.auth_cookie_name, path="/")


# ── Login + bootstrap helpers ───────────────────────────────────────────────


@functools.cache
def _dummy_password_hash() -> str:
    """An argon2 hash (current parameters) to verify against when the username is unknown."""
    return hash_password("greenhouse-timing-equalizer")


def authenticate(session: Session, username: str, password: str) -> User | None:
    """Verify credentials and return the User, or None when they do not match.

    An unknown or inactive username still runs one argon2 verify (against a dummy
    hash), so the response time does not reveal which usernames exist. On success
    the password is re-hashed if the stored argon2 parameters are outdated.
    """
    repo = IrrigationRepository(session)
    user = repo.get_user_by_username(username)
    if user is None or not user.is_active:
        verify_password(password, _dummy_password_hash())
        return None
    if not verify_password(password, user.hashed_password):
        return None
    if needs_rehash(user.hashed_password):
        repo.set_user_password(user, password)
    return user


def bootstrap_admin(engine: Engine, settings: Settings) -> None:
    """Create the admin user on first run from env vars.

    Called once during app startup after migrations. Idempotent: if any user
    already exists, returns immediately. If no user exists and the env vars
    are missing, logs a clear warning — the app will start but every API
    request will return 401 until a user is created out of band.
    """
    if not settings.auth_enabled:
        return
    session = Session(engine)
    try:
        repo = IrrigationRepository(session)
        if repo.has_users():
            return
        username = settings.auth_admin_username
        password = settings.auth_admin_password
        if not username or not password:
            logger.warning(
                "Auth is enabled but no users exist and "
                "GREENHOUSE_AUTH_ADMIN_USERNAME / GREENHOUSE_AUTH_ADMIN_PASSWORD "
                "are not set. The API will reject every request with 401 until "
                "a user is created."
            )
            return
        repo.create_user(username, password)
        repo.commit()
        logger.info("Bootstrapped initial admin user %r from environment.", username)
    finally:
        session.close()
