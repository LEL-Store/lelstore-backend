"""Payment integrity on order and agreement payments.

Covers: the client amount must equal what the server says is owed, payers can
only pay their own orders/agreements, an order must be checked out before it
is paid, completion is idempotent, late money never revives a cancelled
order, and nobody can mark an order paid without the money.
"""

import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException

from core.model import (
    Address,
    Category,
    GeneralAgreement,
    Notification,
    Order,
    OrderFulfillmentGroup,
    OrderItem,
    Payment,
    Product,
    Profile,
    StoreProfile,
    User,
)
from core.order import order_service
from core.payment_service import payment_service
from core.payment_validation import (
    validate_agreement_payment,
    validate_order_payment,
)


# ---------------------------------------------------------------- fixtures
def make_customer(db, email=None):
    user = User(email=email or f"{uuid.uuid4().hex[:8]}@test.local", role="customer")
    db.add(user)
    db.flush()
    db.add(Profile(id=user.id, name="Test Customer"))
    db.flush()
    return user


def make_product(db, price="10000.00", stock=10):
    store = db.query(StoreProfile).filter(StoreProfile.is_main_store.is_(True)).first()
    if store is None:
        store = StoreProfile(business_name="LEL Store", is_main_store=True)
        db.add(store)
        db.flush()
    category = db.query(Category).first()
    if category is None:
        category = Category(name="General")
        db.add(category)
        db.flush()
    product = Product(
        seller_id=store.id,
        category_id=category.id,
        name=f"Product {uuid.uuid4().hex[:6]}",
        price=Decimal(price),
        stock_quantity=stock,
        status="active",
    )
    db.add(product)
    db.flush()
    return product


def make_checked_out_order(db, buyer, product, *, qty=2, fee="1500.00", status="processing"):
    address = Address(
        user_id=buyer.id,
        title="Home",
        street_address="1 Test Road",
        city="Ikeja",
        state_province="Lagos",
        postal_code="100001",
        country="Nigeria",
    )
    db.add(address)
    db.flush()
    subtotal = Decimal(product.price) * qty
    order = Order(
        buyer_id=buyer.id,
        total_amount=subtotal + Decimal(fee),
        delivery_fee=Decimal(fee),
        delivery_type="delivery",
        delivery_address=address.id,
        status=status,
    )
    db.add(order)
    db.flush()
    group = OrderFulfillmentGroup(
        order_id=order.id, seller_id=product.seller_id, subtotal=subtotal,
        delivery_fee=Decimal(fee), delivery_policy="main_store", status=status,
    )
    db.add(group)
    db.flush()
    db.add(OrderItem(order_id=order.id, product_id=product.id, quantity=qty,
                     price=product.price, status=status, fulfillment_group_id=group.id))
    db.commit()
    db.refresh(order)
    return order


def make_payment(db, order, amount, status="pending", payment_type="order"):
    ref = f"LEL_{uuid.uuid4().hex[:10].upper()}"
    payment = Payment(
        order_id=order.id,
        buyer_id=order.buyer_id,
        amount=Decimal(str(amount)),
        status=status,
        payment_category="order",
        payment_type=payment_type,
        transaction_id=ref,
        reference=ref,
        payment_method="flutterwave",
        transaction_metadata={"flw_id": 123456, "channel": "bank_transfer"},
    )
    db.add(payment)
    db.commit()
    return payment


@pytest.fixture()
def flw_success(monkeypatch):
    """Make Flutterwave verification report a successful charge for the payment."""

    def _install(payment):
        def fake_verify(transaction_id):
            return {
                "status": "success",
                "data": {
                    "id": transaction_id,
                    "tx_ref": payment.reference,
                    "amount": float(payment.amount),
                    "currency": "NGN",
                    "status": "successful",
                },
            }

        monkeypatch.setattr(payment_service.flw, "verify_transaction", fake_verify)

    return _install


# ------------------------------------------------- order payment validation
def test_order_payment_accepts_exact_outstanding_amount(db):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    validate_order_payment(db, str(buyer.id), order, "21500.00", is_installment=False)


