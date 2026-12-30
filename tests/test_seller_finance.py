"""Phase 9: seller ledger, settlement holds, group refunds and payouts.

No real money moves: transfers are mocked unless PAYOUT_TRANSFERS_ENABLED,
and refunds use the Flutterwave client's mock mode (no keys in tests).
"""

import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from core.auth import create_access_token, hashpassword
from core.commission_service import commission_service
from core.flutterwave_service import flutterwave_service
from core.model import (
    Dispute,
    OrderFulfillmentGroup,
    OrderGroupRefund,
    Payment,
    SellerLedgerEntry,
    SellerPayout,
    SellerPayoutAccount,
    SellerSettlement,
    StoreProfile,
    User,
)
from core.order import mark_order_paid
from core.payout_service import names_match, payout_service
from core.seller_ledger import ledger_service, settlement_service
from tests.test_mixed_cart_checkout import (
    _add_to_cart,
    _auth,
    _checkout,
    _cover,
    _customer,
    _lagos_address,
    _product,
    _refresh_order,
    _seller,
    _setup,
)

D = Decimal
PASSWORD = "SellerPass1!"


# ---------------------------------------------------------------- helpers
def _admin(db):
    admin = User(email=f"admin-{uuid.uuid4().hex[:6]}@example.com", role="admin")
    db.add(admin)
    db.commit()
    return admin, create_access_token({"sub": str(admin.id), "role": "admin"})


def _seller_token(db, seller):
    user = db.query(User).filter(User.id == seller.user_id).one()
    user.hashed_password = hashpassword(PASSWORD)
    db.commit()
    return create_access_token({"sub": str(user.id), "role": "seller"})


def _paid_mixed_order(client, db, *, rate="10.00", qty=2):
    """Main 1000 + Ada 2000 x qty (+500 fee) + Bola 3000 (+700 fee), paid."""
    admin, _ = _admin(db)
    commission_service.set_rule(
        db, admin_user_id=str(admin.id), rate_percent=D(rate),
        calculation_method="per_product", reason="test",
    )
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    a, b = _seller(db, "Ada Gadgets"), _seller(db, "Bola Motors")
    _cover(db, a, "500.00")
    _cover(db, b, "700.00")
    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, token, _product(db, a, category, "2000.00"), quantity=qty)
    _add_to_cart(client, token, _product(db, b, category, "3000.00"))
    response = _checkout(client, token, address)
    assert response.status_code == 200, response.text
    order = _refresh_order(db, response.json()["data"]["order_id"])
    db.add(Payment(
        order_id=order.id, buyer_id=order.buyer_id, amount=order.total_amount,
        status="completed", payment_category="order", payment_type="order",
        transaction_id=f"LEL_{uuid.uuid4().hex[:8]}", reference=f"LEL_{uuid.uuid4().hex[:8]}",
        payment_method="flutterwave", transaction_metadata={"flw_id": 777001},
    ))
    mark_order_paid(db, order)
    db.commit()
    return {"order": order, "a": a, "b": b, "token": token, "main": main, "category": category}


def _group(db, order, seller):
    return (
        db.query(OrderFulfillmentGroup)
        .filter(OrderFulfillmentGroup.order_id == order.id, OrderFulfillmentGroup.seller_id == seller.id)
        .one()
    )


def _ship(db, group):
    group.status = "shipped"
    for item in group.items:
        item.status = "shipped"
    db.commit()


def _bal(db, seller):
    db.expire_all()
    return ledger_service.balances(db, seller.id)


def _release_all(db, days=8):
    counts = settlement_service.release_due(db, now=datetime.now(timezone.utc) + timedelta(days=days))
    db.commit()
    return counts


def _make_available(client, db, ctx, seller_key="a"):
    seller = ctx[seller_key]
    group = _group(db, ctx["order"], seller)
    _ship(db, group)
    r = client.post(
        f"/orders/{ctx['order'].id}/groups/{group.id}/confirm-receipt", headers=_auth(ctx["token"])
    )
    assert r.status_code == 200, r.text
    _release_all(db)
    return group


def _verified_account(db, seller, monkeypatch, *, name=None):
    monkeypatch.setattr(
        flutterwave_service, "resolve_account",
        lambda number, bank: {"account_number": number, "account_name": name or seller.business_name.upper()},
    )
    return payout_service.set_account(
        db, seller, bank_code="044", account_number="0123456789", password=PASSWORD
    )


