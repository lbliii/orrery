"""HTTP boundary for maintainer sign-in and account management."""

import asyncio
import json
import re
import secrets
from collections import OrderedDict
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import replace
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, unquote, urlsplit

import psycopg
from chirp import App, Request
from chirp.errors import PayloadTooLarge
from chirp.http.response import JSONResponse, Response
from chirp.middleware.csrf import get_csrf_token
from chirp.middleware.sessions import get_session, regenerate_session
from chirp.security.passkeys import PasskeyError
from webauthn.helpers import bytes_to_base64url

from projects.credentials import PostgresPasskeys
from projects.identity import GitHubIdentity
from projects.oauth import OAUTH_COOKIE, GitHubOAuth, GitHubSignInError
from projects.passkeys import ProjectPasskeys, parse_passkey_id
from projects.sessions import (
    SESSION_COOKIE,
    PostgresSessions,
    RecentGitHubRequired,
    Session,
    UnknownMaintainer,
)

ACCOUNT = "/projects/account"
APPLY = "/projects/apply"
REVIEW = "/projects/review"
CALLBACK = f"{ACCOUNT}/github/callback"
_GITHUB = f"{ACCOUNT}/github"
_LOGOUT = f"{ACCOUNT}/logout"
_REMOVE = f"{ACCOUNT}/passkeys/remove"
_RECOVER = f"{ACCOUNT}/passkeys/recover"
_PASSKEY_ACTIONS = {
    f"{ACCOUNT}/passkeys/{path}": operation
    for path, operation in {
        "register/begin": "begin_registration",
        "register/finish": "finish_registration",
        "login/begin": "begin_authentication",
        "login/finish": "verify_authentication",
    }.items()
}
ACCOUNT_POSTS = frozenset({_GITHUB, _LOGOUT, _REMOVE, _RECOVER, *_PASSKEY_ACTIONS})
_MAX_FORM = 4096
_MAX_CREDENTIAL = 32 * 1024
_FLASH = "project_account_notice"
_https_transport: ContextVar[bool] = ContextVar("project_account_https", default=False)
project_signin_available: ContextVar[bool] = ContextVar("project_signin_available", default=False)
project_account_view: ContextVar[dict | None] = ContextVar("project_account_view", default=None)


def _clear_return_cookie() -> str:
    return "__Host-orrery-oauth-return=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax"


def _error(status: int, message: str) -> Response:
    return Response(message, status=status, content_type="text/plain; charset=utf-8")


def _redirect(location: str = ACCOUNT, *cookies: str) -> Response:
    return Response(
        status=303,
        headers=(("Location", location), *(("Set-Cookie", cookie) for cookie in cookies)),
    )


class _AttemptLimit:
    """Bound memory and request work per process, before reading any POST body."""

    def __init__(self) -> None:
        self._windows: OrderedDict[tuple[str, str], tuple[float, int]] = OrderedDict()
        self._lock = Lock()

    def allow(self, request: Request) -> bool:
        with self._lock:
            now = monotonic()
            while self._windows and next(iter(self._windows.values()))[0] <= now:
                self._windows.popitem(last=False)
            key = (request.trusted_client_ip, request.path)
            window = self._windows.get(key)
            if window is None:
                if len(self._windows) >= 4096:
                    return False
                self._windows[key] = (now + 60, 1)
                return True
            expires, count = window
            if count >= 15:
                return False
            self._windows[key] = (expires, count + 1)
            return True


