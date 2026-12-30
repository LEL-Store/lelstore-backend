"""Admin access to the main LEL Store's fulfilment groups via seller endpoints.

Admins reuse `/seller/orders` with their own JWT. The role in the token decides
the actor: admins resolve to the main store only and can never reach an
independent seller's group. Events and buyer notices carry admin provenance
and LEL Store wording.
"""

from uuid import uuid4

from core.auth import create_access_token
from core.model import (
    Order,
    OrderFulfillmentEvent,
    OrderFulfillmentGroup,
    OrderGroupRefund,
    OrderItem,
    Product,
    User,
)
from tests.test_seller_orders import _auth, _mixed_order


def _admin(db):
    user = User(
        email=f"admin-{uuid4().hex[:8]}@example.com",
        role="admin",
        email_verified=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token({"sub": str(user.id), "role": "admin"})
    return user, token


def _main_group(db, order_id):
    db.expire_all()
    return (
        db.query(OrderFulfillmentGroup)
        .filter(
            OrderFulfillmentGroup.order_id == order_id,
            OrderFulfillmentGroup.delivery_policy == "main_store",
        )
        .one()
    )


def _last_event(db, group_id):
    db.expire_all()
    return (
        db.query(OrderFulfillmentEvent)
        .filter(OrderFulfillmentEvent.group_id == group_id)
        .order_by(OrderFulfillmentEvent.created_at.desc())
        .first()
    )


def test_admin_lists_and_reads_only_main_store_groups(client, db):
    ctx = _mixed_order(client, db, with_seller_b=True)
    admin, admin_token = _admin(db)
    main_group = _main_group(db, ctx["order_id"])

    listing = client.get("/seller/orders", headers=_auth(admin_token))
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["total"] == 1
    assert [item["id"] for item in body["items"]] == [str(main_group.id)]

    summary = client.get("/seller/orders/summary", headers=_auth(admin_token))
    assert summary.status_code == 200, summary.text
    counts = summary.json()
    assert counts["counts"]["paid"] == 1
    assert counts["total"] == 1

    # Full buyer contact visibility for the admin acting on the main store.
    detail = client.get(
        f"/seller/orders/{main_group.id}", headers=_auth(admin_token)
    )
    assert detail.status_code == 200, detail.text
    data = detail.json()
    assert data["buyer"]["name"] == "Test Buyer"
    assert data["buyer"]["phone"] == "08030000000"
    assert data["buyer"]["contact_visibility"] == "full"
    assert data["delivery"]["street"] == "1 Test Road"

    # Admin can search on the full buyer name.
    by_buyer = client.get(
        "/seller/orders?search=Test%20Buyer", headers=_auth(admin_token)
    )
    assert by_buyer.status_code == 200, by_buyer.text
    assert [item["id"] for item in by_buyer.json()["items"]] == [
        str(main_group.id)
    ]

    # Independent sellers' groups stay unreachable for admin.
    for group_id in (ctx["group_a_id"], ctx["group_b_id"]):
        read = client.get(f"/seller/orders/{group_id}", headers=_auth(admin_token))
        assert read.status_code == 404, read.text

    write = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(admin_token),
        json={"status": "processing"},
    )
    assert write.status_code == 404, write.text

    cancel = client.post(
        f"/seller/orders/{ctx['group_a_id']}/cancel",
        headers=_auth(admin_token),
        json={"reason": "Admin should not reach this"},
    )
    assert cancel.status_code == 404, cancel.text

    # The main store is unaffected by the rejected writes.
    db.expire_all()
    seller_group = db.query(OrderFulfillmentGroup).filter_by(
        id=ctx["group_a_id"]
    ).one()
    assert seller_group.status == "paid"


