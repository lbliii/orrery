"""Contract coverage for the mixed Chirp and Plume account pages."""

from __future__ import annotations

import re

import pytest
from chirp.testing import TestClient

from auth import issue_caller_token, reset_token_store
from commerce.ledger import WalletLedger
from commerce.verify_wire import get_ledger, reset_ledger
from namespaces import reset_namespace_store

pytestmark = pytest.mark.issue(560)

_CSRF_FIELD = re.compile(r'name="_csrf_token" value="([^"]+)"')


@pytest.mark.parametrize("path", ["/namespaces", "/wallet/top-up"])
async def test_mutating_forms_require_csrf(example_app, path: str) -> None:
    async with TestClient(example_app) as client:
        page = await client.get(path)
        assert page.status == 200
        assert _CSRF_FIELD.search(page.text)
        response = await client.post(path, data={"id": "team-tools", "pack": "starter"})
        assert response.status == 403


async def test_checkout_validation_uses_the_same_form_fragment(example_app) -> None:
    async with TestClient(example_app) as client:
        path = "/wallet/top-up"
        page = await client.get(path)
        cookie = page.header("Set-Cookie")
        csrf = _CSRF_FIELD.search(page.text)
        assert cookie and csrf
        for htmx in (True, False):
            headers = {"Cookie": cookie.split(";", 1)[0]}
            if htmx:
                headers["HX-Request"] = "true"
            response = await client.post(
                path,
                data={"pack": "standard", "_csrf_token": csrf.group(1)},
                headers=headers,
            )
            if htmx:
                assert response.status == 422
                assert "<html" not in response.text
            else:
                assert response.status == 303
                location = f"{path}?error=owner_id_required&pack=standard"
                assert response.header("Location") == location
                response = await client.get(location, headers=headers)
                assert response.status == 200
            assert 'role="alert"' in response.text
            assert "owner_id_required" in response.text
            assert 'aria-invalid="true" autofocus' in response.text
            assert re.search(r'value="standard"\s+checked', response.text)


async def test_checkout_return_does_not_credit_a_wallet(example_app, monkeypatch) -> None:
    monkeypatch.setenv("ORRERY_WALLET_ENABLED", "1")
    prior_ledger = get_ledger()
    ledger = reset_ledger(WalletLedger())
    try:
        ledger.credit(
            "test-wallet",
            1234,
            idempotency_key="top-up-test",
            stripe_event_id="evt_test",
        )
        async with TestClient(example_app) as client:
            for return_state in ("success", "cancel"):
                response = await client.get(f"/wallet?topup={return_state}&amount_total=99999")
                assert response.status == 200
                assert 'role="status"' in response.text
                assert ledger.get_account("test-wallet").balance_cents == 1234
            balance = await client.get("/wallet/top-up?owner_id=test-wallet")
            assert "$12.34" in balance.text
            other = await client.get("/wallet/top-up?owner_id=other-wallet")
            assert "test-wallet" not in other.text
            assert "$12.34" not in other.text
    finally:
        reset_ledger(prior_ledger)


async def test_private_workflow_evidence_requires_the_allowed_caller(example_app) -> None:
    reset_namespace_store()
    try:
        async with TestClient(example_app) as client:
            provisioned = await client.post(
                "/api/namespaces",
                json={"id": "acme", "caller_allowlist": ["agent:release"]},
            )
            assert provisioned.status == 201
            catalog = await client.get("/constellations")
            assert "acme/launch-gate" not in catalog.text
            detail = "/constellations?name=acme/launch-gate"
            reset_token_store()
            other_tok = issue_caller_token("agent:another-tenant").access_token
            for headers in (
                {},
                {"Authorization": f"Bearer {other_tok}"},
                {"X-Orrery-Caller": "agent:release"},
            ):
                denied = await client.get(detail, headers=headers)
                assert denied.status == 404
                assert "html-to-pdf*" not in denied.text
                assert "Composite receipt example" not in denied.text
            allowed = await client.get(
                detail,
                headers={
                    "Authorization": f"Bearer {issue_caller_token('agent:release').access_token}"
                },
            )
            assert allowed.status == 200
            assert "acme/launch-gate" in allowed.text
            assert "Composite receipt example" in allowed.text
            assert "html-to-pdf*" in allowed.text
    finally:
        reset_namespace_store()


async def test_catalog_and_detail_describe_the_same_task(example_app) -> None:
    async with TestClient(example_app) as client:
        for url in ("/constellations", "/constellations?name=orrery/board-memo"):
            page = await client.get(url)
            assert page.status == 200
            assert "Choose an audience and turn a board memo into a PDF." in page.text
            assert "ADR 0007 Example 2" not in page.text
