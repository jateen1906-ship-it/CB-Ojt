"""Razorpay Checkout funding of an escrow (live mode simulated with a fake Razorpay client)."""

from __future__ import annotations

import hashlib
import hmac
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from tests.conftest import OTHER_OWNER_TOKEN, OWNER_TOKEN, PROJECT_ID, auth_headers

SECRET = "test_secret_for_checkout"


class FakeRazorpay:
    is_mock_mode = False
    _key_id = "rzp_test_fake"

    def __init__(self) -> None:
        self.orders: list[dict] = []
        self._real_client = SimpleNamespace(order=SimpleNamespace(create=self._create))

    def _create(self, data: dict) -> dict:
        self.orders.append(data)
        return {"id": f"order_fake_{len(self.orders)}", **data}

    def verify_payment_signature(self, *, razorpay_order_id: str, razorpay_payment_id: str, razorpay_signature: str) -> bool:
        expected = hmac.new(SECRET.encode(), f"{razorpay_order_id}|{razorpay_payment_id}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, razorpay_signature)


def _sign(order_id: str, payment_id: str) -> str:
    return hmac.new(SECRET.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


async def _escrow(client: AsyncClient) -> str:
    res = await client.post(
        f"/api/v1/payment/projects/{PROJECT_ID}/escrow", json={}, headers=auth_headers(OWNER_TOKEN, idem="co-1")
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


@pytest.mark.asyncio
async def test_simulated_mode_reports_simulated(client: AsyncClient) -> None:
    escrow_id = await _escrow(client)
    res = await client.post(f"/api/v1/payment/escrows/{escrow_id}/checkout", headers=auth_headers(OWNER_TOKEN))
    assert res.status_code == 200
    assert res.json()["mode"] == "simulated"


@pytest.mark.asyncio
async def test_razorpay_checkout_funds_only_with_valid_signature(app, client: AsyncClient) -> None:
    fake = FakeRazorpay()
    app.state.razorpay_client = fake
    escrow_id = await _escrow(client)

    # Direct simulated funding is blocked once Razorpay is live.
    blocked = await client.post(
        f"/api/v1/payment/escrows/{escrow_id}/fund", json={}, headers=auth_headers(OWNER_TOKEN, idem="f-1")
    )
    assert blocked.status_code == 409

    assert (await client.post(
        f"/api/v1/payment/escrows/{escrow_id}/checkout", headers=auth_headers(OTHER_OWNER_TOKEN)
    )).status_code == 403

    order = await client.post(f"/api/v1/payment/escrows/{escrow_id}/checkout", headers=auth_headers(OWNER_TOKEN))
    assert order.status_code == 200, order.text
    body = order.json()
    assert body["mode"] == "razorpay" and body["key_id"] == "rzp_test_fake"
    assert body["amount_paise"] == 150000
    order_id = body["order_id"]

    bad = await client.post(
        f"/api/v1/payment/escrows/{escrow_id}/checkout/verify",
        json={"razorpay_order_id": order_id, "razorpay_payment_id": "pay_1", "razorpay_signature": "0" * 64},
        headers=auth_headers(OWNER_TOKEN),
    )
    assert bad.status_code == 403

    ok = await client.post(
        f"/api/v1/payment/escrows/{escrow_id}/checkout/verify",
        json={"razorpay_order_id": order_id, "razorpay_payment_id": "pay_1", "razorpay_signature": _sign(order_id, "pay_1")},
        headers=auth_headers(OWNER_TOKEN),
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] in {"FUNDED", "HELD"}
