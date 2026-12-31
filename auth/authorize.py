"""OAuth 2.1 authorization endpoint, consent, and GitHub sign-in handoff (ADR 0013).

Follows the MCPortal pattern: validate the client and redirect before anything
else, bind the consent transaction to the browser with an HttpOnly cookie,
show a consent screen naming the client and its redirect host, then identify
the person through Orrery's existing GitHub sign-in and sessions. Errors before
the client and redirect are verified render a page and never redirect.
"""

from __future__ import annotations

import asyncio
import hmac
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from chirp import Request, Template
from chirp.http.response import Response

from projects.sessions import SESSION_COOKIE, secure_cookie

from .pending import (
    PENDING_COOKIE,
    PENDING_TTL,
    PendingAuthorization,
    active_pending_store,
    new_pending_secret,
)
from .tokens import active_token_store, token_digest

SCOPE = "orrery"
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def caller_id_for_github(subject: str) -> str:
    return f"github:{subject}"


def redirect_uri_matches(registered: str, requested: str) -> bool:
    """Exact match, except loopback http redirects may use any port (RFC 8252)."""
    if registered == requested:
        return True
    a, b = urlsplit(registered), urlsplit(requested)
    if a.scheme != "http" or b.scheme != "http" or a.hostname not in _LOOPBACK:
        return False
    if b.username or b.password or b.fragment:
        return False
    return (a.hostname, a.path, a.query) == (b.hostname, b.path, b.query)


def _html(
    template_context: dict[str, Any], status: int = 200, cookies: tuple[str, ...] = ()
) -> Any:
    page = Template("oauth/consent.html", page_title="Connect to Orrery", **template_context)
    return page, status, cookies


def error_page(message: str, status: int = 400) -> tuple[Any, int, tuple[str, ...]]:
    return _html(
        {"heading": "Can't connect this app", "message": message, "txn": ""},
        status,
    )


def _cookie(name: str, value: str, max_age: int) -> str:
    return secure_cookie(name, value, max_age)


def clear_cookie(name: str) -> str:
    return f"{name}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax"


def client_redirect(pending: PendingAuthorization, origin: str, **params: str) -> str:
    parts = urlsplit(pending.redirect_uri)
    query = parse_qs(parts.query, keep_blank_values=True)
    for key, value in params.items():
        query[key] = [value]
    if pending.state is not None:
        query["state"] = [pending.state]
    query["iss"] = [origin]
    flat = [(k, v) for k, values in query.items() for v in values]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(flat), ""))


def redirect_response(location: str, *cookies: str) -> Response:
    return Response(
        status=303,
        headers=(
            ("Location", location),
            ("Cache-Control", "no-store"),
            *(("Set-Cookie", c) for c in cookies),
        ),
    )


def _single(request: Request, name: str) -> str | None:
    values = request.query.get_list(name)
    if len(values) > 1:
        raise ValueError(name)
    return values[0] if values else None


def canonical_resource(value: str | None, origin: str) -> str | None:
    if not value:
        return None
    normalized = value.rstrip("/")
    if normalized in {origin, f"{origin}/mcp"}:
        return f"{origin}/mcp"
    raise LookupError("resource")


async def authorize_start(request: Request, origin: str, session: Any, signin_available: bool):
    try:
        client_id = (_single(request, "client_id") or "").strip()
        redirect_uri = (_single(request, "redirect_uri") or "").strip()
        response_type = _single(request, "response_type")
        challenge = _single(request, "code_challenge") or ""
        method = _single(request, "code_challenge_method")
        state = _single(request, "state")
        resource = _single(request, "resource")
        scope = _single(request, "scope")
    except ValueError:
        return error_page("The request repeats a parameter.")
    store = active_token_store()
    client = await asyncio.to_thread(store.get_client, client_id) if client_id else None
    if client is None:
        return error_page("This app is not registered with Orrery. Start connecting again.")
    if not redirect_uri and len(client.redirect_uris) == 1:
        redirect_uri = client.redirect_uris[0]
    if not any(redirect_uri_matches(r, redirect_uri) for r in client.redirect_uris):
        return error_page("The app's return address is not registered with Orrery.")

    # From here errors can safely go back to the client.
    pending_stub = PendingAuthorization(
        "",
        "",
        client_id,
        client.client_name,
        redirect_uri,
        state,
        "",
        None,
        datetime.now(tz=UTC),
    )
    if response_type != "code":
        return (
            "redirect",
            client_redirect(pending_stub, origin, error="unsupported_response_type"),
        )
    if method != "S256" or not _CHALLENGE.fullmatch(challenge):
        return (
            "redirect",
            client_redirect(
                pending_stub,
                origin,
                error="invalid_request",
                error_description="PKCE with code_challenge_method=S256 is required",
            ),
        )
    if state is not None and len(state) > 512:
        return ("redirect", client_redirect(pending_stub, origin, error="invalid_request"))
    if scope and any(s != SCOPE for s in scope.split()):
        return ("redirect", client_redirect(pending_stub, origin, error="invalid_scope"))
    try:
        resource = canonical_resource(resource, origin)
    except LookupError:
        return ("redirect", client_redirect(pending_stub, origin, error="invalid_target"))

    browser_secret = new_pending_secret()
    txn_id = new_pending_secret()
    pending = PendingAuthorization(
        txn_id=txn_id,
        browser_digest=token_digest(browser_secret),
        client_id=client_id,
        client_name=client.client_name,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=challenge,
        resource=resource,
        expires_at=datetime.now(tz=UTC) + PENDING_TTL,
    )
    await asyncio.to_thread(active_pending_store().put, pending)
    return consent_page(
        pending,
        session,
        signin_available,
        cookies=(_cookie(PENDING_COOKIE, browser_secret, int(PENDING_TTL.total_seconds())),),
    )


def consent_page(
    pending: PendingAuthorization,
    session: Any,
    signin_available: bool,
    cookies: tuple[str, ...] = (),
) -> tuple[Any, int, tuple[str, ...]]:
    signed_in = session is not None
    return _html(
        {
            "heading": "Connect to Orrery?",
            "message": "",
            "txn": pending.txn_id,
            "client_name": pending.client_name,
            "redirect_host": urlsplit(pending.redirect_uri).netloc,
            "signed_in": signed_in,
            "signin_available": signin_available,
            "caller_id": caller_id_for_github(session.identity.subject) if signed_in else "",
        },
        200,
        cookies,
    )


def same_browser(request: Request, pending: PendingAuthorization) -> bool:
    secret = request.cookies.get(PENDING_COOKIE) or ""
    if not secret:
        return False
    return hmac.compare_digest(token_digest(secret), pending.browser_digest)


def cross_site(request: Request, origin: str) -> bool:
    site = request.headers.get("sec-fetch-site")
    if site and site not in {"same-origin", "none"}:
        return True
    sent = request.headers.get("origin")
    return bool(sent) and sent.rstrip("/") != origin.rstrip("/")


async def read_form(request: Request) -> dict[str, str]:
    raw = await request.body()
    if len(raw) > 8192:
        raise ValueError("too large")
    fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=20)
    return {k: v[0] for k, v in fields.items() if len(v) == 1}


async def session_for(request: Request, signin: Any) -> Any:
    if signin is None:
        return None
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    try:
        return await asyncio.to_thread(signin.sessions.authenticate, token)
    except Exception:
        return None
