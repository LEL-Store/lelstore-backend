"""Phase 6: mixed-cart checkout and per-seller fulfilment groups."""

from decimal import Decimal
from uuid import uuid4

from core.auth import create_access_token
from core.model import (
    Address,
    Category,
    DeliveryState,
    Order,
    OrderFulfillmentGroup,
    Product,
    Profile,
    SellerDeliveryState,
    StoreProfile,
    SystemSettings,
    User,
)

PASSWORD = "SellerPass1!"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _setup(db, base="1500.00"):
    db.add(
        SystemSettings(
            scope="default",
            base_delivery_price=Decimal(base),
            require_email_verification=True,
        )
    )
    main = StoreProfile(business_name="LEL Store", is_main_store=True)
    category = Category(name=f"Cat-{uuid4().hex[:6]}")
    db.add_all([main, category])
    db.commit()
    db.refresh(main)
    db.refresh(category)
    return main, category


def _customer(db):
    user = User(
        email=f"buyer-{uuid4().hex[:8]}@example.com",
        role="customer",
        email_verified=True,
    )
    db.add(user)
    db.flush()
    profile = Profile(id=user.id, name="Test Buyer")
    db.add(profile)
    db.commit()
    token = create_access_token({"sub": str(user.id), "role": "customer"})
    return token, profile


def _seller(db, name):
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
        account_status="active",
        kyc_status="approved",
        is_main_store=False,
    )
    db.add(seller)
    db.commit()
    db.refresh(seller)
    return seller