@pytest.mark.parametrize("amount", ["1.00", "21499.99", "21500.01", "50000"])
def test_order_payment_rejects_any_other_amount(db, amount):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    with pytest.raises(HTTPException) as err:
        validate_order_payment(db, str(buyer.id), order, amount, is_installment=False)
    assert err.value.status_code == 400
    assert "21,500.00" in err.value.detail


def test_order_payment_rejects_another_customers_order(db):
    owner = make_customer(db)
    stranger = make_customer(db)
    order = make_checked_out_order(db, owner, make_product(db))
    with pytest.raises(HTTPException) as err:
        validate_order_payment(db, str(stranger.id), order, "21500.00", is_installment=False)
    assert err.value.status_code == 403


def test_order_payment_requires_checkout(db):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db), status="pending")
    order.delivery_address = None
    db.commit()
    with pytest.raises(HTTPException) as err:
        validate_order_payment(db, str(buyer.id), order, "21500.00", is_installment=False)
    assert err.value.status_code == 400
    assert "checkout" in err.value.detail.lower()


def test_order_payment_rejects_cancelled_and_paid_orders(db):
    buyer = make_customer(db)
    product = make_product(db)
    for state in ("cancelled", "paid"):
        order = make_checked_out_order(db, buyer, product, status=state)
        with pytest.raises(HTTPException) as err:
            validate_order_payment(db, str(buyer.id), order, "21500.00", is_installment=False)
        assert err.value.status_code == 400


def test_order_payment_rejects_inconsistent_stored_total(db):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    order.total_amount = Decimal("100.00")
    db.commit()
    with pytest.raises(HTTPException) as err:
        validate_order_payment(db, str(buyer.id), order, "100.00", is_installment=False)
    assert err.value.status_code == 409


def test_bank_transfer_rejects_wrong_amount_before_calling_provider(db, monkeypatch):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    monkeypatch.setattr("core.payment_service.redis_client.acquire_lock", lambda *a, **k: "t")
    monkeypatch.setattr("core.payment_service.redis_client.release_lock", lambda *a, **k: None)

    def provider_must_not_be_called(**kwargs):
        raise AssertionError("Flutterwave was called with an unvalidated amount")

    monkeypatch.setattr(payment_service.flw, "charge_bank_transfer", provider_must_not_be_called)
    with pytest.raises(HTTPException) as err:
        payment_service.initialize_bank_transfer_payment(
            db, str(buyer.id), email=buyer.email, amount_naira=Decimal("1.00"),
            category="order", order_id=str(order.id),
        )
    assert err.value.status_code == 400
    assert db.query(Payment).count() == 0


def test_order_payment_requires_the_checkout_split(db):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    for group in list(order.fulfillment_groups):
        db.delete(group)
    db.commit()
    db.refresh(order)
    with pytest.raises(HTTPException) as err:
        validate_order_payment(db, str(buyer.id), order, "21500.00", is_installment=False)
    assert err.value.status_code == 400


def test_order_payment_rejects_split_that_no_longer_adds_up(db):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    order.fulfillment_groups[0].delivery_fee = Decimal("0.00")
    db.commit()
    with pytest.raises(HTTPException) as err:
        validate_order_payment(db, str(buyer.id), order, "21500.00", is_installment=False)
    assert err.value.status_code == 409


# --------------------------------------------- agreement payment validation
def make_agreement(db, user, *, total="1000000.00", remaining="600000.00", status="active"):
    store = db.query(StoreProfile).first() or StoreProfile(business_name="LEL Store", is_main_store=True)
    db.add(store)
    db.flush()
    agreement = GeneralAgreement(
        seller_id=store.id,
        user_id=user.id,
        asset_type="automotive",
        asset_id=uuid.uuid4(),
        total_price=Decimal(total),
        remaining_balance=Decimal(remaining),
        plan_type="flexible",
        payment_plan="monthly",
        status=status,
    )
    db.add(agreement)
    db.commit()
    return agreement


