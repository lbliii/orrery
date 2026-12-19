"""Public trust pages retain their routes and machine references (#608)."""

from __future__ import annotations

import pytest
from chirp.testing import TestClient

from discovery import GITHUB_REPO, SECURITY_CONTACT, SUPPORT_CONTACT

pytestmark = pytest.mark.issue(608)


async def test_direct_trust_routes_use_shared_plume_shell(example_app) -> None:
    pages = {
        "/contact": "Contact",
        "/privacy": "Privacy and retention",
        "/security": "Security",
        "/terms": "Public endpoint terms",
        "/trust/allowlist": "Network allowlisting",
    }
    async with TestClient(example_app) as client:
        for path, heading in pages.items():
            result = await client.get(path)
            assert result.status == 200
            assert f"<h1>{heading}</h1>" in result.text
            assert '<article class="trust-page">' in result.text
            assert 'href="/static/css/trust-pages.css"' in result.text
            assert 'aria-label="Primary"' in result.text
            assert 'aria-label="Legal and contact"' in result.text
            for footer_path in ("/contact", "/privacy", "/security", "/terms"):
                assert f'href="{footer_path}"' in result.text


async def test_disclosure_links_and_machine_references(example_app, monkeypatch) -> None:
    origin = "https://mcp.example.test"
    monkeypatch.setenv("ORRERY_PUBLIC_ORIGIN", f"{origin}/")
    async with TestClient(example_app) as client:
        contact = await client.get("/contact")
        assert contact.status == 200
        assert f'href="{SUPPORT_CONTACT}"' in contact.text
        assert f'href="{SECURITY_CONTACT}"' in contact.text
        assert 'href="/trust/allowlist"' in contact.text

        security = await client.get("/security")
        assert security.status == 200
        assert f'href="{SECURITY_CONTACT}"' in security.text
        assert f'href="{GITHUB_REPO}/issues"' in security.text
        assert 'href="/.well-known/security.txt"' in security.text

        network = await client.get("/trust/allowlist")
        assert network.status == 200
        assert f"<code>{origin}</code>" in network.text
        assert "HTTPS/TCP 443" in network.text
        assert "Separate publisher endpoints" in network.text
        assert 'href="/resolve"' in network.text

        for path in (
            "/.well-known/orrery/keys.json",
            "/.well-known/security.txt",
            "/.well-known/mcp/server-card.json",
        ):
            assert f'href="{path}"' in network.text
            assert (await client.get(path)).status == 200

        policy = await client.get("/.well-known/security.txt")
        assert f"Contact: {SECURITY_CONTACT}" in policy.text
        assert f"Policy: {origin}/security" in policy.text


async def test_network_origin_fallbacks(example_app, monkeypatch) -> None:
    monkeypatch.delenv("ORRERY_PUBLIC_ORIGIN", raising=False)
    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    async with TestClient(example_app) as client:
        default = await client.get("/trust/allowlist", headers={"Host": "unrelated.example.test"})
        assert default.status == 200
        assert "<code>https://orrery.lol</code>" in default.text

        monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "railway.example.test")
        railway = await client.get("/trust/allowlist")
        assert railway.status == 200
        assert "<code>https://railway.example.test</code>" in railway.text
