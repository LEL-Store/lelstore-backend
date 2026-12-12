"""Phase 7: seller-scoped order management and fulfilment."""

from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from core.auth import create_access_token
from core.fulfillment_service import fulfillment_service
from core.model import (
    Address,
    Category,
    DeliveryState,
    Order,
    OrderFulfillmentEvent,
    OrderFulfillmentGroup,
    OrderItem,
    Product,
    Profile,
    SellerDeliveryState,
    StoreProfile,
    SystemSettings,
    User,
)

def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _setup(db):
    db.add(
        SystemSettings(
            scope="default",
            base_delivery_price=Decimal("1500.00"),
            require_email_verification=True,
        )
    )
    main = StoreProfile(business_name="LEL Store", is_main_store=True)
    category = Category(name=f"Cat-{uuid4().hex[:6]}")
    state = DeliveryState(
        state_name="Lagos", delivery_price=Decimal("1500.00"), is_active=True
    )
    db.add_all([main, category, state])
    db.commit()
    db.refresh(main)
    db.refresh(category)
    db.refresh(state)
    return main, category, state


def _customer(db):
    user = User(
        email=f"buyer-{uuid4().hex[:8]}@example.com",
        role="customer",
        email_verified=True,
    )
    db.add(user)
    db.flush()
    profile = Profile(id=user.id, name="Test Buyer", phone="08030000000")
    db.add(profile)
    db.commit()
    token = create_access_token({"sub": str(user.id), "role": "customer"})
    return token, profile


def _seller(db, name, state, *, onboarded=True, account_status="active", kyc="approved"):
    user = User(
        email=f"seller-{uuid4().hex[:8]}@example.com",
        role="seller",
        email_verified=True,
    )
    db.add(user)
    db.flush()
    seller = StoreProfile(
        user_id=user.id,
        business_name=name,
        seller_type="retailer",
        account_status=account_status,
        kyc_status=kyc,
        is_main_store=False,
    )
    if onboarded:
        seller.contact_email = f"{uuid4().hex[:6]}@seller.example.com"
        seller.contact_phone = "08031234567"
        seller.store_state_id = state.id
        seller.store_city = "Ikeja"
        seller.store_address = "12 Seller Street"
        seller.onboarding_completed_at = datetime.utcnow()
    db.add(seller)
    db.commit()
    db.refresh(seller)
    token = create_access_token({"sub": str(user.id), "role": "seller"})
    return seller, token


