"""Multi-vendor hardening: guards, status sync, admin filters, review, timeline."""

from uuid import UUID, uuid4

from core.auth import create_access_token
from core.model import Order, OrderFulfillmentGroup, Product, User
from core.payment_service import payment_service
from tests.test_mixed_cart_checkout import (
    _add_to_cart,
    _auth,
    _checkout,
    _cover,
    _customer,
    _lagos_address,
    _product,
    _seller,
    _setup as _plain_setup,
)
from tests.test_seller_orders import _mixed_order


def _admin_token(db):
    user = User(
        email=f"admin-{uuid4().hex[:8]}@example.com",
        role="admin",
        email_verified=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return create_access_token({"sub": str(user.id), "role": "admin"})


def _fulfil(client, ctx, status):
    response = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": status},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _deliver_seller_a(client, ctx):
    for status in ("processing", "shipped", "delivered"):
        _fulfil(client, ctx, status)


# ---------------- Listing guards ----------------


def test_paid_unfulfilled_product_cannot_be_deleted_or_deactivated(client, db):
    ctx = _mixed_order(client, db)
    product_id = str(ctx["a_product"].id)

    # Independent seller cannot remove or deactivate a product with a paid,
    # unfulfilled order line.
    seller_delete = client.delete(
        f"/seller/products/{product_id}",
        headers=_auth(ctx["seller_a_token"]),
    )
    assert seller_delete.status_code == 400, seller_delete.text

    seller_deactivate = client.put(
        f"/seller/products/{product_id}",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "inactive"},
    )
    assert seller_deactivate.status_code == 400, seller_deactivate.text

    # Global admin delete route uses the same open-order guard.
    admin_delete = client.delete(
        f"/products/{product_id}", headers=_auth(_admin_token(db))
    )
    assert admin_delete.status_code == 400, admin_delete.text

    # Once the seller cancels their paid group the line is no longer open.
    cancelled = client.post(
        f"/seller/orders/{ctx['group_a_id']}/cancel",
        headers=_auth(ctx["seller_a_token"]),
        json={"reason": "Out of stock after payment"},
    )
    assert cancelled.status_code == 200, cancelled.text

    after = client.delete(
        f"/seller/products/{product_id}",
        headers=_auth(ctx["seller_a_token"]),
    )
    assert after.status_code == 200, after.text


def test_paid_main_store_product_cannot_be_deleted_by_admin(client, db):
    ctx = _mixed_order(client, db)
    main_product = (
        db.query(Product)
        .filter(Product.seller_id == ctx["main"].id)
        .one()
    )

    response = client.delete(
        f"/products/{main_product.id}", headers=_auth(_admin_token(db))
    )
    assert response.status_code == 400, response.text


# ---------------- Payment initiation sync ----------------


def test_mark_order_processing_syncs_groups_and_items(client, db):
    main, category = _plain_setup(db)
    customer_token, profile = _customer(db)
    address = _lagos_address(db, profile)
    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00")

    _add_to_cart(client, customer_token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, customer_token, _product(db, seller, category, "2000.00"))

    checkout = _checkout(client, customer_token, address)
    assert checkout.status_code == 200, checkout.text
    order_id = checkout.json()["data"]["order_id"]

    db.expire_all()
    order = db.query(Order).filter(Order.id == UUID(order_id)).one()
    groups = (
        db.query(OrderFulfillmentGroup)
        .filter(OrderFulfillmentGroup.order_id == order.id)
        .all()
    )
    assert groups and all(g.status == "pending" for g in groups)

    payment_service._mark_order_processing(db, order_id, "ref-init-1")
    db.commit()
    db.expire_all()

    order = db.query(Order).filter(Order.id == UUID(order_id)).one()
    assert order.status == "processing"
    assert order.payment_reference == "ref-init-1"
    groups = (
        db.query(OrderFulfillmentGroup)
        .filter(OrderFulfillmentGroup.order_id == order.id)
        .all()
    )
    assert all(g.status == "processing" for g in groups), [g.status for g in groups]
    item_statuses = {
        item.status for item in order.order_items
    }
    assert item_statuses == {"processing"}


# ---------------- Reviews ----------------


