"""Customer-safe Seller Order read and the order-level status guard."""

from datetime import datetime

from core.auth import create_access_token
from core.model import OrderFulfillmentEvent, OrderFulfillmentGroup, User
from tests.test_mixed_cart_checkout import (
    _add_to_cart,
    _auth,
    _checkout,
    _cover,
    _customer,
    _lagos_address,
    _product,
    _seller,
    _setup,
)


def test_customer_seller_orders_lists_each_sellers_slice(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00")

    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, token, _product(db, seller, category, "2000.00"))

    checkout = _checkout(client, token, address)
    assert checkout.status_code == 200, checkout.text
    order_id = checkout.json()["data"]["order_id"]

    response = client.get(f"/orders/{order_id}/seller-orders", headers=_auth(token))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(data) == 2
    names = {seller_order["seller_name"] for seller_order in data}
    assert names == {"LEL Store", "Ada Gadgets"}

    for seller_order in data:
        assert seller_order["items"], seller_order
        assert seller_order["events"], seller_order
        assert seller_order["receipt_confirmed"] is False
        assert seller_order["refund"] is None
        assert "carrier" in seller_order and "tracking_number" in seller_order


def test_customer_seller_order_events_order_by_lifecycle(client, db):
    """Lifecycle order wins over inverted/identical timestamps."""
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    checkout = _checkout(client, token, address)
    assert checkout.status_code == 200, checkout.text
    order_id = checkout.json()["data"]["order_id"]

    group_id = client.get(
        f"/orders/{order_id}/seller-orders", headers=_auth(token)
    ).json()["data"][0]["id"]
    group = db.query(OrderFulfillmentGroup).filter_by(id=group_id).one()
    pending = (
        db.query(OrderFulfillmentEvent)
        .filter_by(group_id=group.id, status="pending")
        .one()
    )
    pending.created_at = datetime(2026, 1, 1, 0, 0, 10)
    db.add(
        OrderFulfillmentEvent(
            group_id=group.id,
            status="paid",
            actor_role="system",
            note="Payment confirmed",
            created_at=datetime(2026, 1, 1, 0, 0, 5),
        )
    )
    db.commit()

    response = client.get(f"/orders/{order_id}/seller-orders", headers=_auth(token))
    assert response.status_code == 200, response.text
    events = response.json()["data"][0]["events"]
    statuses = [event["status"] for event in events]
    assert statuses == ["pending", "paid"], statuses


def test_customer_seller_orders_rejects_non_owner(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    checkout = _checkout(client, token, address)
    order_id = checkout.json()["data"]["order_id"]

    other_token, _ = _customer(db)
    response = client.get(f"/orders/{order_id}/seller-orders", headers=_auth(other_token))
    assert response.status_code == 403, response.text


def test_order_status_rejects_whole_order_fulfilment_on_seller_orders(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00")

    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, token, _product(db, seller, category, "2000.00"))
    checkout = _checkout(client, token, address)
    order_id = checkout.json()["data"]["order_id"]

    admin = User(email="admin@test.local", role="admin")
    db.add(admin)
    db.commit()
    admin_token = create_access_token({"sub": str(admin.id), "role": "admin"})

    for status in ("processing", "shipped", "delivered"):
        response = client.patch(
            f"/orders/{order_id}/status",
            headers=_auth(admin_token),
            json={"status": status},
        )
        assert response.status_code == 400, response.text
        body = response.json()
        message = body.get("detail") or body.get("message") or ""
        assert "Seller Order" in message, body
