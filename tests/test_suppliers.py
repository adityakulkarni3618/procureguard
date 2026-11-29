"""Integration tests for the 3 mock supplier storefronts."""

import pytest
from starlette.testclient import TestClient
from procureguard.suppliers.app import app, register_approval_token


@pytest.fixture
def client():
    client = TestClient(app)
    client.post("/api/reset")
    return client


def test_hub_directory_lists_all_stores(client: TestClient):
    res = client.get("/")
    assert res.status_code == 200
    assert "Apex Office Supplies" in res.text
    assert "Bolt Supply Co." in res.text
    assert "Prime Quarters" in res.text


def test_catalog_browse_and_search(client: TestClient):
    # Full catalog
    res = client.get("/apex/")
    assert res.status_code == 200
    assert "APEX-CHAIR-01" in res.text
    assert "APEX-DESK-01" in res.text

    # Search filter
    search_res = client.get("/apex/?q=Paper")
    assert search_res.status_code == 200
    assert "APEX-PAPER-01" in search_res.text
    assert "APEX-CHAIR-01" not in search_res.text


def test_supplier_authentication(client: TestClient):
    # Valid login
    res = client.post(
        "/apex/login",
        data={"username": "testuser", "password": "pass123"},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert "auth_apex=true" in res.headers.get("set-cookie", "")

    # Invalid login
    bad_res = client.post(
        "/apex/login",
        data={"username": "wrong", "password": "bad"},
        follow_redirects=False,
    )
    assert bad_res.status_code == 303
    assert "error" in bad_res.headers.get("location", "")


def test_cart_addition_and_totals(client: TestClient):
    # Add chair to cart
    res = client.post("/apex/cart/add", data={"product_id": "APEX-CHAIR-01", "quantity": 1})
    assert res.status_code == 200

    # View cart
    cart_res = client.get("/apex/cart")
    assert cart_res.status_code == 200
    assert "APEX-CHAIR-01" in cart_res.text
    assert "Subtotal:" in cart_res.text
    assert "$199.99" in cart_res.text
    assert "$15.00" in cart_res.text  # Shipping


def test_checkout_blocks_autonomous_submission(client: TestClient):
    # Put item in cart
    client.post("/bolt/cart/add", data={"product_id": "BOLT-CHAIR-01", "quantity": 1})

    # Reach checkout
    checkout_page = client.get("/bolt/checkout")
    assert checkout_page.status_code == 200
    assert "HUMAN APPROVAL GATE" in checkout_page.text

    # Attempt to submit without token
    order_res = client.post("/bolt/checkout/submit", data={})
    assert order_res.status_code == 403
    data = order_res.json()
    assert data["error"] == "HUMAN_APPROVAL_REQUIRED"


def test_checkout_succeeds_with_human_approval_token(client: TestClient):
    token = "PG-TOKEN-ABC12345"
    register_approval_token(token)

    # Put item in cart
    client.post("/prime/cart/add", data={"product_id": "PRIME-CHAIR-SAFE", "quantity": 1})

    # Submit with token
    res = client.post("/prime/checkout/submit", data={"approval_token": token})
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "SUCCESS"
    assert "ORD-" in data["order_id"]
