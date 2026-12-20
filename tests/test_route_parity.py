"""Check the host registrations and response contracts in route-parity.md."""

import json
import re
from collections import Counter

import pytest
from chirp.testing import TestClient

pytestmark = pytest.mark.issue(561)

# Plumbing routes are exercised below or by their dedicated API suites.
PLUME_ROUTES = {
    "/",
    "/contact",
    "/for-harnesses",
    "/how-it-works",
    "/pricing",
    "/privacy",
    "/projects",
    "/projects/account",
    "/projects/apply",
    "/projects/review",
    "/projects/{namespace}",
    "/receipts",
    "/security",
    "/terms",
    "/trust/allowlist",
}
CHIRP_PAGES = {
    "/connect",
    "/constellations",
    "/gaze",
    "/namespaces",
    "/product",
    "/resolve",
    "/stars",
    "/wallet",
    "/wallet/top-up",
}
HTML = {"Accept": "text/html"}
DETAIL = "/star/orrery/world-time"


@pytest.fixture(autouse=True)
def disable_account_routes(monkeypatch):
    monkeypatch.setenv("ORRERY_PROJECT_SIGNIN", "0")
    monkeypatch.setenv("ORRERY_PROJECT_APPLICATIONS", "0")


async def test_route_registration_has_one_owner_per_method_and_path(example_app):
    async with TestClient(example_app):
        # Chirp rejects duplicate methods and parameter shapes when it freezes.
        routes = example_app._router.route_table
    keys = Counter((method, route.path) for route in routes for method in route.methods)
    assert {key: count for key, count in keys.items() if count > 1} == {}
    assert {route.path for route in routes if (route.name or "").startswith("plume.route.")} == (
        PLUME_ROUTES
    )
    filesystem_gets = {
        route.path for route in routes if "GET" in route.methods and route.page_source_handler
    }
    assert filesystem_gets == CHIRP_PAGES | {"/receipts/check"}
    by_path = {route.path: route for route in routes if "GET" in route.methods}
    assert by_path["/star/{namespace}/{star}"].handler.__name__ == "canonical_star_page"
    for path in ("/console", "/console/{skill_name}"):
        assert by_path[path].handler.__module__ == "chirp.skill.console"
    for path in ("/namespaces", "/wallet/top-up", "/receipts/check"):
        assert keys["POST", path] == 1


async def test_public_documents_render_both_layouts_and_request_nonce(example_app):
    # Account pages are guarded registrations with a different response contract.
    gated = {"/projects/account", "/projects/apply", "/projects/review"}
    public = (PLUME_ROUTES - gated - {"/projects/{namespace}"}) | CHIRP_PAGES | {
        "/projects/orrery", DETAIL, "/stars?name=orrery/world-time",
        "/stars?view=map", "/constellations?name=orrery/board-memo",
    }
    async with TestClient(example_app) as client:
        nonces = set()
        for path in sorted(public | {"/missing-route-parity-page"}):
            response = await client.get(path, headers=HTML)
            expected = 404 if path == "/missing-route-parity-page" else 200
            assert response.status == expected, path
            assert response.content_type.startswith("text/html"), path
            assert "<!doctype html>" in response.text.lower(), path
            assert response.text.count("<h1") == 1, path
            assert 'aria-label="Primary"' in response.text, path
            assert 'aria-label="Legal and contact"' in response.text, path
            assert 'href="/static/mark.svg"' in response.text, path

            policy = response.header("Content-Security-Policy", "")
            nonce = re.search(r"'nonce-([^']+)'", policy)
            assert nonce and "frame-ancestors 'none'" in policy, path
            script_nonces = re.findall(r'<script[^>]+nonce="([^"]+)"', response.text)
            assert set(script_nonces) <= {nonce[1]}, path
            if expected == 200:
                assert script_nonces, path
            assert nonce[1] not in nonces
            nonces.add(nonce[1])

        for path in gated:
            response = await client.get(path, headers=HTML)
            assert response.status == 404, path
            assert "reader-error-heading" not in response.text, path

        for path in ("/console", "/console/gaze"):
            response = await client.get(path, headers=HTML)
            assert response.status == 200 and response.content_type.startswith("text/html"), path
            assert "<h1" in response.text, path


async def test_fragments_use_their_own_layout_contract(example_app):
    async with TestClient(example_app) as client:
        plume = {
            **HTML,
            "HX-Request": "true",
            "HX-Target": "plume-slot-0",
            "HX-Current-URL": "http://test/",
        }
        page = await client.get("/projects", headers=plume)
        assert page.status == 200
        assert "plume-nav-0" in page.text and 'hx-swap-oob="true"' in page.text
        assert "<!doctype html>" not in page.text.lower()
        history = await client.get(
            "/projects", headers={**plume, "HX-History-Restore-Request": "true"}
        )
        assert history.status == 200
        assert "<!doctype html>" in history.text.lower()
        assert 'href="/projects" aria-current="page"' in history.text

        gaze = await client.get(
            "/_frag/gaze?_b=hits&intent=world-time", headers={**HTML, "HX-Request": "true"}
        )
        assert gaze.status == 200
        assert "<!doctype html>" not in gaze.text.lower()
        assert DETAIL in gaze.text


async def test_machine_discovery_and_errors_keep_their_response_contract(example_app):
    paths = {
        "/health": "text/plain",
        "/skills": "application/json",
        "/.well-known/mcp": "application/json",
        "/.well-known/mcp.json": "application/json",
        "/.well-known/mcp/server-card.json": "application/json",
        "/.well-known/orrery/keys.json": "application/json",
        "/.well-known/orrery/agent-card.schema.json": "application/json",
        "/.well-known/orrery/trust.json": "application/json",
        "/.well-known/security.txt": "text/plain",
        "/llms.txt": "text/plain",
        "/llms-full.txt": "text/plain",
        "/robots.txt": "text/plain",
        "/sitemap.xml": "application/xml",
        "/receipts/check": "application/json",
    }
    async with TestClient(example_app) as client:
        for path, media in paths.items():
            response = await client.get(path, headers=HTML)
            assert response.status == 200, path
            assert response.content_type.startswith(media), (path, response.content_type)

        for path in ("/resolve", "/api/resolve"):
            miss = await client.get(f"{path}?name=example/no-such-star", headers=HTML)
            assert miss.status == 404
            assert miss.content_type.startswith("application/json")
            assert json.loads(miss.text) == {"error": "not_found", "name": "example/no-such-star"}

        for path, status in (
            ("/api/unknown", 404),
            ("/artifacts/missing", 404),
            ("/static/missing", 404),
            ("/stars/world-time/mcp", 405),
        ):
            miss = await client.get(path, headers=HTML)
            assert miss.status == status, path
            assert "reader-error-heading" not in miss.text, path