def _product(db, seller, category, price, name=None):
    product = Product(
        seller_id=seller.id,
        name=name or f"Item {uuid4().hex[:5]}",
        description="Test item",
        price=Decimal(str(price)),
        stock_quantity=100,
        category_id=category.id,
        status="active",
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


def _address(db, profile):
    address = Address(
        user_id=profile.id,
        title="Home",
        street_address="1 Test Road",
        city="Ikeja",
        state_province="Lagos",
        postal_code="100001",
        country="Nigeria",
        is_default=True,
    )
    db.add(address)
    db.commit()
    db.refresh(address)
    return address


def _cover(db, seller, price="500.00", state="Lagos"):
    db.add(
        SellerDeliveryState(
            seller_id=seller.id,
            state_name=state,
            delivery_price=Decimal(str(price)),
            is_active=True,
        )
    )
    db.commit()


def _add_to_cart(client, token, product, quantity=1):
    response = client.post(
        "/orders/",
        headers=_auth(token),
        json={"product_id": str(product.id), "quantity": quantity},
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["data"]


def _checkout(client, token, address):
    response = client.post(
        "/checkout/process",
        headers=_auth(token),
        json={
            "delivery_type": "delivery",
            "delivery_address_id": str(address.id),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _mark_paid(db, order_id):
    """Simulate payment reconciliation setting the order and groups to paid."""
    db.expire_all()
    order = db.query(Order).filter(Order.id == order_id).one()
    order.status = "paid"
    db.query(OrderItem).filter(OrderItem.order_id == order_id).update(
        {"status": "paid"}, synchronize_session=False
    )
    fulfillment_service.sync_group_status(db, order_id, "paid")
    db.commit()
    db.expire_all()


def _group_id(data, seller_name):
    return next(
        group["id"]
        for group in data["fulfillment_groups"]
        if group["seller_name"] == seller_name
    )


def _mixed_order(client, db, *, with_main=True, with_seller_b=False):
    main, category, state = _setup(db)
    customer_token, profile = _customer(db)
    address = _address(db, profile)

    seller_a, seller_a_token = _seller(db, "Ada Gadgets", state)
    _cover(db, seller_a, "500.00")
    a_product = _product(db, seller_a, category, "2000.00", "Ada Widget")

    if with_main:
        _add_to_cart(client, customer_token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, customer_token, a_product)

    seller_b = seller_b_token = None
    if with_seller_b:
        seller_b, seller_b_token = _seller(db, "Bola Motors", state)
        _cover(db, seller_b, "700.00")
        _add_to_cart(
            client,
            customer_token,
            _product(db, seller_b, category, "3000.00", "Bola Part"),
        )

    data = _checkout(client, customer_token, address)
    _mark_paid(db, data["order_id"])

    return {
        "main": main,
        "category": category,
        "state": state,
        "customer_token": customer_token,
        "profile": profile,
        "address": address,
        "seller_a": seller_a,
        "seller_a_token": seller_a_token,
        "seller_b": seller_b,
        "seller_b_token": seller_b_token,
        "order_id": data["order_id"],
        "group_a_id": _group_id(data, "Ada Gadgets"),
        "group_b_id": _group_id(data, "Bola Motors") if with_seller_b else None,
        "a_product": a_product,
    }


# ---------------- Reads ----------------


def test_seller_list_shows_only_their_group(client, db):
    ctx = _mixed_order(client, db, with_seller_b=True)

    response = client.get(
        "/seller/orders", headers=_auth(ctx["seller_a_token"])
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["total"] == 1
    assert len(body["items"]) == 1
    row = body["items"][0]
    assert row["id"] == ctx["group_a_id"]
    assert row["order_id"] == ctx["order_id"]
    assert row["buyer_name"] == "Test Buyer"
    assert row["status"] == "paid"
    assert row["next_action"] == "Accept order"
    assert Decimal(str(row["subtotal"])) == Decimal("2000.00")
    assert Decimal(str(row["delivery_fee"])) == Decimal("500.00")
    assert row["item_count"] == 1

    # The other seller sees only their own row.
    other = client.get(
        "/seller/orders", headers=_auth(ctx["seller_b_token"])
    )
    assert other.status_code == 200, other.text
    assert [item["id"] for item in other.json()["items"]] == [
        ctx["group_b_id"]
    ]


def test_seller_detail_never_leaks_other_groups_or_order_total(client, db):
    ctx = _mixed_order(client, db, with_seller_b=True)

    response = client.get(
        f"/seller/orders/{ctx['group_a_id']}",
        headers=_auth(ctx["seller_a_token"]),
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert "total_amount" not in body
    assert [item["name"] for item in body["items"]] == ["Ada Widget"]
    assert body["buyer"]["name"] == "Test Buyer"
    assert body["delivery"]["state"] == "Lagos"
    assert body["delivery"]["street"] == "1 Test Road"
    assert body["allowed_transitions"] == ["processing"]

    # Another seller's group id is indistinguishable from a missing one.
    forbidden = client.get(
        f"/seller/orders/{ctx['group_b_id']}",
        headers=_auth(ctx["seller_a_token"]),
    )
    assert forbidden.status_code == 404, forbidden.text

    # Writes use the same seller-scoped lookup.
    write_forbidden = client.patch(
        f"/seller/orders/{ctx['group_b_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "processing"},
    )
    assert write_forbidden.status_code == 404, write_forbidden.text

    # The main store's group is not addressable either.
    db.expire_all()
    main_group = (
        db.query(OrderFulfillmentGroup)
        .filter(
            OrderFulfillmentGroup.order_id == ctx["order_id"],
            OrderFulfillmentGroup.seller_id == ctx["main"].id,
        )
        .one()
    )
    main_response = client.get(
        f"/seller/orders/{main_group.id}", headers=_auth(ctx["seller_a_token"])
    )
    assert main_response.status_code == 404, main_response.text


def test_summary_and_status_filters(client, db):
    ctx = _mixed_order(client, db)

    first_group = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "processing"},
    )
    assert first_group.status_code == 200, first_group.text

    # A second paid order for the same seller.
    _add_to_cart(
        client,
        ctx["customer_token"],
        _product(db, ctx["seller_a"], ctx["category"], "1500.00", "Ada Cable"),
    )
    second = _checkout(client, ctx["customer_token"], ctx["address"])
    _mark_paid(db, second["order_id"])

    summary = client.get(
        "/seller/orders/summary", headers=_auth(ctx["seller_a_token"])
    )
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["counts"]["paid"] == 1
    assert body["counts"]["processing"] == 1
    assert body["total"] == 2
    assert body["needs_action"] == 2

    processing = client.get(
        "/seller/orders?status=processing",
        headers=_auth(ctx["seller_a_token"]),
    )
    assert processing.status_code == 200, processing.text
    assert processing.json()["total"] == 1
    assert processing.json()["items"][0]["status"] == "processing"

    new = client.get(
        "/seller/orders?status=new", headers=_auth(ctx["seller_a_token"])
    )
    assert new.status_code == 200, new.text
    assert new.json()["total"] == 1
    assert new.json()["items"][0]["status"] == "paid"

    # Search by the buyer name returns both groups; search by listing narrows.
    by_buyer = client.get(
        "/seller/orders?search=Test%20Buyer",
        headers=_auth(ctx["seller_a_token"]),
    )
    assert by_buyer.status_code == 200, by_buyer.text
    assert by_buyer.json()["total"] == 2

    by_listing = client.get(
        "/seller/orders?search=Ada%20Cable",
        headers=_auth(ctx["seller_a_token"]),
    )
    assert by_listing.status_code == 200, by_listing.text
    assert by_listing.json()["total"] == 1

    bad = client.get(
        "/seller/orders?status=refunded", headers=_auth(ctx["seller_a_token"])
    )
    assert bad.status_code == 400, bad.text


# ---------------- Fulfilment ----------------


def test_fulfilment_transitions_and_timeline(client, db):
    ctx = _mixed_order(client, db)

    processing = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "processing", "note": "Packed"},
    )
    assert processing.status_code == 200, processing.text
    assert processing.json()["status"] == "processing"
    assert processing.json()["allowed_transitions"] == ["shipped"]

    shipped = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={
            "status": "shipped",
            "carrier": "GIG Logistics",
            "tracking_number": "GIG-123",
        },
    )
    assert shipped.status_code == 200, shipped.text
    body = shipped.json()
    assert body["status"] == "shipped"
    assert body["carrier"] == "GIG Logistics"
    assert body["tracking_number"] == "GIG-123"
    assert body["allowed_transitions"] == ["delivered"]
    assert all(item["status"] == "shipped" for item in body["items"])

    delivered = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "delivered"},
    )
    assert delivered.status_code == 200, delivered.text
    events = [event["status"] for event in delivered.json()["events"]]
    assert events == [
        "pending",
        "paid",
        "processing",
        "shipped",
        "delivered",
    ]

    # The customer-facing order status reflects the seller's group only.
    db.expire_all()
    order = db.query(Order).filter(Order.id == ctx["order_id"]).one()
    assert order.status == "partially_delivered"

    # No transitions are allowed from delivered.
    stuck = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "processing"},
    )
    assert stuck.status_code == 400, stuck.text


