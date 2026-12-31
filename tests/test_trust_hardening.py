"""Trust hardening tests (ADR 0013 / ADR 0012): OAuth 2.1, Postgres namespaces, proof of control."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from chirp.testing import TestClient

from auth import (
    Actor,
    InMemoryTokenStore,
    Resource,
    authorize,
    is_valid_redirect_uri,
    issue_caller_token,
    pkce_s256_challenge,
    reset_token_store,
    token_digest,
)
from auth.tokens import OAuthError
from listings.ping import ping_listing
from listings.schema import (
    ListingError,
    dns_txt_proof_host,
    proof_token_for,
    verify_proof_of_control,
    well_known_proof_url,
)
from listings.store import InMemoryListingStore
from namespaces import (
    InMemoryNamespaceStore,
    Namespace,
    PostgresNamespaceStore,
    configure_namespace_store,
    reset_namespace_store,
)


@pytest.fixture(autouse=True)
def _clean_stores():
    reset_token_store()
    reset_namespace_store()
    yield
    reset_token_store()
    reset_namespace_store()


def test_oauth_dcr_pkce_rotation_and_reuse_revocation() -> None:
    store = InMemoryTokenStore()
    assert is_valid_redirect_uri("http://127.0.0.1:49152/callback")
    assert is_valid_redirect_uri("http://localhost:8080/cb")
    assert is_valid_redirect_uri("https://app.example.com/cb")
    assert not is_valid_redirect_uri("http://evil.example.com/cb")
    assert not is_valid_redirect_uri("https://app.example.com/cb#frag")

    client = store.register_client("codex-cli", ("http://127.0.0.1:54321/cb",))
    verifier = "verifier-secret-value-0123456789abcdef"
    challenge = pkce_s256_challenge(verifier)
    code = store.create_authorization_code(
        client_id=client.client_id,
        redirect_uri="http://127.0.0.1:54321/cb",
        code_challenge=challenge,
        caller_id="agent:codex",
        subject="gh:12345",
    )
    with pytest.raises(OAuthError):
        store.exchange_authorization_code(
            code=code,
            client_id=client.client_id,
            redirect_uri="http://127.0.0.1:54321/cb",
            code_verifier="wrong-verifier",
        )
    pair1 = store.exchange_authorization_code(
        code=code,
        client_id=client.client_id,
        redirect_uri="http://127.0.0.1:54321/cb",
        code_verifier=verifier,
    )
    assert pair1.access_token not in store._tokens
    assert token_digest(pair1.access_token) in store._tokens
    actor = store.verify_access_token(pair1.access_token)
    assert actor is not None and actor.caller_id == "agent:codex"

    pair2 = store.rotate_refresh_token(pair1.refresh_token, client_id=client.client_id)
    assert pair2.access_token != pair1.access_token
    assert store.verify_access_token(pair2.access_token) is not None

    with pytest.raises(OAuthError):
        store.rotate_refresh_token(pair1.refresh_token, client_id=client.client_id)
    assert store.verify_access_token(pair1.access_token) is None
    assert store.verify_access_token(pair2.access_token) is None


async def test_oauth_http_endpoints_and_spoofed_header_rejected(example_app) -> None:
    async with TestClient(example_app) as client:
        meta = await client.get("/.well-known/oauth-authorization-server")
        assert meta.status == 200
        assert "S256" in json.loads(meta.text)["code_challenge_methods_supported"]

        reg = await client.post(
            "/oauth/register",
            json={"client_name": "codex", "redirect_uris": ["http://127.0.0.1:41234/cb"]},
        )
        assert reg.status == 201
        client_id = json.loads(reg.text)["client_id"]
        assert client_id.startswith("orr_cli_")

        await client.post(
            "/api/namespaces",
            json={"id": "acme", "caller_allowlist": ["agent:deploy"]},
        )
        spoofed = await client.get(
            "/api/resolve?name=acme/release-gate",
            headers={"X-Orrery-Caller": "agent:deploy"},
        )
        assert spoofed.status == 403

        pair = issue_caller_token("agent:deploy")
        allowed = await client.get(
            "/api/resolve?name=acme/release-gate",
            headers={"Authorization": f"Bearer {pair.access_token}"},
        )
        assert allowed.status == 200

        rev = await client.post("/oauth/revoke", json={"token": pair.access_token})
        assert rev.status == 200
        after_revoke = await client.get(
            "/api/resolve?name=acme/release-gate",
            headers={"Authorization": f"Bearer {pair.access_token}"},
        )
        assert after_revoke.status == 403


def test_authorize_unified_gate() -> None:
    active = Actor(caller_id="agent:deploy", subject="u1", role="user", status="active")
    suspended = Actor(caller_id="agent:deploy", subject="u1", role="user", status="suspended")
    admin = Actor(caller_id="agent:admin", subject="u2", role="admin", status="active")
    res = Resource(namespace="acme", allowed_callers=("agent:deploy",))

    assert authorize(active, "read", res).ok is True
    assert authorize(None, "read", res).ok is False
    assert authorize(suspended, "read", res).ok is False
    assert authorize(active, "admin").ok is False
    assert authorize(admin, "admin").ok is True


class _FakeCursor:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None, rowcount: int = 0) -> None:
        self._rows = rows or []
        self.rowcount = rowcount

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _FakePgConn:
    def __init__(self, backing: dict[str, tuple[Any, ...]]) -> None:
        self._backing = backing

    def __enter__(self) -> _FakePgConn:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def commit(self) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCursor:
        stmt = " ".join(sql.split()).upper()
        if stmt.startswith("CREATE TABLE"):
            return _FakeCursor()
        if stmt.startswith("INSERT INTO ORRERY_NAMESPACES"):
            ns_id, created_at, retention_days, allowlist = params
            raw_allow = allowlist.obj if hasattr(allowlist, "obj") else allowlist
            self._backing[ns_id] = (ns_id, created_at, retention_days, list(raw_allow))
            return _FakeCursor(rowcount=1)
        if stmt.startswith("SELECT ID, CREATED_AT") and "WHERE ID = %S" in stmt:
            row = self._backing.get(params[0])
            return _FakeCursor([row] if row else [])
        if stmt.startswith("SELECT ID, CREATED_AT") and "ORDER BY ID" in stmt:
            return _FakeCursor([self._backing[k] for k in sorted(self._backing)])
        if stmt.startswith("DELETE FROM ORRERY_NAMESPACES WHERE ID"):
            existed = params[0] in self._backing
            self._backing.pop(params[0], None)
            return _FakeCursor(rowcount=1 if existed else 0)
        if stmt.startswith("DELETE FROM ORRERY_NAMESPACES"):
            n = len(self._backing)
            self._backing.clear()
            return _FakeCursor(rowcount=n)
        raise AssertionError(f"Unexpected SQL: {sql}")


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_namespace_store_contract(backend: str) -> None:
    if backend == "memory":
        store: Any = InMemoryNamespaceStore()
    else:
        backing: dict[str, tuple[Any, ...]] = {}
        store = PostgresNamespaceStore(
            "postgresql://test/orrery",
            connect=lambda _url, **_kw: _FakePgConn(backing),
        )
    configure_namespace_store(store)
    now = datetime.now(tz=UTC)
    ns = Namespace(id="acme", created_at=now, retention_days=45, caller_allowlist=("agent:ci",))
    store.put(ns)
    got = store.get("ACME")
    assert got is not None
    assert got.id == "acme"
    assert got.retention_days == 45
    assert got.caller_allowlist == ("agent:ci",)
    assert [r.id for r in store.list_all()] == ["acme"]
    assert store.delete("acme") is True
    assert store.get("acme") is None
    assert store.delete("acme") is False


def test_listing_proof_of_control_dns_txt_and_well_known() -> None:
    listing_url = "https://example.com/.well-known/orrery.json"
    endpoint = "https://mcp.example.com/invoice/mcp"
    desired = "publisher/invoice-check"
    expected = proof_token_for(desired, endpoint)
    assert dns_txt_proof_host(endpoint) == "_orrery-verify.mcp.example.com"
    assert well_known_proof_url(endpoint) == "https://mcp.example.com/.well-known/orrery-verify.txt"

    method = verify_proof_of_control(
        listing_url,
        endpoint,
        desired_name=desired,
        dns_txt_lookup=lambda host: (expected,) if host == "_orrery-verify.mcp.example.com" else (),
        fetch=lambda _u: b"",
    )
    assert method == "dns_txt"

    method = verify_proof_of_control(
        listing_url,
        endpoint,
        desired_name=desired,
        dns_txt_lookup=lambda _h: (),
        fetch=lambda url: (
            expected.encode() if url.endswith("/.well-known/orrery-verify.txt") else b""
        ),
    )
    assert method == "well_known"

    with pytest.raises(ListingError) as exc:
        verify_proof_of_control(
            listing_url,
            endpoint,
            desired_name=desired,
            dns_txt_lookup=lambda _h: (),
            fetch=lambda _u: b"not-the-token",
        )
    assert exc.value.code == "proof_of_control"
    assert expected in str(exc.value)

    listing_payload = json.dumps(
        {
            "spec": "orrery-listing/0.2",
            "kind": "endpoint",
            "name": desired,
            "summary": "Check invoices",
            "use_when": ["Checking an invoice PDF"],
            "endpoint": endpoint,
            "transport": "streamable-http",
            "tools": ["check"],
        }
    ).encode()
    with pytest.raises(ListingError) as exc2:
        ping_listing(
            listing_url,
            fetch=lambda u: listing_payload if u == listing_url else b"",
            dns_txt_lookup=lambda _h: (),
            store=InMemoryListingStore(),
        )
    assert exc2.value.code == "proof_of_control"