# ------------------------------------------------------------ settlement
def test_paid_order_records_pending_earnings_per_seller(client, db):
    ctx = _paid_mixed_order(client, db)
    a, b = ctx["a"], ctx["b"]
    # Ada: 4000 items - 400 commission + 500 delivery
    assert _bal(db, a)["pending"] == D("4100.00")
    assert _bal(db, b)["pending"] == D("3400.00")
    assert _bal(db, a)["available"] == D("0.00")
    settlements = db.query(SellerSettlement).filter(SellerSettlement.order_id == ctx["order"].id).all()
    assert {s.seller_id for s in settlements} == {a.id, b.id}, "main store has no settlement"
    assert all(s.status == "pending" for s in settlements)

    # Paying again (webhook replay) records nothing twice.
    mark_order_paid(db, ctx["order"])
    db.commit()
    assert _bal(db, a)["pending"] == D("4100.00")


def test_seller_marking_delivered_does_not_start_the_hold(client, db):
    ctx = _paid_mixed_order(client, db)
    group = _group(db, ctx["order"], ctx["a"])
    group.status = "delivered"
    db.commit()
    _release_all(db, days=60)
    assert _bal(db, ctx["a"])["available"] == D("0.00")
    assert settlement_service.for_group(db, group.id).status == "pending"


def test_customer_confirmation_starts_seven_day_hold_then_releases(client, db):
    ctx = _paid_mixed_order(client, db)
    a, order = ctx["a"], ctx["order"]
    group = _group(db, order, a)

    early = client.post(f"/orders/{order.id}/groups/{group.id}/confirm-receipt", headers=_auth(ctx["token"]))
    assert early.status_code == 400, "cannot confirm before the seller ships"

    _ship(db, group)
    stranger, _ = _customer(db)
    r = client.post(f"/orders/{order.id}/groups/{group.id}/confirm-receipt", headers=_auth(stranger))
    assert r.status_code == 404, "only the buyer can confirm"

    r = client.post(f"/orders/{order.id}/groups/{group.id}/confirm-receipt", headers=_auth(ctx["token"]))
    assert r.status_code == 200, r.text
    assert r.json()["data"]["group_status"] == "delivered"
    again = client.post(f"/orders/{order.id}/groups/{group.id}/confirm-receipt", headers=_auth(ctx["token"]))
    assert again.status_code == 409

    db.expire_all()
    s = settlement_service.for_group(db, group.id)
    assert s.status == "holding" and s.hold_days == 7
    assert timedelta(days=6, hours=23) < s.available_at - s.confirmed_at <= timedelta(days=7, seconds=1)

    assert _release_all(db, days=6)["released"] == 0
    assert _bal(db, a)["available"] == D("0.00")
    assert _release_all(db, days=8)["released"] == 1
    bal = _bal(db, a)
    assert (bal["pending"], bal["available"]) == (D("0.00"), D("4100.00"))
    assert _bal(db, ctx["b"])["pending"] == D("3400.00"), "other seller untouched"


def test_admin_confirms_delivery_when_customer_is_silent(client, db):
    ctx = _paid_mixed_order(client, db)
    group = _group(db, ctx["order"], ctx["a"])
    _ship(db, group)
    _, admin_token = _admin(db)
    r = client.post(
        f"/admin/orders/{ctx['order'].id}/groups/{group.id}/confirm-delivery",
        headers=_auth(admin_token), json={"note": "Courier proof of delivery"},
    )
    assert r.status_code == 200, r.text
    db.expire_all()
    assert settlement_service.for_group(db, group.id).confirmed_by == "admin"
    _release_all(db)
    assert _bal(db, ctx["a"])["available"] == D("4100.00")


def test_admin_hold_period_setting_applies_to_new_confirmations(client, db):
    ctx = _paid_mixed_order(client, db)
    _, admin_token = _admin(db)
    r = client.put("/admin/settings/payouts", headers=_auth(admin_token),
                   json={"settlement_hold_days": 3, "min_payout_amount": "500.00"})
    assert r.status_code == 200, r.text
    assert r.json()["settlement_hold_days"] == 3
    bad = client.put("/admin/settings/payouts", headers=_auth(admin_token), json={"settlement_hold_days": -1})
    assert bad.status_code == 400

    group = _group(db, ctx["order"], ctx["a"])
    _ship(db, group)
    client.post(f"/orders/{ctx['order'].id}/groups/{group.id}/confirm-receipt", headers=_auth(ctx["token"]))
    db.expire_all()
    assert settlement_service.for_group(db, group.id).hold_days == 3
    assert _release_all(db, days=4)["released"] == 1