def _product(db, seller, category, price):
    product = Product(
        seller_id=seller.id,
        name=f"Item {uuid4().hex[:5]}",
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


def _lagos_address(db, profile, price="1500.00"):
    state = DeliveryState(
        state_name="Lagos",
        delivery_price=Decimal(price),
        is_active=True,
    )
    db.add(state)
    db.flush()
    address = Address(
        user_id=profile.id,
        title="Home",
        street_address="1 Test Road",
        city="Ikeja",
        state_province="Lagos",
        delivery_state_id=state.id,
        postal_code="100001",
        country="Nigeria",
        is_default=True,
    )
    db.add(address)
    db.commit()
    db.refresh(address)
    return address


def _cover(db, seller, price, state="Lagos"):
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
    return client.post(
        "/checkout/process",
        headers=_auth(token),
        json={
            "delivery_type": "delivery",
            "delivery_address_id": str(address.id),
        },
    )


def _refresh_order(db, order_id):
    db.expire_all()
    return db.query(Order).filter(Order.id == order_id).one()


# ---------------- Main-store-only cart ----------------


def test_main_store_only_keeps_single_delivery_fee(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    product = _product(db, main, category, "1000.00")

    _add_to_cart(client, token, product, quantity=2)

    response = _checkout(client, token, address)
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    assert Decimal(str(data["total_amount"])) == Decimal("3500.00")
    groups = data["fulfillment_groups"]
    assert len(groups) == 1
    assert groups[0]["is_main_store"] is True
    assert groups[0]["delivery_policy"] == "main_store"
    assert Decimal(str(groups[0]["subtotal"])) == Decimal("2000.00")
    assert Decimal(str(groups[0]["delivery_fee"])) == Decimal("1500.00")
    assert groups[0]["delivery_state"] == "Lagos"

    order = _refresh_order(db, data["order_id"])
    assert Decimal(str(order.delivery_fee)) == Decimal("1500.00")
    assert Decimal(str(order.total_amount)) == Decimal("3500.00")
    assert len(order.fulfillment_groups) == 1
    assert order.order_items[0].fulfillment_group_id is not None


# ---------------- Mixed cart ----------------


def test_mixed_cart_creates_one_group_per_seller(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)

    seller_a = _seller(db, "Ada Gadgets")
    seller_b = _seller(db, "Bola Motors")
    _cover(db, seller_a, "500.00")
    _cover(db, seller_b, "700.00")

    main_product = _product(db, main, category, "1000.00")
    a_product = _product(db, seller_a, category, "2000.00")
    b_product = _product(db, seller_b, category, "3000.00")

    _add_to_cart(client, token, main_product)
    _add_to_cart(client, token, a_product)
    _add_to_cart(client, token, b_product)

    response = _checkout(client, token, address)
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    groups = {g["seller_name"]: g for g in data["fulfillment_groups"]}
    assert set(groups) == {"LEL Store", "Ada Gadgets", "Bola Motors"}
    assert Decimal(str(groups["LEL Store"]["delivery_fee"])) == Decimal("1500.00")
    assert Decimal(str(groups["Ada Gadgets"]["delivery_fee"])) == Decimal("500.00")
    assert Decimal(str(groups["Bola Motors"]["delivery_fee"])) == Decimal("700.00")
    assert groups["Ada Gadgets"]["delivery_policy"] == "seller"

    # 6000 items + 1500 main + 500 + 700 = 8700, all priced by the backend.
    assert Decimal(str(data["total_amount"])) == Decimal("8700.00")

    order = _refresh_order(db, data["order_id"])
    assert Decimal(str(order.delivery_fee)) == Decimal("2700.00")
    assert len(order.fulfillment_groups) == 3
    item_group_ids = {str(item.fulfillment_group_id) for item in order.order_items}
    assert len(item_group_ids) == 3


def test_recheckout_rebuilds_without_duplicate_groups(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00")

    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, token, _product(db, seller, category, "2000.00"))

    first = _checkout(client, token, address)
    assert first.status_code == 200, first.text
    order_id = first.json()["data"]["order_id"]

    second = _checkout(client, token, address)
    assert second.status_code == 200, second.text
    assert len(second.json()["data"]["fulfillment_groups"]) == 2

    order = _refresh_order(db, order_id)
    assert len(order.fulfillment_groups) == 2
    assert Decimal(str(order.delivery_fee)) == Decimal("2000.00")


# ---------------- Coverage validation ----------------


def test_seller_without_coverage_rejects_checkout(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)

    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00", state="Abia")

    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, token, _product(db, seller, category, "2000.00"))

    response = _checkout(client, token, address)
    assert response.status_code == 400, response.text
    detail = response.json()["message"]
    assert "Ada Gadgets" in detail
    assert "does not deliver to Lagos" in detail

    # Nothing was committed by the rejected checkout.
    db.rollback()
    order = db.query(Order).one()
    assert order.fulfillment_groups == []
    assert Decimal(str(order.delivery_fee or 0)) == Decimal("0.00")


def test_checkout_summary_flags_seller_items_for_pickup_guard(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)

    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    main_only = client.get("/checkout/summary", headers=_auth(token))
    assert main_only.status_code == 200, main_only.text
    assert main_only.json()["data"]["summary"]["has_seller_items"] is False

    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00")
    _add_to_cart(client, token, _product(db, seller, category, "2000.00"))

    mixed = client.get("/checkout/summary", headers=_auth(token))
    assert mixed.status_code == 200, mixed.text
    assert mixed.json()["data"]["summary"]["has_seller_items"] is True


def test_pickup_rejects_independent_seller_items(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00")

    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, token, _product(db, seller, category, "2000.00"))

    response = client.post(
        "/checkout/process",
        headers=_auth(token),
        json={"delivery_type": "pickup"},
    )
    assert response.status_code == 400, response.text
    assert "Pickup is only available for LEL Store items" in response.json()["message"]


def test_unapproved_seller_cannot_be_ordered(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    seller = _seller(db, "Ada Gadgets")
    seller.account_status = "pending"
    seller.kyc_status = "pending"
    db.commit()

    product = _product(db, seller, category, "2000.00")
    response = client.post(
        "/orders/",
        headers=_auth(token),
        json={"product_id": str(product.id), "quantity": 1},
    )
    assert response.status_code == 400, response.text
    assert "not currently accepting orders" in response.json()["message"]


# ---------------- Cancellation and cart edits ----------------


def test_cancelling_order_cancels_every_group(client, db):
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

    cancel = client.post(f"/orders/{order_id}/cancel", headers=_auth(token))
    assert cancel.status_code == 200, cancel.text

    order = _refresh_order(db, order_id)
    assert order.status == "cancelled"
    assert {group.status for group in order.fulfillment_groups} == {"cancelled"}
    assert {item.status for item in order.order_items} == {"cancelled"}


def test_removing_last_item_of_a_seller_drops_their_group_and_fee(client, db):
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

    order = _refresh_order(db, order_id)
    seller_item = next(
        item for item in order.order_items
        if item.fulfillment_group.delivery_policy == "seller"
    )

    response = client.delete(
        f"/orders/{order_id}/items/{seller_item.id}", headers=_auth(token)
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert len(data["fulfillment_groups"]) == 1
    assert Decimal(str(data["delivery_fee"])) == Decimal("1500.00")
    assert Decimal(str(data["total_amount"])) == Decimal("2500.00")

    order = _refresh_order(db, order_id)
    assert len(order.fulfillment_groups) == 1
    assert Decimal(str(order.delivery_fee)) == Decimal("1500.00")


# ---------------- Snapshot behaviour ----------------


def test_group_snapshots_survive_a_later_price_change(client, db):
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00")

    _add_to_cart(client, token, _product(db, seller, category, "2000.00"))
    checkout = _checkout(client, token, address)
    assert checkout.status_code == 200, checkout.text
    order_id = checkout.json()["data"]["order_id"]

    # Seller raises their Lagos price after the order is placed.
    coverage = db.query(SellerDeliveryState).filter_by(seller_id=seller.id).one()
    coverage.delivery_price = Decimal("9000.00")
    db.commit()

    order = _refresh_order(db, order_id)
    group = order.fulfillment_groups[0]
    assert Decimal(str(group.delivery_fee)) == Decimal("500.00")
    assert Decimal(str(order.total_amount)) == Decimal("2500.00")

    # The public order response reports the snapshot, not today's price.
    response = client.get(f"/orders/{order_id}", headers=_auth(token))
    assert response.status_code == 200, response.text
    body = response.json()["data"]
    assert Decimal(str(body["fulfillment_groups"][0]["delivery_fee"])) == Decimal("500.00")


def test_quantity_change_updates_group_subtotal_only(client, db):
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

    order = _refresh_order(db, order_id)
    seller_item = next(
        item for item in order.order_items
        if item.fulfillment_group.delivery_policy == "seller"
    )

    response = client.put(
        f"/orders/{order_id}/items/{seller_item.id}?quantity=3",
        headers=_auth(token),
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]

    seller_group = next(
        g for g in data["fulfillment_groups"] if g["delivery_policy"] == "seller"
    )
    assert Decimal(str(seller_group["subtotal"])) == Decimal("6000.00")
    assert Decimal(str(seller_group["delivery_fee"])) == Decimal("500.00")
    # 1000 main + 6000 seller + 1500 main delivery + 500 seller delivery
    assert Decimal(str(data["total_amount"])) == Decimal("9000.00")


def test_mixed_cart_pays_server_total_and_blocks_suspended_seller(client, db):
    import pytest
    from fastapi import HTTPException

    from core.payment_validation import validate_order_payment

    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    seller = _seller(db, "Ada Gadgets")
    _cover(db, seller, "500.00")
    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, token, _product(db, seller, category, "2000.00"))

    response = _checkout(client, token, address)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    order = _refresh_order(db, data["order_id"])

    # The mixed-cart total (items + main fee + seller fee) is what must be paid.
    validate_order_payment(db, str(profile.id), order, data["total_amount"], is_installment=False)
    with pytest.raises(HTTPException):
        validate_order_payment(db, str(profile.id), order, "4500.00", is_installment=False)

    # A seller suspended between checkout and payment blocks the payment.
    seller.account_status = "suspended"
    db.commit()
    with pytest.raises(HTTPException) as err:
        validate_order_payment(db, str(profile.id), order, data["total_amount"], is_installment=False)
    assert err.value.status_code == 400