def test_agreement_payment_rules(db):
    owner = make_customer(db)
    stranger = make_customer(db)
    agreement = make_agreement(db, owner)

    validate_agreement_payment(str(owner.id), agreement, "asset_installment", "100000")
    validate_agreement_payment(str(owner.id), agreement, "full_pay", "600000")

    cases = [
        (str(stranger.id), "asset_installment", "100000", 403),
        (str(owner.id), "asset_installment", "600000.01", 400),
        (str(owner.id), "full_pay", "100000", 400),
        (str(owner.id), "asset_installment", "0", 400),
    ]
    for user_id, category, amount, code in cases:
        with pytest.raises(HTTPException) as err:
            validate_agreement_payment(user_id, agreement, category, amount)
        assert err.value.status_code == code


def test_agreement_payment_rejects_closed_agreements(db):
    owner = make_customer(db)
    for state in ("completed", "cancelled", "pending_review"):
        agreement = make_agreement(db, owner, status=state)
        with pytest.raises(HTTPException) as err:
            validate_agreement_payment(str(owner.id), agreement, "asset_installment", "1000")
        assert err.value.status_code == 400


# ----------------------------------------------------------- completion
def test_completion_is_idempotent(db, flw_success):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    payment = make_payment(db, order, "21500.00")
    flw_success(payment)

    first = payment_service.verify_transaction(db, payment.reference)
    second = payment_service.verify_transaction(db, payment.reference)

    assert first["completed"] and second["completed"]
    db.refresh(order)
    db.refresh(payment)
    assert order.status == "paid"
    assert payment.status == "completed"
    confirmations = db.query(Notification).filter(
        Notification.user_id == buyer.id,
        Notification.type == "payment_successful",
    ).count()
    assert confirmations == 1


def test_late_payment_never_revives_a_cancelled_order(db, flw_success):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    payment = make_payment(db, order, "21500.00")
    order.status = "cancelled"
    db.commit()
    flw_success(payment)

    payment_service.verify_transaction(db, payment.reference)

    db.refresh(order)
    db.refresh(payment)
    assert order.status == "cancelled"
    assert payment.status == "completed"
    assert payment.transaction_metadata["needs_refund"] is True
    assert payment.transaction_metadata["review_reason"] == "order_not_payable"


def test_underpaying_legacy_payment_does_not_mark_order_paid(db, flw_success):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    payment = make_payment(db, order, "5000.00")  # staged before validation existed
    flw_success(payment)

    payment_service.verify_transaction(db, payment.reference)

    db.refresh(order)
    db.refresh(payment)
    assert order.status == "processing"
    assert payment.transaction_metadata["review_reason"] == "underpaid"


# ------------------------------------------------------- admin mark-paid
def test_admin_cannot_mark_unpaid_order_paid(db):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    with pytest.raises(HTTPException) as err:
        order_service.update_order_status(db, order.id, "paid", user_role="admin")
    assert err.value.status_code == 400
    db.refresh(order)
    assert order.status == "processing"


def test_admin_can_mark_paid_when_payments_cover_total(db):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    make_payment(db, order, "21500.00", status="completed")
    order_service.update_order_status(db, order.id, "paid", user_role="admin")
    db.refresh(order)
    assert order.status == "paid"
    assert {item.status for item in order.order_items} == {"paid"}