def test_open_dispute_holds_money_until_resolved(client, db):
    ctx = _paid_mixed_order(client, db)
    order = ctx["order"]
    dispute = Dispute(user_id=order.buyer_id, order_id=order.id, title="Damaged", reason="Broken screen")
    db.add(dispute)
    db.commit()
    group = _make_available(client, db, ctx)
    bal = _bal(db, ctx["a"])
    assert (bal["held"], bal["available"]) == (D("4100.00"), D("0.00"))
    assert settlement_service.for_group(db, group.id).status == "held"

    dispute.status = "resolved"
    db.commit()
    _release_all(db)
    bal = _bal(db, ctx["a"])
    assert (bal["held"], bal["available"]) == (D("0.00"), D("4100.00"))


# ------------------------------------------------------------ refunds
def test_seller_cancel_waits_for_admin_then_refunds_and_reverses(client, db, monkeypatch):
    from core.seller_order_service import seller_order_service

    calls = []
    real = flutterwave_service.initiate_refund
    monkeypatch.setattr(
        flutterwave_service, "initiate_refund",
        lambda flw_id, amount=None: calls.append((flw_id, amount)) or real(flw_id, amount),
    )
    ctx = _paid_mixed_order(client, db)
    a, order = ctx["a"], ctx["order"]
    group = _group(db, order, a)

    seller_order_service.cancel_group(db, a, group.id, "Out of stock")
    refund = db.query(OrderGroupRefund).filter(OrderGroupRefund.group_id == group.id).one()
    assert refund.status == "requested" and refund.amount == D("4500.00")
    assert calls == [], "nothing is sent before an admin approves"
    assert _bal(db, a)["pending"] == D("4100.00")

    _, admin_token = _admin(db)
    r = client.post(f"/admin/refunds/{refund.id}/approve", headers=_auth(admin_token))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert calls == [(777001, 4500.0)]

    bal = _bal(db, a)
    assert bal["pending"] == D("0.00"), "sale, commission and delivery fee all reversed"
    assert settlement_service.for_group(db, group.id).status == "reversed"
    payment = db.query(Payment).filter(Payment.order_id == order.id).one()
    assert D(payment.transaction_metadata["refunded_amount"]) == D("4500.00")
    assert payment.status == "completed", "the rest of the order is still paid"
    again = client.post(f"/admin/refunds/{refund.id}/approve", headers=_auth(admin_token))
    assert again.status_code == 409


