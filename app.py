"""Orrery — skills you point at, not install.

The product surfaces (Gaze, Resolve, Stars, Constellations, Namespaces) live in
``pages/`` via Chirp filesystem routing (``mount_pages``) and match the frozen
``v1-night-gold`` design mocks. Resolve records ("Skill DNS") come from the
in-memory :mod:`catalog`.

The same process is also a dogfood MCP host: it wraps N ``chirp.skill`` apps via
``mount_skills`` onto one aggregated ``/mcp``, exposes discovery at ``/skills``,
and a hypermedia console at ``/console``. The landing page's live feed bridges
``ToolEventBus`` → ``EventStream`` so agent invocations appear in real time.

See the backlog at https://github.com/lbliii/orrery/issues/1.

Run locally::

    uv run python app.py

Point an MCP client at ``/mcp``. Open ``/`` for the brand + live feed,
``/resolve`` for the resolver console, ``/connect`` for agent onboarding,
or footer **Ops · console** for host reliability scores.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import secrets
from pathlib import Path
from typing import Any, ClassVar

from chirp import (
    App,
    AppConfig,
    EventStream,
    Fragment,
    JSONResponse,
    Page,
    Request,
    secure_stack,
)
from chirp.http.response import FileResponse, Response, StreamingResponse
from chirp.middleware.csp_nonce import _reset_csp_nonce, _set_csp_nonce, csp_nonce
from chirp.middleware.csrf import CSRFConfig
from chirp.middleware.security_headers import SecurityHeadersConfig
from chirp.middleware.sessions import SessionConfig
from chirp.skill import (
    ReliabilityStore,
    SkillRegistry,
    mount_console,
)
from chirp.skill.smoke import render_faithful_answer
from chirp.tools.events import ToolCallEvent
from kida import DictLoader
from plume.chirp_plugin import PlumeRoutes

from artifacts import safe_attachment_filename
from catalog import CATALOG
from catalog.call_skill_proxy import register_publisher_registry
from catalog.coverage import check_coverage, coverage_index, describe_coverage
from catalog.project_directory import loaders as project_loaders
from catalog.reader_errors import ReaderNotFound
from catalog.star_list import StarActivityPresentation
from catalog.sync import refresh_catalog
from commerce import (
    HoldRequestError,
    InsufficientBalanceError,
    WalletDisabledError,
    charge_on_verify,
    create_checkout_session,
    handle_stripe_webhook,
    open_hold,
    refund_on_forge,
)
from discovery import (
    DISCOVERY_CACHE_CONTROL,
    DISCOVERY_CORS,
    MCP_PROTOCOL_VERSION,
    TRUST_FACTS,
    configured_public_origin,
    llms_full_txt,
    llms_txt,
    mcp_manifest,
    resolve_public_origin,
    robots_txt,
    security_txt,
    server_card,
)
from discovery import (
    dumps as discovery_dumps,
)
from dogfood import (
    DOGFOOD_CORPUS,
    DOGFOOD_MCP_PATH,
    build_discovery_skills,
    build_dogfood_call_skills,
    build_dogfood_skills,
    mount_orrery_skills,
    run_dogfood_publish_gate,
    verify_receipt,
)
from listings.ping import ping_listing
from listings.schema import ListingError
from listings.store import boot_durable_listings, load_allowlist_fixtures
from namespaces import (
    ProvisionError,
    authorize_private_namespace,
    authorize_private_record,
    caller_from_request,
    is_private_namespace_node,
    provision_namespace,
)
from pages.stars.page import catalog_activity_cache, weekly_interest_enabled
from projects.routes import APPLICATION_POSTS, ApplicationRoutes
from projects.signin import (
    ACCOUNT_POSTS,
    AccountBoundary,
    AccountView,
    ProjectSignIn,
    run_account_host,
)
from projects.skill_mcp import SkillMCPMiddleware
from public_keys import KEY_SET_CACHE_CONTROL, key_set_url, public_key_set
from serving.admission import current_admission, deployment_activity_requested
from sky import SkyVitalsStore, attach_vitals_to_tool_events
from sky.activity import PublicResolveTransport
from sky.activity_workers import ActivityWorkers, explicit_single_worker
from stars._core.corpus import corpus_ok_by_star, validate_public_star_corpora
from stars._core.direct_mcp import mount_direct_mcp
from stars.builtins import build_direct_skills, builtin_registry
from stars.html_to_pdf.artifacts import ArtifactDeliveryUnavailable, get_pdf_artifacts
from trust.oracle import configure_oracle, record_skill_scores_from_registry

_ROOT = Path(__file__).parent
PAGES_DIR = _ROOT / "pages"
STATIC_DIR = _ROOT / "static"

# Base CSP; script-src is appended per request with a nonce (see below).
# Default secure_stack CSP omits inline <style> and fonts.googleapis.com —
# which blanked branded pages in production. alpine_csp is the CSP-safe Alpine.
_ORRERY_CSP = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "connect-src 'self'; "
    "base-uri 'self'; frame-ancestors 'none'; object-src 'none'"
)
_ORRERY_SCRIPT_ORIGINS = "https://unpkg.com https://cdn.jsdelivr.net"


class _OrreryCSPNonce:
    """Per-request nonce CSP without rewriting HTML bodies.

    Chirp's ``nonce_inline_scripts`` rewrites every ``<script>`` opener, including
    a ``<script>`` substring inside ``alpine_json_config`` JSON (user intent).
    Injected tags already carry the live nonce via snippet factories; page
    bootstraps use ``{{ csp_nonce() }}``.
    """

    template_globals: ClassVar[dict[str, Any]] = {"csp_nonce": csp_nonce}

    async def __call__(self, request: Request, next):
        nonce = secrets.token_urlsafe(22)
        token = _set_csp_nonce(nonce)
        try:
            response = await next(request)
            if isinstance(response, (Response, StreamingResponse, FileResponse)):
                csp = f"{_ORRERY_CSP}; script-src 'self' 'nonce-{nonce}' {_ORRERY_SCRIPT_ORIGINS}"
                response = response.with_header("Content-Security-Policy", csp)
                if isinstance(response, StreamingResponse):
                    response = dataclasses.replace(response, csp_nonce=nonce)
            return response
        finally:
            _reset_csp_nonce(token)


_DEFAULT_SECRET = "change-me-before-deploying"
_secret = os.environ.get("CHIRP_SECRET_KEY", _DEFAULT_SECRET)
_env = os.environ.get("CHIRP_ENV", "development")
_debug = os.environ.get("CHIRP_DEBUG", "1" if _env != "production" else "0") not in (
    "0",
    "false",
    "False",
    "",
)

_project_signin = ProjectSignIn.from_env(os.environ)
_project_applications = ApplicationRoutes.from_env(os.environ, _project_signin)

config = AppConfig.from_env(
    secret_key=_secret,
    env=_env,
    debug=_debug,
    template_dir=PAGES_DIR,
    static_dir=STATIC_DIR,
    worker_mode="async",
    mcp_connect_default=MCP_PROTOCOL_VERSION,
    htmx=True,
    htmx_version="2.0.10",
    alpine=True,
    alpine_csp=True,
    passkeys=_project_signin is not None and _project_signin.passkeys is not None,
    ssl_certfile=os.environ.get("ORRERY_PROJECT_SIGNIN_TLS_CERTFILE") if _project_signin else None,
    ssl_keyfile=os.environ.get("ORRERY_PROJECT_SIGNIN_TLS_KEYFILE") if _project_signin else None,
)
app = App(config=config)
activity_workers = ActivityWorkers(
    CATALOG.activity_public_stars,
    controller=current_admission,
    static_allowed=lambda: (
        __name__ == "__main__"
        and not config.debug
        and not deployment_activity_requested()
        and explicit_single_worker(config.workers)
    ),
)
resolve_activity = None  # Fixture override for the public activity consumers.


def _current_resolve_activity():
    return resolve_activity if resolve_activity is not None else activity_workers.current()


def _top_resolved():
    activity = _current_resolve_activity()
    return activity.top_resolved() if activity is not None else None


sky_vitals = SkyVitalsStore(top_resolved=_top_resolved)
attach_vitals_to_tool_events(app, sky_vitals)
app.add_middleware(activity_workers.bind_request)
app.add_middleware(PublicResolveTransport(_current_resolve_activity))
app.on_worker_startup(activity_workers.startup)
app.on_worker_shutdown(activity_workers.shutdown)
star_registry = builtin_registry()
direct_star_skills = build_direct_skills(star_registry)
_DIRECT_STAR_MCP_PATHS = frozenset(definition.direct_mcp_path for definition in star_registry)

if (config.env != "development" or _project_signin) and config.secret_key == _DEFAULT_SECRET:
    msg = (
        "Refusing to start in production with default secret key. "
        "Set CHIRP_SECRET_KEY to a strong random value."
    )
    raise RuntimeError(msg)

app.add_middleware(AccountBoundary(_project_signin, applications=_project_applications is not None))

for middleware in secure_stack(
    app.config,
    session=(
        SessionConfig(
            secret_key=config.secret_key, cookie_name="__Host-orrery-browser", secure=True
        )
        if _project_signin is not None
        else None
    ),
    # MCP JSON-RPC clients have no browser CSRF cookie; exempt the machine face.
    csrf=CSRFConfig(
        exempt_paths=frozenset(
            {
                "/mcp",
                DOGFOOD_MCP_PATH,
                "/api/envelope/verify",
                "/api/wallet/hold",
                "/api/wallet/stripe/checkout",
                "/api/wallet/stripe/webhook",
                "/api/namespaces",
                "/api/listings/ping",
                "/oauth/register",
                "/oauth/token",
                "/oauth/revoke",
                "/oauth/authorize",
                *_DIRECT_STAR_MCP_PATHS,
                # Account handlers validate the same token after applying their smaller limits.
                *ACCOUNT_POSTS,
                *APPLICATION_POSTS,
            }
        )
    ),
    # Nonce middleware owns Content-Security-Policy so a second header
    # cannot overwrite the per-request script-src nonce.
    headers=SecurityHeadersConfig(content_security_policy=None),
):
    app.add_middleware(middleware)
app.add_middleware(_OrreryCSPNonce())
app.add_middleware(ReaderNotFound())
app.add_middleware(SkillMCPMiddleware(app))
if _project_signin is not None:
    app.add_middleware(AccountView(_project_signin))
if _project_applications is not None:
    app.add_middleware(_project_applications)


# ---------------------------------------------------------------------------
# Dogfood skills — slim /mcp + labeled /mcp/dogfood + discovery + console
# ---------------------------------------------------------------------------

_skill_registry = SkillRegistry()
for _skill in build_dogfood_skills():
    _skill_registry.add(_skill)
_dogfood_mcp = mount_orrery_skills(
    app,
    registry=_skill_registry,
    discovery_skills=build_discovery_skills(),
    call_skills=build_dogfood_call_skills(),
)
registry = _skill_registry
scores = ReliabilityStore()
mount_console(app, registry, scores=scores)

# Every Star also has a direct MCP endpoint with its canonical tool names.
# The aggregate host retains legacy aliases where flat MCP names collide.
for _definition in star_registry:
    _direct_registry = mount_direct_mcp(app, _definition, direct_star_skills[_definition.name])
    register_publisher_registry(_definition.direct_mcp_path, _direct_registry)

# ---------------------------------------------------------------------------
# Product surfaces → filesystem-routed pages (Gaze / Resolve / Stars / …)
# ---------------------------------------------------------------------------


def _star_activity_presentation() -> StarActivityPresentation:
    activity = _current_resolve_activity()
    return StarActivityPresentation(
        weekly_interest_enabled(), activity.weekly if activity is not None else None
    )


app.add_middleware(catalog_activity_cache)
app.provide(StarActivityPresentation, _star_activity_presentation)
app.mount_pages(str(PAGES_DIR))
if _project_signin is not None:
    _project_signin.mount(app)
_plume = PlumeRoutes(_ROOT / "site", loaders=project_loaders, services=sky_vitals)
if _project_applications is not None:
    _project_applications.mount(app, _plume)
app.add_loader(DictLoader(_plume.tree.catalog.sources))
app.mount("/", _plume)


@app.route("/star/{namespace}/{star}")
def canonical_star_page(request: Request, namespace: str, star: str) -> Page:
    """Human Star pages use the singular, namespaced canonical route."""
    from catalog.star_page import page_for_star

    return page_for_star(f"{namespace}/{star}", request=request)


# ---------------------------------------------------------------------------
# Public agent discovery (llms.txt, MCP well-known, robots, security)
# ---------------------------------------------------------------------------


def _orrery_origin(request: Request) -> str:
    return resolve_public_origin(configured_public_origin(), request.url)


def _discovery_json(payload: dict) -> Response:
    return Response(
        discovery_dumps(payload),
        content_type="application/json; charset=utf-8",
        headers=(
            ("Cache-Control", DISCOVERY_CACHE_CONTROL),
            ("Access-Control-Allow-Origin", DISCOVERY_CORS),
            ("X-Content-Type-Options", "nosniff"),
        ),
    )


def _discovery_text(body: str, *, content_type: str) -> Response:
    return Response(
        body if body.endswith("\n") else f"{body}\n",
        content_type=content_type,
        headers=(
            ("Cache-Control", DISCOVERY_CACHE_CONTROL),
            ("Access-Control-Allow-Origin", DISCOVERY_CORS),
            ("X-Content-Type-Options", "nosniff"),
        ),
    )


@app.route("/.well-known/mcp/server-card.json")
def mcp_server_card(request: Request) -> Response:
    return _discovery_json(server_card(_orrery_origin(request)))


@app.route("/.well-known/orrery/keys.json")
def envelope_public_keys(request: Request) -> Response:
    """JWKS-like public keys for independently verifying Star Envelopes."""
    return Response(
        discovery_dumps(public_key_set(direct_star_skills, origin=_orrery_origin(request))),
        content_type="application/json; charset=utf-8",
        headers=(
            ("Cache-Control", KEY_SET_CACHE_CONTROL),
            ("Access-Control-Allow-Origin", DISCOVERY_CORS),
            ("X-Content-Type-Options", "nosniff"),
        ),
    )


@app.route("/.well-known/orrery/agent-card.schema.json")
def agent_card_schema(request: Request) -> Response:
    """JSON Schema for versioned Agent Cards (#217)."""
    from catalog.agent_card import agent_card_json_schema

    return _discovery_json(agent_card_json_schema())


@app.route("/.well-known/mcp")
def mcp_well_known_manifest(request: Request) -> Response:
    return _discovery_json(mcp_manifest(_orrery_origin(request)))


@app.route("/.well-known/mcp.json")
def mcp_well_known_manifest_alias(request: Request) -> Response:
    # Early clients sometimes probe .json; same body as /.well-known/mcp.
    return _discovery_json(mcp_manifest(_orrery_origin(request)))


@app.route("/.well-known/security.txt")
def well_known_security(request: Request) -> Response:
    return _discovery_text(
        security_txt(_orrery_origin(request)),
        content_type="text/plain; charset=utf-8",
    )


@app.route("/.well-known/orrery/trust.json")
def trust_document(request: Request) -> Response:
    origin = _orrery_origin(request)
    return _discovery_json(
        {
            "version": 1,
            "facts": TRUST_FACTS,
            "security": f"{origin}/.well-known/security.txt",
            "keys": f"{origin}/.well-known/orrery/keys.json",
            "allowlist": f"{origin}/trust/allowlist",
        }
    )


@app.route("/sitemap.xml")
def sitemap_document(request: Request) -> Response:
    origin = _orrery_origin(request)
    urls = ("/", "/security", "/privacy", "/terms", "/contact", "/trust/allowlist", "/connect")
    body = (
        '<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{origin}{path}</loc></url>" for path in urls)
        + "</urlset>"
    )
    return Response(body, content_type="application/xml; charset=utf-8")


@app.route("/llms.txt")
def llms_document(request: Request) -> Response:
    return _discovery_text(
        llms_txt(_orrery_origin(request)),
        content_type="text/plain; charset=utf-8",
    )


@app.route("/llms-full.txt")
def llms_full_document(request: Request) -> Response:
    return _discovery_text(
        llms_full_txt(_orrery_origin(request)),
        content_type="text/plain; charset=utf-8",
    )


@app.route("/robots.txt")
def robots_document(request: Request) -> Response:
    return _discovery_text(
        robots_txt(_orrery_origin(request)),
        content_type="text/plain; charset=utf-8",
    )


# Keep the feed phases from docs/design/sky-vitals-homepage.md.
_FEED_ACTIVITY = {
    "gaze_match": ("discover", "Matching an intent"),
    "gaze_search": ("discover", "Searching the catalog"),
    "gaze_describe": ("discover", "Looking up a catalog entry"),
    "gaze_list_constellations": ("discover", "Listing constellations"),
    "coverage_check": ("discover", "Checking coverage"),
    "resolve_name": ("resolve", "Looking up a name"),
    "explain_policy": ("seal", "Requesting a policy explanation"),
    "call_star": ("call", "Requesting a tool call"),
    "read_skill": ("call", "Reading a Skill Star"),
    "run": ("call", "Requesting a run"),
    "status": ("call", "Checking run status"),
}
_FEED_NAMED_TOOLS = frozenset(
    {"resolve_name", "gaze_describe", "explain_policy", "call_star", "read_skill"}
)
_FEED_HOST_STARS = {
    "convert": ("orrery/html-to-pdf", "Calling html-to-pdf"),
    "fetch": ("orrery/world-time", "Calling world-time"),
    "source_watch_answer": ("orrery/source-watch", "Calling source-watch"),
}


def _feed_host_star(event: ToolCallEvent) -> tuple[str, str] | None:
    # Multiple direct Star mounts expose get. The host's MCP adapter supplies
    # the skill identity in the result, independently of the invocation arguments.
    if event.tool_name == "get":
        if isinstance(event.result, dict) and event.result.get("skill") == "world-time":
            return _FEED_HOST_STARS["fetch"]
        return None
    return _FEED_HOST_STARS.get(event.tool_name)


def feed_row_context(event: ToolCallEvent) -> dict[str, Any]:
    """Project an invocation to the small set of fields shown in the public feed."""
    phase, display_line = _FEED_ACTIVITY.get(event.tool_name, ("call", "Calling a tool"))
    host_star = None
    name = None
    if isinstance(event.arguments, dict):
        host_star = _feed_host_star(event)
        if host_star is not None:
            name = host_star[0]
        elif event.tool_name in _FEED_NAMED_TOOLS:
            name = event.arguments.get("name")
    else:
        display_line = "Calling a tool"

    record = CATALOG.resolve(name) if isinstance(name, str) else None
    public_record = record if record is not None and record.visibility == "public" else None
    if public_record is not None and host_star is not None:
        display_line = host_star[1]
    return {
        "phase": phase,
        "display_line": display_line,
        "star_name": public_record.name if public_record else None,
        "star_href": public_record.href if public_record else None,
        "timestamp": event.timestamp,
    }


@app.template_filter("format_call_time")
def format_call_time(timestamp: float) -> str:
    """Format a unix timestamp for the live activity feed."""
    from datetime import UTC, datetime

    return datetime.fromtimestamp(timestamp, tz=UTC).strftime("%H:%M:%S")


@app.route("/feed", referenced=True)
def feed():
    """Stream tool-call events so agent invocations appear on the landing feed."""

    async def generate():
        async for event in app.tool_events.subscribe():
            yield Fragment("_feed.html", "activity_row", **feed_row_context(event))

    return EventStream(generate())


@app.route("/api/resolve", referenced=True)
def api_resolve(request: Request) -> JSONResponse:
    """Skill DNS lookup: ``?name=`` → resolve record JSON, or 404."""
    name = (request.query.get("name") or "").strip()
    record = CATALOG.resolve(name) if name else None
    if record is None:
        return JSONResponse.from_value({"error": "not_found", "name": name}, status=404)
    denied = authorize_private_record(
        record,
        caller_from_request(request),
    )
    if denied is not None:
        return JSONResponse.from_value(denied, status=403)
    payload = record.as_dict()
    payload["public_key_url"] = key_set_url(_orrery_origin(request))
    return JSONResponse.from_value(payload)


# ---------------------------------------------------------------------------
# Coverage — public allowlist preflight for agents (#221)
# Agent Cards (#217) link here via coverage_href; card schema is out of scope.
# ---------------------------------------------------------------------------


def _coverage_query_params(request: Request) -> dict[str, str]:
    """Flatten request query values to stripped strings."""
    params: dict[str, str] = {}
    for key in request.query:
        value = request.query.get(key)
        if value is None:
            continue
        params[str(key)] = str(value).strip()
    return params


@app.route("/coverage", referenced=True)
def api_coverage_index(_request: Request) -> JSONResponse:
    """List public allowlist-gated stars and known coverage gaps."""
    return JSONResponse.from_value(coverage_index())


@app.route("/coverage/{star_or_family}/check", referenced=True)
def api_coverage_check(request: Request, star_or_family: str) -> JSONResponse:
    """Membership check: ``?{param}=…`` → ``{allowed, reason}``."""
    result = check_coverage(star_or_family, params=_coverage_query_params(request))
    status = 404 if result.get("reason") == "unknown_star" else 200
    return JSONResponse.from_value(result, status=status)


@app.route("/coverage/{star_or_family}", referenced=True)
def api_coverage_describe(_request: Request, star_or_family: str) -> JSONResponse:
    """Allowlist metadata for one public star (entries + check href)."""
    payload = describe_coverage(star_or_family)
    if payload is None:
        return JSONResponse.from_value(
            {"error": "not_found", "star": star_or_family},
            status=404,
        )
    return JSONResponse.from_value(payload)


@app.route("/api/gaze/match", referenced=True)
def api_gaze_match(request: Request) -> JSONResponse:
    """Gaze match: ``?intent=`` (+ optional ``?node=`` / ``?limit=``) → bounded hits.

    Default shortlist cap is 20; explicit ``limit`` may raise up to 100.
    Agent is the semantic router — Orrery does not force a single winner.
    """
    from catalog.gaze import clamp_gaze_limit

    intent = (request.query.get("intent") or request.query.get("q") or "").strip()
    node = (request.query.get("node") or "public").strip() or "public"
    if is_private_namespace_node(node):
        denied = authorize_private_namespace(
            node,
            caller_from_request(request),
        )
        if denied is not None:
            return JSONResponse.from_value(denied, status=403)
    raw_limit = request.query.get("limit")
    limit: int | None
    if raw_limit is None or str(raw_limit).strip() == "":
        limit = None
    else:
        try:
            limit = int(str(raw_limit).strip())
        except ValueError:
            limit = None
    cap = clamp_gaze_limit(limit)
    if node == "docs":
        hits = CATALOG.hits_for_node("docs", limit=cap)
    else:
        hits = (
            CATALOG.match(intent, node=node, limit=cap)
            if intent
            else CATALOG.hits_for_node(node, limit=cap)
        )
    return JSONResponse.from_value(
        {
            "intent": intent,
            "node": node,
            "limit": len(hits),
            "hits": [h.as_dict() for h in hits],
            "status": "ok",
            "note": "Agent is the semantic router; re-rank or filter by facets.",
        }
    )


@app.route("/api/gaze/search", referenced=True)
def api_gaze_search(request: Request) -> JSONResponse:
    """Gaze search: ``?q=`` (+ optional ``?node=`` / ``?limit=``) → bounded hits."""
    from catalog.gaze import clamp_gaze_limit

    query = (request.query.get("q") or request.query.get("query") or "").strip()
    node = (request.query.get("node") or "public").strip() or "public"
    if is_private_namespace_node(node):
        denied = authorize_private_namespace(
            node,
            caller_from_request(request),
        )
        if denied is not None:
            return JSONResponse.from_value(denied, status=403)
    raw_limit = request.query.get("limit")
    if raw_limit is None or str(raw_limit).strip() == "":
        limit = None
    else:
        try:
            limit = int(str(raw_limit).strip())
        except ValueError:
            limit = None
    cap = clamp_gaze_limit(limit)
    hits = CATALOG.search(query, node=node, limit=cap)
    return JSONResponse.from_value(
        {
            "query": query,
            "node": node,
            "limit": len(hits),
            "hits": [h.as_dict() for h in hits],
            "status": "ok",
            "note": "Agent is the semantic router; re-rank or filter by facets.",
        }
    )


@app.route("/artifacts/{artifact_id}", referenced=True)
def artifact_download(artifact_id: str) -> Response:
    """Proxy an authorized, non-expired artifact using its stored metadata."""
    try:
        delivered = get_pdf_artifacts().download(artifact_id)
    except ArtifactDeliveryUnavailable:
        return Response(
            "Artifact delivery is temporarily unavailable.",
            status=503,
            content_type="text/plain; charset=utf-8",
            headers=(("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")),
        )
    if delivered is None:
        return Response(
            "Artifact not found, expired, or not authorized.",
            status=404,
            content_type="text/plain; charset=utf-8",
            headers=(("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")),
        )
    artifact, data = delivered
    return Response(
        data,
        content_type=artifact.content_type,
        headers=(
            (
                "Content-Disposition",
                f'attachment; filename="{safe_attachment_filename(artifact.filename)}"',
            ),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ),
    )


def _commerce_fields(body: dict) -> tuple[str | None, str | None, str | None]:
    """Pull payment, price, and owner from a receipt body (catalog fallback for price)."""
    payment_id = body.get("payment_id")
    if payment_id is not None:
        payment_id = str(payment_id)
    owner_id = body.get("owner_id")
    if owner_id is not None:
        owner_id = str(owner_id)
    price = body.get("price_per_call")
    if price is None and isinstance(body.get("skill"), str):
        skill_name = body["skill"]
        record = CATALOG.resolve(skill_name) or CATALOG.resolve(f"orrery/{skill_name}")
        if record is not None:
            price = record.price_per_call
    if price is not None:
        price = str(price)
    return payment_id, price, owner_id


def _verify_row_receipt(payload: dict[str, Any]) -> bool:
    """Trust only the Row Validate identity mounted on this host."""
    mounted = direct_star_skills.get("orrery/row-validate")
    return (
        mounted is not None
        and payload.get("skill") == mounted.name
        and payload.get("tool") == "validate"
        and payload.get("version") == mounted.version
        and payload.get("key_id") == mounted.key_id
        and payload.get("alg") == "Ed25519"
        and verify_receipt(payload, skill=mounted)
    )


@app.route("/api/envelope/verify", methods=["POST"], referenced=True)
async def api_envelope_verify(request: Request) -> JSONResponse:
    """Verify a Chirp Envelope / star receipt dict (fails closed on tamper).

    Success → ledger capture (or loud stub when wallet disabled); failure → release.
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse.from_value({"verified": False, "error": "invalid_json"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"verified": False, "error": "expected_object"}, status=400)
    # Commerce metadata is not part of the Envelope wire signature.
    payload = {
        k: v for k, v in body.items() if k not in ("payment_id", "price_per_call", "owner_id")
    }
    skill = str(body["skill"]) if isinstance(body.get("skill"), str) else None
    if skill == "row-validate":
        # This free Star cannot capture or release a hold, even on verification failure.
        payment_id = price_per_call = owner_id = None
        ok = _verify_row_receipt(payload)
    else:
        payment_id, price_per_call, owner_id = _commerce_fields(body)
        ok = verify_receipt(payload)
    nonce = str(body["nonce"]) if isinstance(body.get("nonce"), str) else None
    if ok:
        commerce = charge_on_verify(
            payment_id=payment_id,
            price_per_call=price_per_call,
            skill=skill,
            nonce=nonce,
            owner_id=owner_id,
        )
    else:
        commerce = refund_on_forge(
            payment_id=payment_id,
            price_per_call=price_per_call,
            skill=skill,
            nonce=nonce,
            owner_id=owner_id,
        )
    response: dict[str, object] = {
        "verified": ok,
        "payment_id": payment_id,
        "price_per_call": price_per_call,
        "commerce": commerce,
    }
    if ok:
        sky_vitals.record_seal()
        signed_payload = payload.get("payload")
        if isinstance(signed_payload, dict):
            via = signed_payload.get("via")
            if isinstance(via, dict):
                line = via.get("line")
                sky = via.get("sky")
                if isinstance(line, str) and isinstance(sky, str):
                    response["via"] = {"line": line, "sky": sky}
    return JSONResponse.from_value(response)


@app.route("/api/sky/vitals", referenced=True)
async def api_sky_vitals(_request: Request) -> JSONResponse:
    """Public host-truth sky metrics (anonymous, no-store)."""
    return JSONResponse.from_value(
        await asyncio.to_thread(sky_vitals.snapshot),
        headers={"Cache-Control": "no-store"},
    )


@app.route("/api/wallet/hold", methods=["POST"], referenced=True)
async def api_wallet_hold(request: Request) -> JSONResponse:
    """Open an idempotent prepaid hold before a publisher call (ADR 0002)."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse.from_value({"error": "invalid_json"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"error": "expected_object"}, status=400)

    owner_id = body.get("owner_id")
    if not isinstance(owner_id, str):
        return JSONResponse.from_value({"error": "owner_id_required"}, status=400)
    payment_id = body.get("payment_id")
    if not isinstance(payment_id, str):
        return JSONResponse.from_value({"error": "payment_id_required"}, status=400)

    price_per_call = body.get("price_per_call")
    if price_per_call is not None and not isinstance(price_per_call, str):
        return JSONResponse.from_value({"error": "invalid_price_per_call"}, status=400)
    if price_per_call is None and isinstance(body.get("skill"), str):
        skill_name = body["skill"]
        record = CATALOG.resolve(skill_name) or CATALOG.resolve(f"orrery/{skill_name}")
        if record is not None:
            price_per_call = record.price_per_call
    amount_cents = body.get("amount_cents")
    if amount_cents is not None and not isinstance(amount_cents, int):
        return JSONResponse.from_value({"error": "invalid_amount_cents"}, status=400)
    skill = body.get("skill")
    if skill is not None and not isinstance(skill, str):
        return JSONResponse.from_value({"error": "invalid_skill"}, status=400)

    try:
        result = open_hold(
            owner_id=owner_id,
            payment_id=payment_id,
            price_per_call=price_per_call,
            amount_cents=amount_cents,
            skill=skill,
        )
    except WalletDisabledError:
        return JSONResponse.from_value(
            {"error": "wallet_disabled", "wallet_enabled": False},
            status=503,
        )
    except HoldRequestError as exc:
        return JSONResponse.from_value({"error": exc.code}, status=400)
    except InsufficientBalanceError as exc:
        return JSONResponse.from_value(exc.to_dict(), status=402)
    return JSONResponse.from_value(result)


@app.route("/api/wallet/stripe/checkout", methods=["POST"], referenced=True)
async def api_wallet_stripe_checkout(request: Request) -> JSONResponse:
    """Create a Stripe Checkout Session with ``metadata.owner_id`` (ADR 0003)."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse.from_value({"error": "invalid_json"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"error": "expected_object"}, status=400)
    owner_id = body.get("owner_id")
    if not isinstance(owner_id, str) or not owner_id.strip():
        return JSONResponse.from_value({"error": "owner_id_required"}, status=400)
    pack = body.get("pack")
    if pack is not None and not isinstance(pack, str):
        return JSONResponse.from_value({"error": "invalid_pack"}, status=400)
    success_url = body.get("success_url")
    if success_url is not None and not isinstance(success_url, str):
        return JSONResponse.from_value({"error": "invalid_success_url"}, status=400)
    cancel_url = body.get("cancel_url")
    if cancel_url is not None and not isinstance(cancel_url, str):
        return JSONResponse.from_value({"error": "invalid_cancel_url"}, status=400)
    try:
        session = create_checkout_session(
            owner_id=owner_id.strip(),
            pack=pack,
            success_url=success_url,
            cancel_url=cancel_url,
        )
    except ValueError as exc:
        return JSONResponse.from_value({"error": str(exc)}, status=400)
    except RuntimeError as exc:
        return JSONResponse.from_value({"error": str(exc)}, status=503)
    return JSONResponse.from_value(
        {
            "checkout_session_id": session.get("id"),
            "url": session.get("url"),
            "metadata": session.get("metadata"),
            "amount_total": session.get("amount_total"),
        }
    )


@app.route("/api/wallet/stripe/webhook", methods=["POST"], referenced=True)
async def api_wallet_stripe_webhook(request: Request) -> JSONResponse:
    """Verify Stripe webhook signature and credit the prepaid ledger once per event."""
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    status, body = handle_stripe_webhook(payload, signature_header=signature)
    return JSONResponse.from_value(body, status=status)


# ---------------------------------------------------------------------------
# OAuth 2.1 machine authentication (ADR 0013 — replaces X-Orrery-Caller)
# ---------------------------------------------------------------------------


@app.route("/.well-known/oauth-authorization-server", referenced=True)
def well_known_oauth_metadata(request: Request) -> JSONResponse:
    """RFC 8414 OAuth 2.1 authorization server metadata."""
    origin = _orrery_origin(request)
    return JSONResponse.from_value(
        {
            "issuer": origin,
            "authorization_endpoint": f"{origin}/oauth/authorize",
            "registration_endpoint": f"{origin}/oauth/register",
            "token_endpoint": f"{origin}/oauth/token",
            "revocation_endpoint": f"{origin}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["orrery"],
            "authorization_response_iss_parameter_supported": True,
        }
    )


def _protected_resource_metadata(request: Request) -> Response:
    """RFC 9728 metadata so MCP clients can find Orrery's authorization server."""
    origin = _orrery_origin(request)
    return _discovery_json(
        {
            "resource": f"{origin}/mcp",
            "authorization_servers": [origin],
            "scopes_supported": ["orrery"],
            "bearer_methods_supported": ["header"],
            "resource_name": "Orrery",
            "resource_documentation": f"{origin}/namespaces",
        }
    )


@app.route("/.well-known/oauth-protected-resource", referenced=True)
def well_known_oauth_protected_resource(request: Request) -> Response:
    return _protected_resource_metadata(request)


@app.route("/.well-known/oauth-protected-resource/mcp", referenced=True)
def well_known_oauth_protected_resource_mcp(request: Request) -> Response:
    return _protected_resource_metadata(request)


@app.route("/oauth/register", methods=["POST"], referenced=True)
async def oauth_register_client(request: Request) -> JSONResponse:
    """RFC 7591 dynamic client registration with any-port loopback support."""
    from auth.tokens import OAuthError, active_token_store

    try:
        body = await request.json()
    except Exception:
        return JSONResponse.from_value({"error": "invalid_request"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"error": "invalid_request"}, status=400)
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not all(isinstance(u, str) for u in uris):
        return JSONResponse.from_value({"error": "invalid_redirect_uri"}, status=400)
    try:
        client = active_token_store().register_client(
            str(body.get("client_name") or "orrery-client"),
            tuple(uris),
        )
    except OAuthError as exc:
        return JSONResponse.from_value(
            {"error": exc.code, "error_description": exc.description},
            status=400,
        )
    return JSONResponse.from_value(
        {
            "client_id": client.client_id,
            "client_name": client.client_name,
            "redirect_uris": list(client.redirect_uris),
            "token_endpoint_auth_method": "none",
        },
        status=201,
    )


async def _oauth_request_body(request: Request) -> dict | None:
    """Token and revocation requests are form-encoded per OAuth, or JSON."""
    from urllib.parse import parse_qs

    content_type = (request.content_type or "").lower()
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception:
            return None
        return body if isinstance(body, dict) else None
    try:
        raw = await request.body()
        if len(raw) > 8192:
            return None
        fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=20)
    except Exception:
        return None
    if any(len(v) != 1 for v in fields.values()):
        return None
    return {k: v[0] for k, v in fields.items()}