def test_admin_reverify_completes_a_missed_webhook(client, db, flw_success, monkeypatch):
    from core.auth import create_access_token

    admin = User(email="admin@test.local", role="admin")
    db.add(admin)
    db.commit()
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    payment = make_payment(db, order, "21500.00")
    flw_success(payment)

    token = create_access_token({"sub": str(admin.id), "role": "admin"})
    response = client.post(
        f"/admin/orders/{order.id}/reverify-payment",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["order_status"] == "paid"


# ------------------------------------------------------ end-to-end API flow
def test_cart_checkout_and_transfer_flow(client, db, monkeypatch):
    from core.auth import create_access_token
    from core.model import SystemSettings

    db.add(SystemSettings(scope="default", store_pickup_location="Ikeja store"))
    buyer = make_customer(db)
    buyer.email_verified = True
    product = make_product(db, price="10000.00", stock=5)
    db.commit()
    headers = {"Authorization": f"Bearer {create_access_token({'sub': str(buyer.id), 'role': 'customer'})}"}

    added = client.post("/orders/", json={"product_id": str(product.id), "quantity": 2}, headers=headers)
    assert added.status_code == 201, added.text
    order_id = added.json()["data"]["id"]

    # Paying before checkout is refused.
    monkeypatch.setattr("core.payment_service.redis_client.acquire_lock", lambda *a, **k: "t")
    monkeypatch.setattr("core.payment_service.redis_client.release_lock", lambda *a, **k: None)
    early = client.post("/payments/initialize-bank-transfer", headers=headers, json={
        "order_id": order_id, "category": "order", "amount": 20000, "email": buyer.email,
    })
    assert early.status_code == 400, early.text

    checkout = client.post("/checkout/process", headers=headers, json={"delivery_type": "pickup"})
    assert checkout.status_code == 200, checkout.text
    total = checkout.json()["data"]["total_amount"]
    assert Decimal(str(total)) == Decimal("20000.00")
    assert Decimal(str(checkout.json()["data"]["subtotal"])) == Decimal("20000.00")
    assert Decimal(str(checkout.json()["data"]["delivery_fee"])) == Decimal("0.00")

    monkeypatch.setattr(payment_service.flw, "charge_bank_transfer", lambda **kw: {
        "status": "success",
        "data": {"id": 1, "flw_ref": "F", "amount": kw["amount"]},
        "meta": {"authorization": {"transfer_account": "0123456789", "transfer_bank": "Test Bank",
                                   "account_expiration": None}},
    })
    wrong = client.post("/payments/initialize-bank-transfer", headers=headers, json={
        "order_id": order_id, "category": "order", "amount": 100, "email": buyer.email,
    })
    assert wrong.status_code == 400, wrong.text

    right = client.post("/payments/initialize-bank-transfer", headers=headers, json={
        "order_id": order_id, "category": "order", "amount": total, "email": buyer.email,
    })
    assert right.status_code == 200, right.text

    # Local mock Flutterwave verification must complete the pending transfer
    # using the stored ledger's reference and amount (not the mock's MOCK/0).
    reference = right.json()["data"]["reference"]
    verified = client.post("/payments/verify", headers=headers, json={"reference": reference})
    assert verified.status_code == 200, verified.text
    assert verified.json()["success"] is True

    payment = db.query(Payment).filter(Payment.reference == reference).one()
    order = db.query(Order).filter(Order.id == order_id).one()
    db.refresh(payment)
    db.refresh(order)
    assert payment.status == "completed"
    assert order.status == "paid"

    # A second verify is idempotent.
    again = client.post("/payments/verify", headers=headers, json={"reference": reference})
    assert again.status_code == 200, again.text


def test_successful_provider_response_with_wrong_ledger_is_rejected(db, monkeypatch):
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    payment = make_payment(db, order, "21500.00")

    def fake_verify(transaction_id):
        return {
            "status": "success",
            "data": {
                "id": transaction_id,
                "tx_ref": payment.reference,
                "amount": 1.00,
                "currency": "NGN",
                "status": "successful",
            },
        }

    monkeypatch.setattr(payment_service.flw, "verify_transaction", fake_verify)

    result = payment_service.verify_transaction(db, payment.reference)

    assert result["completed"] is False
    db.refresh(order)
    db.refresh(payment)
    assert payment.status == "pending"
    assert order.status == "processing"


def test_verify_route_does_not_report_success_status_on_ledger_mismatch(client, db, monkeypatch):
    from core.auth import create_access_token

    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    payment = make_payment(db, order, "21500.00")

    def fake_verify(transaction_id):
        return {
            "status": "success",
            "data": {
                "id": transaction_id,
                "tx_ref": payment.reference,
                "amount": 1.00,
                "currency": "NGN",
                "status": "successful",
            },
        }

    monkeypatch.setattr(payment_service.flw, "verify_transaction", fake_verify)
    headers = {"Authorization": f"Bearer {create_access_token({'sub': str(buyer.id), 'role': 'customer'})}"}

    response = client.post("/payments/verify", headers=headers, json={"reference": payment.reference})

    assert response.status_code == 402, response.text
    body = response.json()
    detail = body.get("detail") or body.get("message") or ""
    assert "Payment status: successful" not in detail
    assert "matched" in detail.lower()