class ProjectSignIn:
    def __init__(
        self,
        database_url: str,
        origin: str,
        oauth: GitHubOAuth,
        sessions: PostgresSessions,
        store: PostgresPasskeys | None,
    ) -> None:
        parsed = urlsplit(origin)
        host = parsed.hostname
        authority = f"{host}:{parsed.port}" if parsed.port not in (None, 443) else host
        if not host or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host):
            raise ValueError("Invalid project account hostname")
        if origin != f"https://{authority}":
            raise ValueError("Project accounts require a canonical HTTPS origin")
        self._database_url = database_url
        self.origin = origin
        self.authority = authority
        self.oauth = oauth
        self.sessions = sessions
        self.store = store
        self.passkeys = (
            ProjectPasskeys(
                store,
                origin=origin,
                rp_id=host,
                require_recent_github=sessions.require_recent_github,
            )
            if store is not None
            else None
        )
        self._attempts = _AttemptLimit()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ProjectSignIn | None:
        if env.get("ORRERY_PROJECT_SIGNIN") != "1":
            return None
        settings = (
            "ORRERY_PROJECT_SIGNIN_POSTGRES",
            "ORRERY_PROJECT_SIGNIN_ORIGIN",
            "ORRERY_PROJECT_GITHUB_CLIENT_ID",
            "ORRERY_PROJECT_GITHUB_CLIENT_SECRET",
        )
        if any(not env.get(name, "").strip() for name in settings):
            raise ValueError("Project sign-in requires its PostgreSQL, origin and OAuth settings")
        database, origin, client_id, client_secret = (env[name] for name in settings)
        sessions = PostgresSessions(database)
        oauth = GitHubOAuth(
            database,
            sessions,
            client_id=client_id,
            client_secret=client_secret,
            callback_url=f"{origin}{CALLBACK}",
        )
        store = PostgresPasskeys(database) if env.get("ORRERY_PROJECT_PASSKEYS") == "1" else None
        return cls(database, origin, oauth, sessions, store)

    def available(self, request: Request | None) -> bool:
        return (
            request is not None
            and _https_transport.get()
            and request.headers.get("host") == self.authority
        )

    def mount(self, app: App) -> None:
        app.on_startup(self._initialize)
        app.route(CALLBACK, referenced=True)(self.callback)
        for path in ACCOUNT_POSTS:
            app.route(path, methods=["POST"], name=path, referenced=True)(self.action)

    async def _initialize(self) -> None:
        await asyncio.to_thread(self._initialize_database)

    def _initialize_database(self) -> None:
        # Serialize concurrent replica startup while each store initializes its own schema.
        with psycopg.connect(self._database_url) as connection:
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext('orrery-maintainer-signin-schema'))"
            )
            self.sessions.initialize()
            self.oauth.initialize()
            if self.store is not None:
                self.store.initialize()

    async def authenticate(self, request: Request) -> Session | None:
        token = request.cookies.get(SESSION_COOKIE)
        return await asyncio.to_thread(self.sessions.authenticate, token) if token else None

    async def account(self, request: Request) -> dict:
        token = request.cookies.get(SESSION_COOKIE)
        session = await self.authenticate(request)
        manageable = False
        credentials = []
        if session and self.passkeys:
            try:
                ids = await asyncio.to_thread(self.passkeys.list_credentials, token)
                credentials = [
                    {"id": bytes_to_base64url(value), "label": bytes_to_base64url(value)[-8:]}
                    for value in ids
                ]
                manageable = True
            except RecentGitHubRequired:
                pass
        return {
            "enabled": True,
            "signed_in": session is not None,
            "subject": session.identity.subject if session else "",
            "method": session.method if session else "",
            "csrf": get_csrf_token(),
            "notice": get_session().pop(_FLASH, ""),
            "passkeys": self.passkeys is not None,
            "manageable": manageable,
            "credentials": credentials,
        }

    async def callback(self, request: Request) -> Response:
        clear = self.oauth.clear_cookie_header()
        if len(request.url) > _MAX_FORM:
            return _redirect(ACCOUNT, clear)
        if not self._attempts.allow(request):
            return _redirect(ACCOUNT, clear).with_header("Retry-After", "60")
        fields = {name: request.query.get_list(name) for name in ("state", "code", "error")}
        try:
            if any(len(values) > 1 for values in fields.values()):
                raise GitHubSignInError("Ambiguous callback")
            values = {name: entries[0] if entries else None for name, entries in fields.items()}
            result = await asyncio.to_thread(
                self.oauth.complete,
                **values,
                browser_token=request.cookies.get(OAUTH_COOKIE),
                previous_token=request.cookies.get(SESSION_COOKIE),
            )
        except GitHubSignInError:
            get_session()[_FLASH] = "GitHub sign-in did not complete. Try again."
            return _redirect(ACCOUNT, clear)
        await self._rotate_browser()
        destination = await self._oauth_return(request)
        if destination is not None:
            return _redirect(destination, clear, result.cookie_header(), _clear_return_cookie())
        return _redirect(ACCOUNT, clear, result.cookie_header())

    async def _oauth_return(self, request: Request) -> str | None:
        """Resume a pending OAuth consent started in this browser, if any."""
        from auth.pending import RETURN_COOKIE, active_pending_store
        from auth.tokens import token_digest

        token = request.cookies.get(RETURN_COOKIE)
        if not token:
            return None
        txn = await asyncio.to_thread(active_pending_store().pop_return, token_digest(token))
        return "/oauth/consent" if txn else None

    async def _rotate_browser(self) -> None:
        # Rotate even if challenge cleanup fails after the account operation committed.
        try:
            if self.passkeys:
                await asyncio.to_thread(self.passkeys.discard_browser_challenges)
        except psycopg.Error:
            pass
        regenerate_session()

    async def action(self, request: Request) -> Response:
        path = request.path
        if path not in {_GITHUB, _LOGOUT} and self.passkeys is None:
            return _error(404, "Not found")
        if request.headers.get("origin") != self.origin:
            return _error(403, "Invalid request origin")
        if not self._attempts.allow(request):
            return _error(429, "Too many attempts. Try again shortly.").with_header(
                "Retry-After", "60"
            )
        if path in _PASSKEY_ACTIONS:
            return await self._passkey_action(request)
        return await self._form_action(request)

    async def _form_action(self, request: Request) -> Response:
        try:
            raw = await _bounded_body(request, "application/x-www-form-urlencoded", _MAX_FORM)
            fields = parse_qs(raw.decode("ascii"), strict_parsing=True, max_num_fields=2)
        except PayloadTooLarge:
            return _error(413, "Request is too large")
        except UnicodeError, ValueError:
            return _error(400, "Invalid form")
        if not _csrf_matches(fields.get("_csrf_token", [""])):
            return _error(403, "Invalid request token")
        token = request.cookies.get(SESSION_COOKIE)
        if request.path == _GITHUB:
            authorization = await asyncio.to_thread(self.oauth.begin)
            return _redirect(authorization.location, authorization.cookie_header)
        if request.path == _LOGOUT:
            clear = await asyncio.to_thread(self.sessions.logout, token)
            await self._rotate_browser()
            return _redirect(ACCOUNT, clear, self.oauth.clear_cookie_header())
        assert self.passkeys is not None
        values = fields.get("credential_id", [])
        try:
            if len(values) != 1:
                raise ValueError
            credential_id = parse_passkey_id(values[0])
            operation = (
                self.sessions.recover_lost_passkey
                if request.path == _RECOVER
                else self.passkeys.revoke
            )
            changed = await asyncio.to_thread(operation, token, credential_id)
        except PasskeyError, ValueError:
            return _error(400, "Invalid passkey")
        except RecentGitHubRequired:
            return _error(403, "Sign in again with GitHub to manage passkeys")
        if not changed:
            return _error(404, "Passkey not found")
        get_session()[_FLASH] = (
            "Lost passkey removed. Existing passkey sessions were signed out."
            if request.path == _RECOVER
            else "Passkey removed."
        )
        return _redirect()

    async def _passkey_action(self, request: Request) -> Response:
        assert self.passkeys is not None
        if not _csrf_matches([request.headers.get("x-csrf-token", "")]):
            return _error(403, "Invalid request token")
        action = _PASSKEY_ACTIONS[request.path]
        try:
            body = json.loads(await _bounded_body(request, "application/json", _MAX_CREDENTIAL))
        except PayloadTooLarge:
            return _error(413, "Request is too large")
        except ValueError, RecursionError:
            return _error(400, "Invalid passkey request")
        if not isinstance(body, dict):
            return _error(400, "Invalid passkey request")
        token = request.cookies.get(SESSION_COOKIE)
        try:
            if action == "begin_registration":
                options = await asyncio.to_thread(self.passkeys.begin_registration, token)
                return JSONResponse.from_value(options)
            if action == "finish_registration":
                await asyncio.to_thread(self.passkeys.finish_registration, token, body)
                get_session()[_FLASH] = "Passkey added."
                return JSONResponse.from_value({})
            if action == "begin_authentication":
                options = await asyncio.to_thread(self.passkeys.begin_authentication)
                return JSONResponse.from_value(options)
            verified = await asyncio.to_thread(self.passkeys.verify_authentication, body)
            result = await asyncio.to_thread(
                self.sessions.issue_passkey,
                GitHubIdentity(verified.user_id),
                previous_token=token,
                credential_id=verified.credential_id,
            )
        except RecentGitHubRequired:
            return _error(403, "Sign in again with GitHub to manage passkeys")
        except PasskeyError, UnknownMaintainer:
            return _error(400, "Passkey could not be verified. Try again.")
        await self._rotate_browser()
        return JSONResponse.from_value({}).with_header("Set-Cookie", result.cookie_header())


