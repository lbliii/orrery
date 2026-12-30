"""Row Validate signs both successful validations and diagnostic reports."""

import json

import pytest
from chirp.skill.envelope import sign_envelope
from chirp.testing import TestClient
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from commerce import reset_ledger
from commerce.ledger import HoldStatus

VERIFY = "/api/envelope/verify"


async def _row_receipt(client: TestClient, origin: str = "ABE") -> dict:
    response = await client.post(
        "/stars/row-validate/mcp",
        headers={"mcp-protocol-version": "2025-06-18"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "validate",
                "arguments": {
                    "profile": "flights-airport",
                    "row": {"origin": origin, "destination": "ATL", "count": 853},
                },
            },
        },
    )
    assert response.status == 200
    text = json.loads(response.text)["result"]["content"][0]["text"]
    return json.loads(text)["envelope_wire"]


async def _verify(client: TestClient, receipt: dict) -> dict:
    response = await client.post(VERIFY, json=receipt)
    assert response.status == 200
    return json.loads(response.text)


async def test_direct_row_receipts_verify_independently_of_validation_outcome(example_app):
    async with TestClient(example_app) as client:
        for origin, valid in (("ABE", True), ("abe", False)):
            receipt = await _row_receipt(client, origin)
            assert receipt["payload"]["valid"] is valid
            assert (await _verify(client, receipt))["verified"] is True

        for changes in (
            {"payload": receipt["payload"] | {"valid": True}},
            {"signature": "not a signature"},
            {"skill": "unknown"},
            {"nonce": None},
            {"alg": "unknown"},
        ):
            assert (await _verify(client, receipt | changes))["verified"] is False
        del receipt["alg"]
        assert (await _verify(client, receipt))["verified"] is False


@pytest.fixture
def row_signer(monkeypatch):
    private = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ORRERY_ROW_VALIDATE_PRIVATE_KEY", private.private_bytes_raw().hex())
    return private


async def test_signed_metadata_must_match_the_mounted_tool(row_signer, example_app):
    async with TestClient(example_app) as client:
        receipt = await _row_receipt(client)
        del receipt["signature"]
        fields = receipt | {"private_key": row_signer}
        for changes, expected in (
            ({}, True),
            ({"version": "99.0.0"}, False),
            ({"tool": "other"}, False),
            ({"key_id": "other"}, False),
            ({"private_key": Ed25519PrivateKey.generate()}, False),
        ):
            signed = sign_envelope(**(fields | changes)).to_wire()
            assert (await _verify(client, signed))["verified"] is expected


async def test_unsigned_payment_metadata_cannot_settle_a_hold(example_app, monkeypatch):
    monkeypatch.setenv("ORRERY_WALLET_ENABLED", "1")
    ledger = reset_ledger()
    ledger.credit("owner", 100, idempotency_key="credit")
    ledger.hold(
        "owner",
        2,
        idempotency_key="hold",
        payment_id="hold",
        skill="html-to-pdf",
        price_per_call_cents=2,
    )
    async with TestClient(example_app) as client:
        receipt = await _row_receipt(client)
        receipt.update(payment_id="hold", price_per_call="$0.02", owner_id="owner")
        for wire, expected in ((receipt, True), (receipt | {"nonce": "changed"}, False)):
            body = await _verify(client, wire)
            assert body["verified"] is expected
            assert body["commerce"]["status"] == "skipped"
            assert body["payment_id"] is None
            assert body["price_per_call"] is None
            assert ledger.find_hold("hold").status == HoldStatus.OPEN
    reset_ledger()
