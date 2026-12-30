"""Cross-surface notification consistency (customer, seller, admin).

These tests deliberately do NOT stub out notification creation: Celery task
dispatch is already a no-op in tests, so an in-app row only exists if the
service used the post-commit notification path rather than relying on a
Celery task to create it later.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from core import tasks
from core.flutterwave_service import flutterwave_service
from core.model import (
    DeliveryState,
    Notification,
    Order,
    OrderGroupRefund,
    OrderItem,
    User,
)
from core.notifications_service import get_or_create_preferences
from core.system_settings_service import system_settings_service
from tests.test_mixed_cart_checkout import _auth, _customer, _product, _setup
from tests.test_seller_finance import (
    _admin,
    _group,
    _paid_mixed_order,
    _ready_seller,
    _seller_token,
    _ship,
)

D = Decimal


def _notes(db, user_id, title=None):
    db.expire_all()
    query = db.query(Notification).filter(Notification.user_id == user_id)
    if title:
        query = query.filter(Notification.title == title)
    return query.all()


def _onboard(db, seller):
    """Provide the seller profile fields required to manage orders."""
    state = db.query(DeliveryState).filter(DeliveryState.state_name == "Lagos").first()
    seller.contact_email = f"{uuid.uuid4().hex[:6]}@seller.example.com"
    seller.contact_phone = "08031234567"
    seller.store_state_id = state.id
    seller.store_city = "Ikeja"
    seller.store_address = "12 Seller Street"
    seller.onboarding_completed_at = datetime.utcnow()
    db.commit()


def test_seller_fulfilment_notifies_buyer_and_respects_preferences(
    client, db, monkeypatch
):
    ctx = _paid_mixed_order(client, db)
    _onboard(db, ctx["a"])
    order = ctx["order"]
    group = _group(db, order, ctx["a"])
    seller_token = _seller_token(db, ctx["a"])

    emails = []
    monkeypatch.setattr(
        tasks.send_notification_email,
        "delay",
        lambda **kwargs: emails.append(kwargs),
    )

    processing = client.patch(
        f"/seller/orders/{group.id}/fulfilment",
        headers=_auth(seller_token),
        json={"status": "processing"},
    )
    assert processing.status_code == 200, processing.text

    [note] = _notes(db, order.buyer_id, "Order Items Processing")
    assert "Ada Gadgets is preparing your items" in note.message
    assert any(kw["to_email"] for kw in emails), "allowed preference queues email"

    # Buyer switches off order-update emails: in-app still records the event,
    # but no email is queued for the next fulfilment change.
    prefs = get_or_create_preferences(db, str(order.buyer_id))
    prefs.email_order_updates = False
    db.commit()
    emails.clear()

    shipped = client.patch(
        f"/seller/orders/{group.id}/fulfilment",
        headers=_auth(seller_token),
        json={"status": "shipped", "carrier": "GIG", "tracking_number": "TRK-1"},
    )
    assert shipped.status_code == 200, shipped.text
    [shipped_note] = _notes(db, order.buyer_id, "Order Items Shipped")
    assert "Tracking: TRK-1" in shipped_note.message
    assert emails == [], "buyer opted out of order-update emails"


def test_admin_main_store_fulfilment_persists_buyer_notice(client, db):
    ctx = _paid_mixed_order(client, db)
    order = ctx["order"]
    main_group = _group(db, order, ctx["main"])
    _, admin_token = _admin(db)

    r = client.patch(
        f"/seller/orders/{main_group.id}/fulfilment",
        headers=_auth(admin_token),
        json={"status": "processing"},
    )
    assert r.status_code == 200, r.text

    [note] = _notes(db, order.buyer_id, "Order Items Processing")
    assert "LEL Store is preparing your items" in note.message
    assert note.data and '"actor_role": "admin"' in note.data


def test_receipt_confirmation_notifies_buyer_and_seller(client, db):
    ctx = _paid_mixed_order(client, db)
    order = ctx["order"]
    group_a = _group(db, order, ctx["a"])
    _ship(db, group_a)

    confirmed = client.post(
        f"/orders/{order.id}/groups/{group_a.id}/confirm-receipt",
        headers=_auth(ctx["token"]),
    )
    assert confirmed.status_code == 200, confirmed.text

    buyer_notes = _notes(db, order.buyer_id, "Order Items Delivered")
    assert any("Thanks for confirming" in note.message for note in buyer_notes)
    [seller_note] = _notes(db, ctx["a"].user_id, "Receipt confirmed")
    assert seller_note.message.startswith("The customer confirmed")

    group_b = _group(db, order, ctx["b"])
    _ship(db, group_b)
    _, admin_token = _admin(db)
    admin_confirmed = client.post(
        f"/admin/orders/{order.id}/groups/{group_b.id}/confirm-delivery",
        headers=_auth(admin_token),
        json={"note": "Courier proof of delivery"},
    )
    assert admin_confirmed.status_code == 200, admin_confirmed.text

    buyer_notes = _notes(db, order.buyer_id, "Order Items Delivered")
    assert any("LEL Store confirmed delivery" in note.message for note in buyer_notes)
    [seller_b_note] = _notes(db, ctx["b"].user_id, "Receipt confirmed")
    assert "LEL confirmed order" in seller_b_note.message


def test_refund_failure_notifies_buyer_seller_and_admin(client, db, monkeypatch):
    ctx = _paid_mixed_order(client, db)
    _onboard(db, ctx["a"])
    order = ctx["order"]
    seller_token = _seller_token(db, ctx["a"])
    admin_user, admin_token = _admin(db)
    group = _group(db, order, ctx["a"])

    cancelled = client.post(
        f"/seller/orders/{group.id}/cancel",
        headers=_auth(seller_token),
        json={"reason": "Out of stock"},
    )
    assert cancelled.status_code == 200, cancelled.text
    refund = (
        db.query(OrderGroupRefund)
        .filter(OrderGroupRefund.group_id == group.id)
        .one()
    )

    monkeypatch.setattr(
        flutterwave_service,
        "initiate_refund",
        lambda *args, **kwargs: {"status": "error", "message": "Provider declined"},
    )
    failed = client.post(
        f"/admin/refunds/{refund.id}/approve", headers=_auth(admin_token)
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "failed"

    [buyer_note] = _notes(db, order.buyer_id, "Refund failed")
    assert "could not send" in buyer_note.message
    [seller_note] = _notes(db, ctx["a"].user_id, "Refund failed")
    assert "could not be sent automatically" in seller_note.message
    [admin_note] = _notes(db, admin_user.id, "Refund failed")
    assert "Provider declined" in admin_note.message


def test_refund_rejection_notifies_buyer_and_seller(client, db):
    ctx = _paid_mixed_order(client, db)
    _onboard(db, ctx["a"])
    order = ctx["order"]
    seller_token = _seller_token(db, ctx["a"])
    _, admin_token = _admin(db)
    group = _group(db, order, ctx["a"])

    client.post(
        f"/seller/orders/{group.id}/cancel",
        headers=_auth(seller_token),
        json={"reason": "Out of stock"},
    )
    refund = (
        db.query(OrderGroupRefund)
        .filter(OrderGroupRefund.group_id == group.id)
        .one()
    )
    rejected = client.post(
        f"/admin/refunds/{refund.id}/reject",
        headers=_auth(admin_token),
        json={"reason": "Please ship the item"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"

    [buyer_note] = _notes(db, order.buyer_id, "Refund request declined")
    assert "Please ship the item" in buyer_note.message
    [seller_note] = _notes(db, ctx["a"].user_id, "Refund request declined")
    assert "Please ship the item" in seller_note.message


def test_failed_and_unknown_payouts_alert_admins(client, db, monkeypatch):
    ctx, seller, token = _ready_seller(client, db, monkeypatch)
    admin_user, admin_token = _admin(db)

    failed_request = client.post(
        "/seller/payouts",
        headers=_auth(token),
        json={"amount": "2000.00", "idempotency_key": uuid.uuid4().hex},
    )
    assert failed_request.status_code == 201, failed_request.text
    monkeypatch.setattr(
        flutterwave_service,
        "create_transfer",
        lambda **kwargs: {
            "outcome": "rejected",
            "id": None,
            "status": "FAILED",
            "message": "Insufficient balance",
        },
    )
    failed = client.post(
        f"/admin/payouts/{failed_request.json()['id']}/approve",
        headers=_auth(admin_token),
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "failed"

    seller_notes = _notes(db, seller.user_id, "Payout update")
    assert any(
        "failed" in note.message and "Insufficient balance" in note.message
        for note in seller_notes
    )
    [admin_note] = _notes(db, admin_user.id, "Payout failed")
    assert "Insufficient balance" in admin_note.message

    unknown_request = client.post(
        "/seller/payouts",
        headers=_auth(token),
        json={"amount": "1000.00", "idempotency_key": uuid.uuid4().hex},
    )
    assert unknown_request.status_code == 201, unknown_request.text
    monkeypatch.setattr(
        flutterwave_service,
        "create_transfer",
        lambda **kwargs: {
            "outcome": "unknown",
            "id": None,
            "status": None,
            "message": "timeout",
        },
    )
    unknown = client.post(
        f"/admin/payouts/{unknown_request.json()['id']}/approve",
        headers=_auth(admin_token),
    )
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["status"] == "processing"
    assert unknown.json()["provider_status"] == "unknown"

    admin_notes = _notes(db, admin_user.id, "Payout transfer needs review")
    assert len(admin_notes) == 1
    assert "no clear answer" in admin_notes[0].message


def test_legacy_order_status_persists_notice_and_queues_email(client, db, monkeypatch):
    _, category = _setup(db)
    _, profile = _customer(db)
    # Legacy orders without Seller Order groups keep the single-order flow.
    from core.model import StoreProfile
    main = db.query(StoreProfile).filter(StoreProfile.is_main_store.is_(True)).one()
    product = _product(db, main, category, "10000.00")
    order = Order(
        buyer_id=profile.id,
        total_amount=Decimal("10000.00"),
        delivery_fee=Decimal("0.00"),
        delivery_type="pickup",
        pickup_location="LEL Store Ikeja",
        status="paid",
    )
    db.add(order)
    db.flush()
    db.add(
        OrderItem(
            order_id=order.id,
            product_id=product.id,
            quantity=1,
            price=Decimal("10000.00"),
            status="paid",
        )
    )
    db.commit()
    db.refresh(order)

    _, admin_token = _admin(db)
    emails = []
    monkeypatch.setattr(
        tasks.send_order_shipped_email,
        "delay",
        lambda *args, **kwargs: emails.append(args),
    )
    response = client.patch(
        f"/orders/{order.id}/status",
        headers=_auth(admin_token),
        json={"status": "shipped", "notes": "Ready for pickup"},
    )
    assert response.status_code == 200, response.text

    [note] = _notes(db, order.buyer_id, "Order Items Shipped")
    assert "ready for collection" in note.message
    assert len(emails) == 1
    assert emails[0][0] == profile.user.email
    assert str(order.id) in emails[0][2]


def test_admin_notification_email_respects_db_preferences(db, monkeypatch):
    opted_out, _ = _admin(db)
    prefs = get_or_create_preferences(db, str(opted_out.id))
    prefs.email_system_announcements = False
    db.commit()

    emails = []
    monkeypatch.setattr(
        tasks.send_notification_email,
        "delay",
        lambda **kwargs: emails.append(kwargs),
    )
    system_settings_service.notify_admins(
        db,
        event_key="system_alert",
        title="Ops alert",
        message="Something needs attention",
        data={"source": "test"},
    )
    assert len(_notes(db, opted_out.id, "Ops alert")) == 1, "in-app row still created"
    assert emails == [], "admin opted out of system announcement emails"

    opted_in = User(
        email=f"admin-{uuid.uuid4().hex[:6]}@example.com",
        role="admin",
        email_verified=True,
    )
    db.add(opted_in)
    db.commit()
    system_settings_service.notify_admins(
        db,
        event_key="system_alert",
        title="Ops alert 2",
        message="A second alert",
        data={"source": "test"},
    )
    assert any(kw.get("to_email") == opted_in.email for kw in emails)
    assert emails and all(kw.get("to_email") != opted_out.email for kw in emails)