def _csrf_matches(values: list[str]) -> bool:
    return (
        len(values) == 1
        and values[0].isascii()
        and secrets.compare_digest(values[0], get_csrf_token())
    )


async def _bounded_body(request: Request, content_type: str, limit: int) -> bytes:
    if (request.content_type or "").partition(";")[0].strip().lower() != content_type:
        raise ValueError("Invalid content type")
    if (request.content_length or 0) > limit:
        raise PayloadTooLarge()
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > limit:
            raise PayloadTooLarge()
        content.extend(chunk)
    return bytes(content)


class AccountBoundary:
    def __init__(self, signin: ProjectSignIn | None, *, applications: bool = False) -> None:
        self._signin = signin
        self._applications = applications

    async def __call__(self, request: Request, next) -> Response:
        if request.path == "/projects":
            available = self._signin is not None and self._signin.available(request)
            token = project_signin_available.set(available)
            try:
                return await next(request)
            finally:
                project_signin_available.reset(token)
        application = _under(request.path, APPLY) or _under(request.path, REVIEW)
        if not application and not _under(request.path, ACCOUNT):
            return await next(request)
        if (
            self._signin is None
            or not self._signin.available(request)
            or (application and not self._applications)
        ):
            response = _error(404, "Not found")
        elif (
            request.path in {ACCOUNT, APPLY, REVIEW} and request.is_htmx and request.method == "GET"
        ):
            location = request.path
            if request.path == REVIEW:
                # Carry only validated review identifiers through the redirect.
                for key in ("application", "after", "mine"):
                    value = request.query.get(key, "")
                    if re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value):
                        location = f"{REVIEW}?{key}={value}"
                        break
            response = Response().with_header("HX-Redirect", location)
        else:
            try:
                response = await next(request)
            except psycopg.Error:
                response = _error(503, "Account service unavailable. Try again shortly.")
        return replace(
            response,
            headers=(
                *(
                    (name, value)
                    for name, value in response.headers
                    if name.lower() not in {"referrer-policy", "cache-control"}
                ),
                ("Cache-Control", "no-store"),
                ("Referrer-Policy", self._referrer_policy(request.path)),
            ),
        )

    @staticmethod
    def _referrer_policy(path: str) -> str:
        # A no-referrer document sends a null Origin on native form POSTs.
        if path in {
            ACCOUNT,
            APPLY,
            REVIEW,
            f"{APPLY}/begin",
            f"{REVIEW}/preview",
            f"{REVIEW}/begin_control",
            f"{REVIEW}/start_control",
        }:
            return "same-origin"
        return "no-referrer"