def test_rejected_refund_changes_nothing(client, db):
    from core.seller_order_service import seller_order_service

    ctx = _paid_mixed_order(client, db)
    group = _group(db, ctx["order"], ctx["a"])
    seller_order_service.cancel_group(db, ctx["a"], group.id, "Changed mind")
    refund = db.query(OrderGroupRefund).one()
    _, admin_token = _admin(db)
    r = client.post(f"/admin/refunds/{refund.id}/reject", headers=_auth(admin_token),
                    json={"reason": "Seller must ship"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert _bal(db, ctx["a"])["pending"] == D("4100.00")


def test_partial_refunds_after_release_reverse_pro_rata_and_can_go_negative(client, db, monkeypatch):
    ctx = _paid_mixed_order(client, db, rate="7.50", qty=3)
    a, order = ctx["a"], ctx["order"]
    group = _make_available(client, db, ctx)
    # 6000 items, commission 450.00, +500 delivery -> 6050 available
    assert _bal(db, a)["available"] == D("6050.00")
    item = group.items[0]
    _, admin_token = _admin(db)

    def refund(qty, delivery=False):
        return client.post(
            f"/admin/orders/{order.id}/groups/{group.id}/refunds", headers=_auth(admin_token),
            json={"reason": "Returned", "include_delivery": delivery,
                  "lines": [{"order_item_id": str(item.id), "quantity": qty}]},
        )

    r = refund(1)
    assert r.status_code == 201, r.text
    # one unit: -2000 sale, +150 commission back
    assert _bal(db, a)["available"] == D("4200.00")
    assert refund(3).status_code == 400, "only 2 units are left"
    r = refund(2, delivery=True)
    assert r.status_code == 201, r.text
    # everything reversed: commission back exactly 450, delivery refunded
    assert _bal(db, a)["available"] == D("0.00")

    # Seller had withdrawn before a later adjustment-style debit: negative balance blocks payouts.
    seller_token = _seller_token(db, a)
    _verified_account(db, a, monkeypatch)
    _, admin_token = _admin(db)
    client.post(f"/admin/sellers/{a.id}/adjustments", headers=_auth(admin_token),
                json={"amount": "-300.00", "reason": "Chargeback", "idempotency_key": "chargeback-1"})
    bal = client.get("/seller/balance", headers=_auth(seller_token)).json()
    assert D(str(bal["available"])) == D("-300.00")
    assert bal["can_request_payout"] is False


def test_full_payment_refund_reverses_every_seller(client, db):
    ctx = _paid_mixed_order(client, db)
    payment = db.query(Payment).filter(Payment.order_id == ctx["order"].id).one()
    admin, _ = _admin(db)
    from core.payment_service import payment_service

    payment_service.refund_payment(db, str(payment.id), str(admin.id), reason="Customer cancelled")
    assert _bal(db, ctx["a"])["pending"] == D("0.00")
    assert _bal(db, ctx["b"])["pending"] == D("0.00")


# ------------------------------------------------------------ payout accounts
def test_account_name_matching():
    assert names_match("ADA GADGETS LIMITED", "Ada Gadgets")
    assert names_match("OKAFOR CHIDI EMEKA", "Some Store", "Chidi Okafor")
    assert not names_match("JOHN DOE", "Ada Gadgets", "Ada Obi")


def test_seller_bank_list_includes_major_nigerian_banks(client, db):
    ctx = _paid_mixed_order(client, db)
    token = _seller_token(db, ctx["a"])
    response = client.get("/seller/banks", headers=_auth(token))
    assert response.status_code == 200, response.text
    banks = response.json()
    codes = [bank["code"] for bank in banks]
    assert len(codes) >= 25
    assert len(codes) == len(set(codes))
    by_code = {bank["code"]: bank["name"] for bank in banks}
    assert by_code["044"] == "Access Bank"
    assert by_code["058"] == "Guaranty Trust Bank"
    assert by_code["057"] == "Zenith Bank"
    assert "50211" in by_code  # Kuda Bank


def test_payout_account_needs_password_and_bank_confirmation(client, db, monkeypatch):
    ctx = _paid_mixed_order(client, db)
    a = ctx["a"]
    token = _seller_token(db, a)
    monkeypatch.setattr(
        flutterwave_service, "resolve_account",
        lambda number, bank: {"account_number": number, "account_name": "ADA GADGETS"},
    )
    body = {"bank_code": "044", "account_number": "0123456789", "password": "wrong"}
    assert client.post("/seller/payout-account", headers=_auth(token), json=body).status_code == 403
    body["password"] = PASSWORD
    bad = client.post("/seller/payout-account", headers=_auth(token), json={**body, "account_number": "12"})
    assert bad.status_code == 400

    r = client.post("/seller/payout-account", headers=_auth(token), json=body)
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["status"] == "verified" and first["account_number_masked"] == "******6789"
    assert "0123456789" not in r.text

    # Changing the account pauses payouts for 48 hours; the old one is replaced.
    r = client.post("/seller/payout-account", headers=_auth(token), json={**body, "account_number": "9876543210"})
    assert r.status_code == 201
    allowed = datetime.fromisoformat(r.json()["payouts_allowed_from"])
    assert allowed > datetime.now(timezone.utc) + timedelta(hours=47)
    assert db.query(SellerPayoutAccount).filter(SellerPayoutAccount.status == "replaced").count() == 1


def test_mismatched_account_name_goes_to_admin_review(client, db, monkeypatch):
    ctx = _paid_mixed_order(client, db)
    a = ctx["a"]
    _seller_token(db, a)
    account = _verified_account(db, a, monkeypatch, name="JOHN DOE")
    assert account.status == "needs_review"
    _, admin_token = _admin(db)
    queue = client.get("/admin/payout-accounts", headers=_auth(admin_token)).json()
    assert [q["id"] for q in queue] == [str(account.id)]
    r = client.post(f"/admin/payout-accounts/{account.id}/approve", headers=_auth(admin_token), json={"note": "ID checked"})
    assert r.status_code == 200 and r.json()["status"] == "verified"


# ------------------------------------------------------------ payouts
def _ready_seller(client, db, monkeypatch):
    ctx = _paid_mixed_order(client, db)
    a = ctx["a"]
    token = _seller_token(db, a)
    _make_available(client, db, ctx)
    _verified_account(db, a, monkeypatch)
    return ctx, a, token


def test_payout_request_rules(client, db, monkeypatch):
    ctx, a, token = _ready_seller(client, db, monkeypatch)

    def ask(amount, key=None):
        return client.post("/seller/payouts", headers=_auth(token),
                           json={"amount": amount, "idempotency_key": key or uuid.uuid4().hex})

    assert ask("999.99").status_code == 400, "below the ₦1,000 minimum"
    assert ask("4100.01").status_code == 400, "more than available"
    key = uuid.uuid4().hex
    first = ask("4000.00", key)
    assert first.status_code == 201, first.text
    assert ask("4000.00", key).json()["id"] == first.json()["id"], "same key, same payout"
    bal = _bal(db, a)
    assert (bal["available"], bal["payout_processing"]) == (D("100.00"), D("4000.00"))
    assert ask("1000.00").status_code == 400


def test_concurrent_payout_requests_cannot_overdraw(client, db, engine, monkeypatch):
    ctx, a, token = _ready_seller(client, db, monkeypatch)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    barrier = threading.Barrier(2)
    results = []

    def worker():
        session = Session()
        try:
            seller = session.get(StoreProfile, a.id)
            barrier.wait(timeout=10)
            payout_service.request_payout(session, seller, amount=D("3000.00"), idempotency_key=uuid.uuid4().hex)
            results.append("ok")
        except Exception as exc:
            results.append(type(exc).__name__)
            session.rollback()
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(timeout=30) for t in threads]
    assert sorted(results) == ["HTTPException", "ok"]
    assert _bal(db, a)["available"] == D("1100.00")


def test_admin_approves_payout_and_it_is_paid(client, db, monkeypatch):
    ctx, a, token = _ready_seller(client, db, monkeypatch)
    monkeypatch.setattr(flutterwave_service, "transfer_fee", lambda amount, currency="NGN": D("26.88"))
    r = client.post("/seller/payouts", headers=_auth(token), json={"amount": "4100.00", "idempotency_key": uuid.uuid4().hex})
    assert r.status_code == 201, r.text
    assert (D(str(r.json()["fee"])), D(str(r.json()["net_amount"]))) == (D("26.88"), D("4073.12"))
    payout_id = r.json()["id"]

    _, admin_token = _admin(db)
    r = client.post(f"/admin/payouts/{payout_id}/approve", headers=_auth(admin_token))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "processing"
    assert r.json()["provider_transfer_id"].startswith("MOCK-"), "no real transfer"
    assert client.post(f"/admin/payouts/{payout_id}/approve", headers=_auth(admin_token)).status_code == 409

    r = client.post(f"/admin/payouts/{payout_id}/recheck", headers=_auth(admin_token))
    assert r.json()["status"] == "paid"
    bal = _bal(db, a)
    assert (bal["available"], bal["payout_processing"], bal["paid_out"]) == (D("0.00"), D("0.00"), D("4100.00"))


def test_rejected_and_failed_payouts_return_the_money(client, db, monkeypatch):
    ctx, a, token = _ready_seller(client, db, monkeypatch)
    _, admin_token = _admin(db)
    r = client.post("/seller/payouts", headers=_auth(token), json={"amount": "2000.00", "idempotency_key": uuid.uuid4().hex})
    rejected = client.post(f"/admin/payouts/{r.json()['id']}/reject", headers=_auth(admin_token), json={"reason": "Verify ID"})
    assert rejected.json()["status"] == "rejected"
    assert _bal(db, a)["available"] == D("4100.00")

    monkeypatch.setattr(
        flutterwave_service, "create_transfer",
        lambda **kw: {"outcome": "rejected", "id": None, "status": "FAILED", "message": "Insufficient balance"},
    )
    r = client.post("/seller/payouts", headers=_auth(token), json={"amount": "2000.00", "idempotency_key": uuid.uuid4().hex})
    failed = client.post(f"/admin/payouts/{r.json()['id']}/approve", headers=_auth(admin_token))
    assert failed.json()["status"] == "failed"
    assert _bal(db, a)["available"] == D("4100.00")


def test_unknown_transfer_outcome_stays_processing_until_reconciled(client, db, monkeypatch):
    ctx, a, token = _ready_seller(client, db, monkeypatch)
    _, admin_token = _admin(db)
    monkeypatch.setattr(
        flutterwave_service, "create_transfer",
        lambda **kw: {"outcome": "unknown", "id": None, "status": None, "message": "timeout"},
    )
    r = client.post("/seller/payouts", headers=_auth(token), json={"amount": "2000.00", "idempotency_key": uuid.uuid4().hex})
    pid = r.json()["id"]
    r = client.post(f"/admin/payouts/{pid}/approve", headers=_auth(admin_token))
    assert r.json()["status"] == "processing" and r.json()["provider_status"] == "unknown"
    assert client.post(f"/admin/payouts/{pid}/recheck", headers=_auth(admin_token)).status_code == 409
    r = client.post(f"/admin/payouts/{pid}/reconcile", headers=_auth(admin_token),
                    json={"outcome": "paid", "note": "Seen as successful in dashboard"})
    assert r.json()["status"] == "paid"
    assert _bal(db, a)["paid_out"] == D("2000.00")


def test_transfers_are_never_live_without_the_switch(client, db, monkeypatch):
    import requests

    ctx, a, token = _ready_seller(client, db, monkeypatch)
    monkeypatch.setattr(flutterwave_service, "secret_key", "FLWSECK_TEST-not-used")

    def boom(*args, **kwargs):
        raise AssertionError("a real HTTP call was attempted")

    monkeypatch.setattr(requests, "post", boom)
    monkeypatch.setattr(requests, "get", boom)
    _, admin_token = _admin(db)
    r = client.post("/seller/payouts", headers=_auth(token), json={"amount": "1500.00", "idempotency_key": uuid.uuid4().hex})
    assert r.status_code == 201, r.text
    r = client.post(f"/admin/payouts/{r.json()['id']}/approve", headers=_auth(admin_token))
    assert r.status_code == 200 and r.json()["provider_transfer_id"].startswith("MOCK-")


def test_transfer_webhook_is_verified_with_flutterwave(client, db, monkeypatch):
    ctx, a, token = _ready_seller(client, db, monkeypatch)
    _, admin_token = _admin(db)
    r = client.post("/seller/payouts", headers=_auth(token), json={"amount": "2000.00", "idempotency_key": uuid.uuid4().hex})
    pid = r.json()["id"]
    client.post(f"/admin/payouts/{pid}/approve", headers=_auth(admin_token))
    payout = db.query(SellerPayout).filter(SellerPayout.id == pid).one()

    # Webhook claims success but Flutterwave says it failed: Flutterwave wins.
    monkeypatch.setattr(
        flutterwave_service, "get_transfer",
        lambda tid: {"status": "FAILED", "reference": payout.reference, "complete_message": "Account closed"},
    )
    out = payout_service.handle_transfer_webhook(db, {"reference": payout.reference, "status": "SUCCESSFUL"})
    assert out["status"] == "success"
    db.expire_all()
    assert db.query(SellerPayout).filter(SellerPayout.id == pid).one().status == "failed"
    assert _bal(db, a)["available"] == D("4100.00")


# ------------------------------------------------------------ isolation + integrity
def test_sellers_only_see_their_own_money(client, db, monkeypatch):
    ctx = _paid_mixed_order(client, db)
    a, b = ctx["a"], ctx["b"]
    token_b = _seller_token(db, b)
    s_a = db.query(SellerSettlement).filter(SellerSettlement.seller_id == a.id).one()
    assert client.get(f"/seller/settlements/{s_a.id}", headers=_auth(token_b)).status_code == 404
    ledger = client.get("/seller/ledger", headers=_auth(token_b)).json()
    assert ledger["total"] == 3 and all(e["order_id"] == str(ctx["order"].id) for e in ledger["items"])
    bal = client.get("/seller/balance", headers=_auth(token_b)).json()
    assert D(str(bal["pending"])) == D("3400.00")
    customer = ctx["token"]
    assert client.get("/seller/balance", headers=_auth(customer)).status_code == 403
    assert client.get("/admin/payouts", headers=_auth(customer)).status_code == 403


def test_ledger_entries_are_immutable(client, db):
    _paid_mixed_order(client, db)
    for sql in ("UPDATE seller_ledger_entries SET amount = 1", "DELETE FROM seller_ledger_entries"):
        with pytest.raises(DBAPIError, match="immutable"):
            db.execute(text(sql))
        db.rollback()