@app.route("/oauth/token", methods=["POST"], referenced=True)
async def oauth_token_endpoint(request: Request) -> JSONResponse:
    """OAuth 2.1 token endpoint: PKCE S256 code exchange and rotating refresh."""
    from auth.tokens import OAuthError, active_token_store

    body = await _oauth_request_body(request)
    if body is None:
        return JSONResponse.from_value({"error": "invalid_request"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"error": "invalid_request"}, status=400)
    grant_type = str(body.get("grant_type") or "").strip()
    store = active_token_store()
    try:
        if grant_type == "authorization_code":
            pair = store.exchange_authorization_code(
                code=str(body.get("code") or ""),
                client_id=str(body.get("client_id") or ""),
                redirect_uri=str(body.get("redirect_uri") or ""),
                code_verifier=str(body.get("code_verifier") or ""),
            )
        elif grant_type == "refresh_token":
            pair = store.rotate_refresh_token(
                str(body.get("refresh_token") or ""),
                client_id=str(body["client_id"]) if body.get("client_id") else None,
            )
        else:
            raise OAuthError("unsupported_grant_type", f"Unsupported grant_type: {grant_type}")
    except OAuthError as exc:
        return JSONResponse.from_value(
            {"error": exc.code, "error_description": exc.description},
            status=400,
        )
    return JSONResponse.from_value(
        {
            "access_token": pair.access_token,
            "refresh_token": pair.refresh_token,
            "token_type": pair.token_type,
            "expires_in": pair.expires_in,
            "scope": pair.scope,
        }
    )


