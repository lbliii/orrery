"""Reader documents and the unchanged machine surfaces around them."""

import json
import re
from dataclasses import replace

import pytest
from chirp.testing import TestClient

from auth import issue_caller_token, reset_token_store
from catalog import CATALOG, ResolveRecord
from namespaces import store as namespace_store

pytestmark = pytest.mark.issue(617)

HTML = {"Accept": "text/html"}
HEADING = '<h1 id="reader-error-heading">Page not found</h1>'
MISSING_NAME = "example/does-not-exist"


@pytest.fixture(autouse=True)
def disable_account_routes(monkeypatch):
    monkeypatch.setenv("ORRERY_PROJECT_SIGNIN", "0")
    monkeypatch.setenv("ORRERY_PROJECT_APPLICATIONS", "0")


async def test_reader_misses_use_the_same_public_document(example_app):
    async with TestClient(example_app) as client:
        for path in (
            "/outdated-page?name=reader-input",
            f"/star/{MISSING_NAME}",
            "/star/example/mcp",
            f"/stars?name={MISSING_NAME}",
            f"/constellations?name={MISSING_NAME}",
            "/projects/outdated-project",
        ):
            response = await client.get(path, headers=HTML)
            assert response.status == 404, path
            assert response.content_type == "text/html; charset=utf-8"
            assert response.header("Cache-Control") == "no-store"
            vary = {field.strip() for field in response.header("Vary", "").split(",")}
            assert {"Accept", "HX-Request"} <= vary
            if path.startswith("/projects/"):
                assert {"HX-Target", "HX-Current-URL"} <= vary
            assert response.text.count("<h1") == 1
            assert HEADING in response.text
            assert 'aria-label="Primary"' in response.text
            assert 'href="/stars">Browse Stars</a>' in response.text
            assert 'href="/projects">Find a project' in response.text
            assert all(
                fragment not in response.text
                for fragment in (MISSING_NAME, "outdated-page", "reader-input", "outdated-project")
            )

            policy = response.header("Content-Security-Policy", "")
            nonce = re.search(r"'nonce-([^']+)'", policy)
            assert nonce and "frame-ancestors 'none'" in policy
            script_nonces = re.findall(r'<script[^>]+nonce="([^"]+)"', response.text)
            assert set(script_nonces) <= {nonce[1]}
            assert response.header("X-Content-Type-Options") == "nosniff"


async def test_denied_records_have_the_same_recovery_as_missing_records(example_app, monkeypatch):
    reset_token_store()
    monkeypatch.setattr(namespace_store, "_configured", namespace_store.InMemoryNamespaceStore())
    namespace_store.register_namespace("example", caller_allowlist=("agent:test",))
    private = ResolveRecord(
        name="example/restricted-star",
        endpoint="mcp://example.invalid/restricted-endpoint",
        content_digest="sha256:" + "0" * 64,
        description="Restricted fixture description",
        visibility="private",
    )
    constellation = replace(private, name="example/restricted-constellation", kind="constellation")

    async with TestClient(example_app) as client:
        records = CATALOG.all()
        CATALOG.reload((*records, private, constellation))
        try:
            for route, denied_name in (
                ("/star/{}", private.name),
                ("/stars?name={}", private.name),
                ("/constellations?name={}", constellation.name),
            ):
                denied = await client.get(route.format(denied_name), headers=HTML)
                absent = await client.get(route.format(MISSING_NAME), headers=HTML)
                assert denied.status == absent.status == 404
                assert HEADING in denied.text
                assert re.sub(r'nonce="[^"]+"', "", denied.text) == re.sub(
                    r'nonce="[^"]+"', "", absent.text
                )
                assert all(
                    value not in denied.text
                    for value in (denied_name, private.endpoint, private.description)
                )

            allowed = await client.get(
                private.href,
                headers={
                    **HTML,
                    "Authorization": f"Bearer {issue_caller_token('agent:test').access_token}",
                },
            )
            assert allowed.status == 200
            assert private.name in allowed.text
        finally:
            CATALOG.reload(records)


async def test_machine_account_and_fragment_misses_keep_their_responses(example_app):
    async with TestClient(example_app) as client:
        for route in ("/resolve", "/api/resolve"):
            resolve = await client.get(f"{route}?name={MISSING_NAME}", headers=HTML)
            assert resolve.status == 404
            assert resolve.content_type.startswith("application/json")
            assert json.loads(resolve.text) == {"error": "not_found", "name": MISSING_NAME}

        for route, status in (
            ("/api/unknown", 404),
            ("/mcp/unknown", 404),
            ("/stars/unknown/mcp", 404),
            ("/stars/world-time/mcp", 405),
            ("/artifacts/unknown", 404),
            ("/static/unknown", 404),
            ("/missing.css", 404),
            ("/console/unknown", 404),
            ("/admin/unknown", 404),
            ("/projects/account", 404),
            ("/projects/apply", 404),
            ("/projects/review/unknown", 404),
            (f"/_frag/star/{MISSING_NAME}?_b=content", 404),
        ):
            response = await client.get(route, headers=HTML)
            assert response.status == status, route
            assert HEADING not in response.text, route

        for headers in (
            {},
            {"Accept": "application/json, */*"},
            {"Accept": "text/html;q=0, */*"},
            {**HTML, "Sec-Fetch-Dest": "empty"},
            {**HTML, "HX-History-Restore-Request": "true"},
        ):
            response = await client.get(f"/star/{MISSING_NAME}", headers=headers)
            assert response.status == 404
            assert HEADING not in response.text

        fragment = await client.get(f"/star/{MISSING_NAME}", headers={**HTML, "HX-Request": "true"})
        assert fragment.status == 404
        assert 'class="chirp-error"' in fragment.text
        assert fragment.header("HX-Retarget") == "#chirp-error"
        plume_fragment = await client.get(
            "/projects/outdated-project", headers={**HTML, "HX-Request": "true"}
        )
        assert plume_fragment.status == 404
        assert HEADING not in plume_fragment.text
        post = await client.post("/outdated-page", headers=HTML)
        assert post.status == 403 and HEADING not in post.text
        options = await client.request("OPTIONS", "/outdated-page", headers=HTML)
        assert options.status == 404 and HEADING not in options.text
        head = await client.request("HEAD", "/outdated-page", headers=HTML)
        assert head.status == 404 and head.header("Content-Security-Policy") is None


async def test_reader_recovery_does_not_replace_server_errors(example_app):
    @example_app.route("/projects/reader-error-fixture")
    def broken_project():
        raise RuntimeError("Reader error server fixture")

    async with TestClient(example_app) as client:
        response = await client.get("/projects/reader-error-fixture", headers=HTML)
        assert response.status == 500
        assert HEADING not in response.text