class AccountView:
    """Resolve the account asynchronously before Plume calls its offline-safe loader."""

    def __init__(self, signin: ProjectSignIn) -> None:
        self._signin = signin

    async def __call__(self, request: Request, next) -> Response:
        if request.path != ACCOUNT or request.method not in {"GET", "HEAD"}:
            return await next(request)
        view = await self._signin.account(request)
        token = project_account_view.set(view)
        try:
            return await next(request)
        finally:
            project_account_view.reset(token)


def _under(path: str, base: str) -> bool:
    return path == base or path.startswith(f"{base}/")


def _access_log_allowed(_method: str, target: str, _status: int) -> bool:
    path = unquote(target.partition("?")[0])
    return not (_under(path, ACCOUNT) or _under(path, APPLY) or _under(path, REVIEW))


def run_account_host(app: App) -> None:
    """Run with Pounce's per-target log filter when account routes are mounted."""
    from chirp.server.workers import resolve_production_workers
    from pounce.config import ServerConfig
    from pounce.server import Server

    config = app.config
    server_config = ServerConfig(
        host=config.host,
        port=config.port,
        workers=resolve_production_workers(config.workers).resolved,
        worker_mode="async",
        log_format=config.log_format,
        log_level=config.log_level,
        access_log_filter=_access_log_allowed,
        metrics_enabled=config.metrics_enabled,
        metrics_path=config.metrics_path,
        rate_limit_enabled=config.rate_limit_enabled,
        rate_limit_requests_per_second=config.rate_limit_requests_per_second,
        rate_limit_burst=config.rate_limit_burst,
        rate_limit_max_tracked_ips=config.rate_limit_max_tracked_ips,
        request_queue_enabled=config.request_queue_enabled,
        request_queue_max_depth=config.request_queue_max_depth,
        lifecycle_logging=config.lifecycle_logging,
        websocket_compression=config.websocket_compression,
        websocket_max_message_size=config.websocket_max_message_size,
        trusted_hosts=frozenset(config.trusted_proxies),
        forwarded_for_trusted_hops=config.forwarded_for_trusted_hops,
        max_request_size=config.max_request_body_size,
        max_connections=config.max_connections,
        backlog=config.backlog,
        keep_alive_timeout=config.keep_alive_timeout,
        request_timeout=config.request_timeout,
        ssl_certfile=config.ssl_certfile,
        ssl_keyfile=config.ssl_keyfile,
        health_check_path=None,
    )

    async def with_transport(scope, receive, send):
        # Pounce normalizes forwarded scheme only for configured trusted peers.
        token = _https_transport.set(scope.get("scheme") == "https")
        try:
            await app(scope, receive, send)
        finally:
            _https_transport.reset(token)

    app.freeze()
    Server(server_config, with_transport).run()