@app.route("/oauth/revoke", methods=["POST"], referenced=True)
async def oauth_revoke_endpoint(request: Request) -> JSONResponse:
    """RFC 7009 token revocation (revokes the token family)."""
    from auth.tokens import active_token_store

    body = await _oauth_request_body(request)
    if body is None:
        return JSONResponse.from_value({"error": "invalid_request"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"error": "invalid_request"}, status=400)
    raw = str(body.get("token") or "").strip()
    if raw:
        active_token_store().revoke_token(raw)
    return JSONResponse.from_value({"revoked": True}, status=200)


def _oauth_page(result: tuple) -> Response:
    from html import escape

    context, status, cookies = result
    ctx = context.context if hasattr(context, "context") else {}
    heading = escape(str(ctx.get("heading", "")))
    message = escape(str(ctx.get("message", "")))
    txn = escape(str(ctx.get("txn", "")))
    body = [
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>Connect to Orrery</title>",
        '<link rel="stylesheet" href="/static/css/tokens.css">',
        '<link rel="stylesheet" href="/static/css/base.css">',
        '<link rel="stylesheet" href="/static/css/account-pages.css">',
        '</head><body><main class="account-page">',
        f'<header class="account-heading"><h1>{heading}</h1>',
    ]
    if message:
        body.append(f"<p>{message}</p>")
    body.append("</header>")
    if txn:
        client_name = escape(str(ctx.get("client_name", "")))
        redirect_host = escape(str(ctx.get("redirect_host", "")))
        body.append(
            '<section class="account-panel">'
            f"<h2>{client_name}</h2>"
            f"<p>This app wants to connect to Orrery as you. After you approve, it returns to "
            f"<code>{redirect_host}</code>. Only continue if you started this from that app.</p>"
        )
        if ctx.get("signed_in"):
            caller = escape(str(ctx.get("caller_id", "")))
            body.append(
                "<p>Signed in with GitHub. Your caller ID is "
                f"<code>{caller}</code>. A namespace owner can add this ID to their caller "
                "allowlist to let you read their private namespace.</p>"
                f'<form class="account-form" method="post" action="/oauth/authorize">'
                f'<input type="hidden" name="txn" value="{txn}">'
                '<div class="account-actions">'
                '<button class="btn" type="submit" name="decision" value="approve">'
                "Allow access</button>"
                '<button type="submit" name="decision" value="deny">Cancel</button>'
                "</div></form>"
            )
        elif ctx.get("signin_available"):
            body.append(
                "<p>Sign in with GitHub to continue. Orrery uses your GitHub account only "
                "to identify you.</p>"
                f'<form class="account-form" method="post" action="/oauth/authorize">'
                f'<input type="hidden" name="txn" value="{txn}">'
                '<div class="account-actions">'
                '<button class="btn" type="submit" name="decision" value="signin">'
                "Sign in with GitHub</button>"
                '<button type="submit" name="decision" value="deny">Cancel</button>'
                "</div></form>"
            )
        else:
            body.append(
                "<p>GitHub sign-in is not available on this Orrery host, so this app cannot "
                "be connected here.</p>"
                f'<form class="account-form" method="post" action="/oauth/authorize">'
                f'<input type="hidden" name="txn" value="{txn}">'
                '<div class="account-actions">'
                '<button type="submit" name="decision" value="deny">Cancel</button>'
                "</div></form>"
            )
        body.append("</section>")
    body.append("</main></body></html>")
    return Response(
        "".join(body),
        status=status,
        content_type="text/html; charset=utf-8",
        headers=(
            ("Cache-Control", "no-store"),
            ("Referrer-Policy", "same-origin"),
            *(("Set-Cookie", cookie) for cookie in cookies),
        ),
    )