def test_invalid_transition_is_rejected(client, db):
    ctx = _mixed_order(client, db)

    response = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "delivered"},
    )
    assert response.status_code == 400, response.text
    assert "Invalid fulfilment transition" in response.json()["message"]


def test_seller_cancel_releases_stock_and_marks_partial_order(client, db):
    ctx = _mixed_order(client, db)

    db.expire_all()
    product = db.query(Product).filter(Product.id == ctx["a_product"].id).one()
    assert product.stock_quantity == 99  # reserved when added to cart

    blank = client.post(
        f"/seller/orders/{ctx['group_a_id']}/cancel",
        headers=_auth(ctx["seller_a_token"]),
        json={"reason": "   "},
    )
    assert blank.status_code == 400, blank.text

    response = client.post(
        f"/seller/orders/{ctx['group_a_id']}/cancel",
        headers=_auth(ctx["seller_a_token"]),
        json={"reason": "Item damaged in storage"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "cancelled"
    assert body["cancellation_reason"] == "Item damaged in storage"
    assert all(item["status"] == "cancelled" for item in body["items"])

    db.expire_all()
    product = db.query(Product).filter(Product.id == ctx["a_product"].id).one()
    assert product.stock_quantity == 100
    order = db.query(Order).filter(Order.id == ctx["order_id"]).one()
    assert order.status == "partially_cancelled"

    # The event records the reason; a second cancel is not allowed.
    event = (
        db.query(OrderFulfillmentEvent)
        .filter(OrderFulfillmentEvent.group_id == ctx["group_a_id"])
        .order_by(OrderFulfillmentEvent.created_at.desc())
        .first()
    )
    assert event.status == "cancelled"
    assert event.note == "Item damaged in storage"
    assert event.actor_role == "seller"

    again = client.post(
        f"/seller/orders/{ctx['group_a_id']}/cancel",
        headers=_auth(ctx["seller_a_token"]),
        json={"reason": "Second attempt"},
    )
    assert again.status_code == 400, again.text


# ---------------- Authorization gates ----------------


def test_suspended_seller_can_read_but_not_fulfil(client, db):
    ctx = _mixed_order(client, db)
    ctx["seller_a"].account_status = "suspended"
    db.commit()

    read = client.get(
        f"/seller/orders/{ctx['group_a_id']}",
        headers=_auth(ctx["seller_a_token"]),
    )
    assert read.status_code == 200, read.text

    write = client.patch(
        f"/seller/orders/{ctx['group_a_id']}/fulfilment",
        headers=_auth(ctx["seller_a_token"]),
        json={"status": "processing"},
    )
    assert write.status_code == 403, write.text
    assert "not active" in write.json()["message"]


def test_unonboarded_or_unverified_seller_cannot_fulfil(client, db):
    main, category, state = _setup(db)
    customer_token, profile = _customer(db)
    address = _address(db, profile)
    seller, seller_token = _seller(db, "Ada Gadgets", state, onboarded=False)
    _cover(db, seller, "500.00")

    _add_to_cart(client, customer_token, _product(db, seller, category, "2000.00"))
    data = _checkout(client, customer_token, address)
    _mark_paid(db, data["order_id"])

    group_id = data["fulfillment_groups"][0]["id"]
    response = client.patch(
        f"/seller/orders/{group_id}/fulfilment",
        headers=_auth(seller_token),
        json={"status": "processing"},
    )
    assert response.status_code == 403, response.text
    assert "onboarding" in response.json()["message"].lower()

    # Onboarded but KYC not approved is also blocked.
    seller.contact_email = "ada@example.com"
    seller.contact_phone = "08031234567"
    seller.store_state_id = state.id
    seller.store_city = "Ikeja"
    seller.store_address = "12 Seller Street"
    seller.onboarding_completed_at = datetime.utcnow()
    seller.kyc_status = "pending"
    db.commit()

    blocked = client.patch(
        f"/seller/orders/{group_id}/fulfilment",
        headers=_auth(seller_token),
        json={"status": "processing"},
    )
    assert blocked.status_code == 403, blocked.text
    assert "verification" in blocked.json()["message"].lower()


def test_unpaid_pending_groups_are_hidden_by_default(client, db):
    main, category, state = _setup(db)
    customer_token, profile = _customer(db)
    address = _address(db, profile)
    seller, seller_token = _seller(db, "Ada Gadgets", state)
    _cover(db, seller, "500.00")

    _add_to_cart(client, customer_token, _product(db, seller, category, "2000.00"))
    data = _checkout(client, customer_token, address)

    default = client.get("/seller/orders", headers=_auth(seller_token))
    assert default.status_code == 200, default.text
    assert default.json()["total"] == 0

    pending = client.get(
        "/seller/orders?status=pending", headers=_auth(seller_token)
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["total"] == 1
    assert pending.json()["items"][0]["id"] == data["fulfillment_groups"][0]["id"]