def test_admin_fulfilment_records_admin_event_and_notifies_buyer(
    client, db, monkeypatch
):
    ctx = _mixed_order(client, db)
    admin, admin_token = _admin(db)
    main_group = _main_group(db, ctx["order_id"])

    sent = []
    monkeypatch.setattr(
        "core.seller_order_service.send_order_notification",
        lambda **kwargs: sent.append(kwargs) or "task-id",
    )

    processing = client.patch(
        f"/seller/orders/{main_group.id}/fulfilment",
        headers=_auth(admin_token),
        json={"status": "processing"},
    )
    assert processing.status_code == 200, processing.text
    assert processing.json()["status"] == "processing"

    event = _last_event(db, main_group.id)
    assert event.status == "processing"
    assert event.actor_role == "admin"
    assert event.actor_user_id == admin.id
    assert event.note == "LEL Store marked the group processing"

    assert len(sent) == 1
    assert sent[0]["order_id"] == str(ctx["order_id"])
    assert sent[0]["status"] == "processing"
    assert "LEL Store is preparing your items" in sent[0]["message"]
    assert sent[0]["order_data"]["actor_role"] == "admin"
    assert sent[0]["order_data"]["seller_name"] == "LEL Store"

    shipped = client.patch(
        f"/seller/orders/{main_group.id}/fulfilment",
        headers=_auth(admin_token),
        json={
            "status": "shipped",
            "carrier": "GIG Logistics",
            "tracking_number": "GIG-777",
        },
    )
    assert shipped.status_code == 200, shipped.text
    assert shipped.json()["status"] == "shipped"
    assert sent[-1]["status"] == "shipped"
    assert "Tracking: GIG-777" in sent[-1]["message"]

    delivered = client.patch(
        f"/seller/orders/{main_group.id}/fulfilment",
        headers=_auth(admin_token),
        json={"status": "delivered"},
    )
    assert delivered.status_code == 200, delivered.text
    assert delivered.json()["status"] == "delivered"
    assert delivered.json()["events"][-1]["actor_role"] == "admin"
    assert sent[-1]["status"] == "delivered"

    # A seller still cannot touch the main store's group.
    seller_attempt = client.patch(
        f"/seller/orders/{main_group.id}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "processing"},
    )
    assert seller_attempt.status_code == 404, seller_attempt.text


def test_admin_cancellation_releases_stock_without_seller_refund(
    client, db, monkeypatch
):
    ctx = _mixed_order(client, db)
    admin, admin_token = _admin(db)
    main_group = _main_group(db, ctx["order_id"])

    item = (
        db.query(OrderItem)
        .filter(OrderItem.order_id == ctx["order_id"])
        .filter(OrderItem.product.has(Product.seller_id == ctx["main"].id))
        .one()
    )
    product_id = item.product_id
    db.expire_all()
    assert (
        db.query(Product).filter(Product.id == product_id).one().stock_quantity
        == 99
    )

    sent = []
    monkeypatch.setattr(
        "core.seller_order_service.send_order_notification",
        lambda **kwargs: sent.append(kwargs) or "task-id",
    )

    cancelled = client.post(
        f"/seller/orders/{main_group.id}/cancel",
        headers=_auth(admin_token),
        json={"reason": "Main store stock error"},
    )
    assert cancelled.status_code == 200, cancelled.text
    body = cancelled.json()
    assert body["status"] == "cancelled"
    assert body["cancellation_reason"] == "Main store stock error"

    db.expire_all()
    assert (
        db.query(Product).filter(Product.id == product_id).one().stock_quantity
        == 100
    )
    assert (
        db.query(OrderGroupRefund)
        .filter(OrderGroupRefund.group_id == main_group.id)
        .count()
        == 0
    )

    event = _last_event(db, main_group.id)
    assert event.status == "cancelled"
    assert event.actor_role == "admin"
    assert event.actor_user_id == admin.id
    assert event.note == "Main store stock error"

    assert len(sent) == 1
    assert sent[0]["status"] == "cancelled"
    assert "LEL Store cancelled their part" in sent[0]["message"]
    assert "Main store stock error" in sent[0]["message"]
    assert sent[0]["order_data"]["actor_role"] == "admin"

    order = db.query(Order).filter(Order.id == ctx["order_id"]).one()
    assert order.status == "partially_cancelled"