def _signin_available(request: Request) -> bool:
    return _project_signin is not None and _project_signin.available(request)


@app.route("/oauth/authorize", methods=["GET"], referenced=True)
async def oauth_authorize_start(request: Request) -> Response:
    from auth.authorize import authorize_start, error_page, redirect_response, session_for

    origin = _orrery_origin(request)
    session = await session_for(request, _project_signin)
    result = await authorize_start(request, origin, session, _signin_available(request))
    if isinstance(result, tuple) and result and result[0] == "redirect":
        return redirect_response(result[1])
    if isinstance(result, tuple):
        return _oauth_page(result)
    return _oauth_page(error_page("The request could not be completed."))


@app.route("/oauth/consent", methods=["GET"], referenced=True)
async def oauth_consent_resume(request: Request) -> Response:
    import asyncio

    from auth.authorize import consent_page, error_page, same_browser, session_for
    from auth.pending import PENDING_COOKIE, active_pending_store
    from auth.tokens import token_digest

    secret = request.cookies.get(PENDING_COOKIE) or ""
    pending = None
    if secret:
        pending = await asyncio.to_thread(
            active_pending_store().latest_for_browser, token_digest(secret)
        )
    if pending is None or not same_browser(request, pending):
        return _oauth_page(error_page("This sign-in link has expired. Start again from your app."))
    session = await session_for(request, _project_signin)
    return _oauth_page(consent_page(pending, session, _signin_available(request)))