def test_review_allowed_for_delivered_group_on_partially_delivered_order(client, db):
    ctx = _mixed_order(client, db, with_seller_b=True)
    _deliver_seller_a(client, ctx)

    db.expire_all()
    order = db.query(Order).filter(Order.id == UUID(ctx["order_id"])).one()
    assert order.status == "partially_delivered"

    response = client.post(
        "/reviews/",
        headers=_auth(ctx["customer_token"]),
        json={
            "product_id": str(ctx["a_product"].id),
            "rating": 5,
            "comment": "Arrived safely",
        },
    )
    assert response.status_code == 201, response.text


# ---------------- Admin order filters and stats ----------------


def test_admin_order_filters_include_partial_statuses_and_needs_fulfilment(client, db):
    ctx = _mixed_order(client, db, with_seller_b=True)
    admin_token = _admin_token(db)

    needs = client.get(
        "/admin/orders?status=needs_fulfilment", headers=_auth(admin_token)
    )
    assert needs.status_code == 200, needs.text
    assert [o["id"] for o in needs.json()["data"]] == [ctx["order_id"]]

    _deliver_seller_a(client, ctx)

    delivered_partial = client.get(
        "/admin/orders?status=delivered,partially_delivered",
        headers=_auth(admin_token),
    )
    assert delivered_partial.status_code == 200, delivered_partial.text
    assert [o["id"] for o in delivered_partial.json()["data"]] == [ctx["order_id"]]

    delivered_only = client.get(
        "/admin/orders?status=delivered", headers=_auth(admin_token)
    )
    assert delivered_only.status_code == 200, delivered_only.text
    assert delivered_only.json()["data"] == []

    # Partially delivered orders still count on the dashboard's delivered card.
    stats = client.get("/admin/dashboard/stats", headers=_auth(admin_token))
    assert stats.status_code == 200, stats.text
    assert stats.json()["data"]["delivered_orders"] == 1


# ---------------- Public seller identity ----------------


def test_product_payloads_expose_public_seller_identity(client, db):
    ctx = _mixed_order(client, db)
    main_product = (
        db.query(Product).filter(Product.seller_id == ctx["main"].id).one()
    )

    seller_detail = client.get(f"/products/{ctx['a_product'].id}")
    assert seller_detail.status_code == 200, seller_detail.text
    seller_payload = seller_detail.json()["data"]["seller"]
    assert seller_payload["business_name"] == "Ada Gadgets"
    assert seller_payload["is_main_store"] is False
    assert seller_payload["id"] == str(ctx["seller_a"].id)

    main_detail = client.get(f"/products/{main_product.id}")
    assert main_detail.status_code == 200, main_detail.text
    main_payload = main_detail.json()["data"]["seller"]
    assert main_payload["business_name"] == "LEL Store"
    assert main_payload["is_main_store"] is True

    listing = client.get("/products/?limit=50")
    assert listing.status_code == 200, listing.text
    by_id = {row["id"]: row for row in listing.json()["data"]}
    assert by_id[str(ctx["a_product"].id)]["seller"]["business_name"] == "Ada Gadgets"
    assert by_id[str(main_product.id)]["seller"]["is_main_store"] is True


# ---------------- Timeline / transitions ----------------


def test_order_timeline_uses_seller_order_events(client, db):
    ctx = _mixed_order(client, db, with_seller_b=True)
    _deliver_seller_a(client, ctx)

    timeline = client.get(
        f"/orders/{ctx['order_id']}/timeline",
        headers=_auth(ctx["customer_token"]),
    )
    assert timeline.status_code == 200, timeline.text
    data = timeline.json()["data"]
    assert data["seller_orders_based"] is True
    assert data["current_status"] == "partially_delivered"
    assert any(
        event.get("seller_name") == "Ada Gadgets"
        and event.get("group_status") == "delivered"
        for event in data["timeline"]
    )
    assert any(
        event.get("seller_name") == "LEL Store"
        for event in data["timeline"]
    )

    transitions = client.get(
        f"/orders/status-transitions/{ctx['order_id']}",
        headers=_auth(ctx["customer_token"]),
    )
    assert transitions.status_code == 200, transitions.text
    assert transitions.json()["data"]["valid_transitions"] == []
