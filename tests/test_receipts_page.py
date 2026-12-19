"""Leaf #333 — /receipts Envelope verify explainer."""

from __future__ import annotations

import pytest
from chirp.testing import TestClient


@pytest.mark.issue(333)
class TestReceiptsPage:
    async def test_receipts_page_returns_200(self, example_app) -> None:
        async with TestClient(example_app) as client:
            r = await client.get("/receipts")
            assert r.status == 200

    async def test_receipts_page_links_published_keys(self, example_app) -> None:
        async with TestClient(example_app) as client:
            r = await client.get("/receipts")
            assert "/.well-known/orrery/keys.json" in r.text

    async def test_distinguishes_signature_result_and_payment(self, example_app) -> None:
        async with TestClient(example_app) as client:
            r = await client.get("/receipts")
            text = r.text.lower()
            assert "whether the tool succeeded" in text
            assert "leaves payments untouched" in text
            assert "can settle a payment" in text
            assert "verify" in text
            assert "/api/envelope/verify" in r.text


@pytest.mark.issue(589)
async def test_read_only_check_is_csrf_protected_and_genuine(example_app, monkeypatch):
    import json
    import sys

    from dogfood import signed_world_time_receipt

    receipt, verified = signed_world_time_receipt()
    assert verified is True
    module = sys.modules['orrery_app_under_test']

    def forbidden(*args, **kwargs):
        pytest.fail('receipt check must not write commerce or analytics')

    monkeypatch.setattr(module, 'charge_on_verify', forbidden)
    monkeypatch.setattr(module, 'refund_on_forge', forbidden)
    monkeypatch.setattr(module.sky_vitals, 'record_seal', forbidden)
    async with TestClient(example_app) as client:
        missing = await client.post('/receipts/check', json=receipt)
        assert missing.status == 403
        page = await client.get('/receipts/check')
        assert page.header('Cache-Control') == 'no-store'
        token = json.loads(page.text)['csrf_token']
        from http.cookies import SimpleCookie

        cookies = SimpleCookie()
        for key, value in page.headers:
            if key.lower() == 'set-cookie':
                cookies.load(value)
        headers = {
            'X-CSRF-Token': token,
            'Cookie': '; '.join(f'{k}={v.value}' for k, v in cookies.items()),
        }
        response = await client.post('/receipts/check', json=receipt, headers=headers)
        assert response.status == 200
        assert json.loads(response.text) == {'verified': True}
        altered = {**receipt, 'nonce': 'synthetic-altered-nonce'}
        response = await client.post('/receipts/check', json=altered, headers=headers)
        assert json.loads(response.text) == {'verified': False}
        for value in [None, [], 'synthetic']:
            response = await client.post('/receipts/check', json=value, headers=headers)
            assert response.status == 400
        response = await client.post('/receipts/check', json={'unknown': True}, headers=headers)
        assert json.loads(response.text) == {'verified': False}
        response = await client.post(
            '/receipts/check', json={'large': 'x' * 262144}, headers=headers
        )
        assert response.status == 413