@app.route("/oauth/authorize", methods=["POST"], referenced=True)
async def oauth_authorize_decision(request: Request) -> Response:
    import asyncio

    from auth.authorize import (
        caller_id_for_github,
        clear_cookie,
        client_redirect,
        consent_page,
        cross_site,
        error_page,
        read_form,
        redirect_response,
        same_browser,
        session_for,
    )
    from auth.pending import PENDING_COOKIE, RETURN_COOKIE, active_pending_store, new_pending_secret
    from auth.tokens import active_token_store, token_digest

    origin = _orrery_origin(request)
    if cross_site(request, origin):
        return _oauth_page(error_page("Cross-site request refused.", 403))
    try:
        form = await read_form(request)
    except ValueError:
        return _oauth_page(error_page("Invalid form."))
    txn_id = form.get("txn", "")
    pending_store = active_pending_store()
    pending = await asyncio.to_thread(pending_store.get, txn_id) if txn_id else None
    if pending is None or pending.decided:
        return _oauth_page(error_page("This sign-in link has expired. Start again from your app."))
    if not same_browser(request, pending):
        return _oauth_page(
            error_page(
                "This sign-in was started in a different browser. Start again from your app.",
                403,
            )
        )
    decision = form.get("decision", "")
    if decision == "signin":
        if not _signin_available(request):
            session = await session_for(request, _project_signin)
            return _oauth_page(consent_page(pending, session, False))
        authorization = await asyncio.to_thread(_project_signin.oauth.begin)
        return_token = new_pending_secret()
        await asyncio.to_thread(
            pending_store.put_return, token_digest(return_token), pending.txn_id
        )
        return redirect_response(
            authorization.location,
            authorization.cookie_header,
            f"{RETURN_COOKIE}={return_token}; Path=/; Max-Age=600; Secure; HttpOnly; SameSite=Lax",
        )
    claimed = await asyncio.to_thread(pending_store.claim, txn_id)
    if claimed is None:
        return _oauth_page(error_page("This sign-in link has expired. Start again from your app."))
    clear = clear_cookie(PENDING_COOKIE)
    if decision != "approve":
        await asyncio.to_thread(pending_store.delete, txn_id)
        return redirect_response(
            client_redirect(claimed, origin, error="access_denied"),
            clear,
        )
    session = await session_for(request, _project_signin)
    if session is None:
        return _oauth_page(
            error_page("Sign in with GitHub before allowing access.", 401),
        )
    subject = session.identity.subject
    code = await asyncio.to_thread(
        active_token_store().create_authorization_code,
        client_id=claimed.client_id,
        redirect_uri=claimed.redirect_uri,
        code_challenge=claimed.code_challenge,
        caller_id=caller_id_for_github(subject),
        subject=subject,
        scopes=("orrery",),
    )
    await asyncio.to_thread(pending_store.delete, txn_id)
    return redirect_response(client_redirect(claimed, origin, code=code), clear)


@app.route("/api/namespaces", methods=["POST"], referenced=True)
async def api_create_namespace(request: Request) -> JSONResponse:
    """Provision a private namespace id for gaze/resolve scoping (#29 / #382)."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse.from_value({"error": "invalid_json"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"error": "expected_object"}, status=400)
    raw_id = body.get("id")
    if not isinstance(raw_id, str):
        return JSONResponse.from_value({"error": "id_required"}, status=400)
    try:
        result = provision_namespace(
            raw_id,
            catalog=CATALOG,
            retention_days=body.get("retention_days"),
            caller_allowlist=body.get("caller_allowlist"),
        )
    except ProvisionError as exc:
        return JSONResponse.from_value({"error": exc.code}, status=400)
    return JSONResponse.from_value(result, status=201)


@app.route("/api/listings/ping", methods=["POST"], referenced=True)
async def api_listings_ping(request: Request) -> JSONResponse:
    """Fetch one submitted listing URL and land it in ``new/`` (ADR 0012)."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse.from_value({"error": "invalid_json"}, status=400)
    if not isinstance(body, dict):
        return JSONResponse.from_value({"error": "expected_object"}, status=400)
    url = body.get("url")
    if not isinstance(url, str):
        return JSONResponse.from_value({"error": "url_required"}, status=400)
    try:
        record = ping_listing(url)
    except ListingError as exc:
        return JSONResponse.from_value({"error": exc.code}, status=400)
    return JSONResponse.from_value(
        {
            "name": record.name,
            "claimed_name": record.claimed_name,
            "index_tier": record.index_tier,
            "endpoint": record.endpoint,
            "oracle_ok": record.oracle_ok,
            "content_digest": record.content_digest,
        },
        status=201,
    )


# Publish-oracle dogfood: seed Skill DNS, then check → freeze → smoke with
# per-skill score slices. Skip with ORRERY_SKIP_PUBLISH=1 (async pytest).
# L1 (#117): every public star package must ship a non-empty CORPUS unless skip.
_publish_receipt = None
_corpus_ok = corpus_ok_by_star(star_registry)
boot_durable_listings()
load_allowlist_fixtures()
if os.environ.get("ORRERY_SKIP_PUBLISH", "").strip() not in ("1", "true", "True"):
    validate_public_star_corpora(star_registry)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # Public stars must exist before gaze/resolve smoke prompts run.
        refresh_catalog(star_registry, direct_star_skills, receipt=None)
        _publish_receipt = run_dogfood_publish_gate(
            app,
            DOGFOOD_CORPUS,
            dogfood_registry=_dogfood_mcp,
            answer_fn=render_faithful_answer,
        )
        if _publish_receipt.smoke is not None:
            record_skill_scores_from_registry(scores, _publish_receipt.smoke, registry)

configure_oracle(receipt=_publish_receipt, scores=scores, corpus_ok=_corpus_ok)
# Re-sync digests / oracle_ok (and seed stars when publish was skipped).
refresh_catalog(star_registry, direct_star_skills, receipt=_publish_receipt)


if __name__ == "__main__":
    from serving.host import activity_host

    with activity_host(enabled=not config.debug):
        if _project_signin is None:
            app.run()
        else:
            run_account_host(app)
