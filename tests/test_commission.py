"""Phase 8: platform commission rules and immutable commission snapshots."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from core.auth import create_access_token
from core.commission_service import LineInput, calculate, commission_service
from core.model import (
    Address,
    CommissionRule,
    OrderCommissionSnapshot,
    OrderCommissionSnapshotLine,
    OrderItem,
    Payment,
    User,
)
from core.order import mark_order_paid
from core.payment_service import payment_service
from tests.test_payment_integrity import flw_success  # noqa: F401  (fixture)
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


# ------------------------------------------------------------- calculation
def test_per_product_rounds_each_line():
    lines = [LineInput(D("333.33"), 1), LineInput(D("333.33"), 1), LineInput(D("333.34"), 1)]
    result = calculate(lines, D("7.5"), "per_product")
    # 24.99975 -> 25.00, 24.99975 -> 25.00, 25.0005 -> 25.00
    assert [l.line_commission for l in result.lines] == [D("25.00")] * 3
    assert result.base_amount == D("1000.00")
    assert result.commission_amount == D("75.00")


def test_per_order_rounds_once_and_lines_add_up():
    lines = [LineInput(D("333.33"), 1), LineInput(D("333.33"), 1), LineInput(D("0.01"), 1)]
    result = calculate(lines, D("10"), "per_order")
    # 666.67 * 10% = 66.667 -> 66.67, spread across the lines to the kobo
    assert result.commission_amount == D("66.67")
    assert sum(l.line_commission for l in result.lines) == D("66.67")
    assert result.lines[2].line_commission == D("0.00")


def test_per_product_and_per_order_differ_only_by_rounding():
    lines = [LineInput(D("0.05"), 1)] * 3
    assert calculate(lines, D("10"), "per_product").commission_amount == D("0.03")
    assert calculate(lines, D("10"), "per_order").commission_amount == D("0.02")


def test_zero_price_lines_and_zero_rate_earn_nothing():
    assert calculate([LineInput(D("0"), 4)], D("15"), "per_product").commission_amount == D("0.00")
    assert calculate([LineInput(D("500"), 2)], D("0"), "per_order").commission_amount == D("0.00")


# ---------------------------------------------------------------- helpers
def _admin(db):
    admin = User(email=f"admin-{uuid4().hex[:6]}@example.com", role="admin")
    db.add(admin)
    db.commit()
    return admin, create_access_token({"sub": str(admin.id), "role": "admin"})


def _set_rule(db, rate, method="per_product"):
    admin, _ = _admin(db)
    return commission_service.set_rule(
        db, admin_user_id=str(admin.id), rate_percent=D(rate),
        calculation_method=method, reason="test rate",
    )


def _mixed_checkout(client, db, *, quantity=1):
    """Main store item 1000 + seller A items 2000 x qty (+500 fee) + seller B 3000 (+700)."""
    main, category = _setup(db)
    token, profile = _customer(db)
    address = _lagos_address(db, profile)
    a, b = _seller(db, "Ada Gadgets"), _seller(db, "Bola Motors")
    _cover(db, a, "500.00")
    _cover(db, b, "700.00")
    _add_to_cart(client, token, _product(db, main, category, "1000.00"))
    _add_to_cart(client, token, _product(db, a, category, "2000.00"), quantity=quantity)
    _add_to_cart(client, token, _product(db, b, category, "3000.00"))
    response = _checkout(client, token, address)
    assert response.status_code == 200, response.text
    order = _refresh_order(db, response.json()["data"]["order_id"])
    return order, main, a, b


def _snapshots(db, order_id):
    db.expire_all()
    return {
        s.seller_id: s
        for s in db.query(OrderCommissionSnapshot)
        .filter(OrderCommissionSnapshot.order_id == order_id)
        .all()
    }


# -------------------------------------------------------------- snapshots
def test_paid_mixed_order_snapshots_each_seller_but_not_main_store(client, db):
    _set_rule(db, "10.00")
    order, main, a, b = _mixed_checkout(client, db, quantity=2)

    mark_order_paid(db, order)
    db.commit()

    snaps = _snapshots(db, order.id)
    assert set(snaps) == {a.id, b.id}, "main-store items never earn commission"

    sa = snaps[a.id]
    assert (sa.base_amount, sa.commission_amount) == (D("4000.00"), D("400.00"))
    assert sa.delivery_fee == D("500.00"), "delivery is excluded from the base"
    assert sa.seller_net_amount == D("4100.00")
    assert sa.rate_percent == D("10.00") and sa.calculation_method == "per_product"
    assert len(sa.lines) == 1 and sa.lines[0].quantity == 2
    assert sa.lines[0].line_commission == D("400.00")

    sb = snaps[b.id]
    assert (sb.base_amount, sb.commission_amount, sb.delivery_fee) == (
        D("3000.00"), D("300.00"), D("700.00"),
    )


def test_snapshot_uses_the_discounted_price_actually_paid(client, db):
    _set_rule(db, "10.00")
    order, _, a, _ = _mixed_checkout(client, db)
    item = next(i for i in order.order_items if i.product.seller_id == a.id)
    # A seller sale was applied when the item was added: the line price is
    # what the customer pays, and that is the commission base.
    assert item.price == D("2000.00")
    mark_order_paid(db, order)
    db.commit()
    assert _snapshots(db, order.id)[a.id].base_amount == D("2000.00")


def test_snapshot_is_idempotent(client, db):
    _set_rule(db, "5.00")
    order, _, a, b = _mixed_checkout(client, db)
    mark_order_paid(db, order)
    db.commit()
    mark_order_paid(db, order)
    commission_service.snapshot_paid_order(db, order)
    db.commit()
    assert db.query(OrderCommissionSnapshot).count() == 2


def test_cancelled_seller_group_gets_no_snapshot(client, db):
    _set_rule(db, "5.00")
    order, _, a, b = _mixed_checkout(client, db)
    group = next(g for g in order.fulfillment_groups if g.seller_id == b.id)
    group.status = "cancelled"
    for item in group.items:
        item.status = "cancelled"
    db.commit()
    commission_service.snapshot_paid_order(db, order)
    db.commit()
    assert set(_snapshots(db, order.id)) == {a.id}


def test_rule_change_never_rewrites_past_snapshots(client, db):
    _set_rule(db, "10.00")
    first, _, a, _ = _mixed_checkout(client, db)
    mark_order_paid(db, first)
    db.commit()

    _set_rule(db, "20.00", "per_order")
    assert _snapshots(db, first.id)[a.id].commission_amount == D("200.00")

    # A later order (same buyer, same seller) uses the new rule.
    product = next(i.product for i in first.order_items if i.product.seller_id == a.id)
    token = create_access_token({"sub": str(first.buyer_id), "role": "customer"})
    address = db.query(Address).filter(Address.user_id == first.buyer_id).one()
    _add_to_cart(client, token, product)
    response = _checkout(client, token, address)
    assert response.status_code == 200, response.text
    second = _refresh_order(db, response.json()["data"]["order_id"])
    assert second.id != first.id
    mark_order_paid(db, second)
    db.commit()
    snap = _snapshots(db, second.id)[product.seller_id]
    assert snap.rate_percent == D("20.00") and snap.calculation_method == "per_order"


def test_future_rule_does_not_apply_until_effective(client, db):
    _set_rule(db, "10.00")
    admin, _ = _admin(db)
    commission_service.set_rule(
        db, admin_user_id=str(admin.id), rate_percent=D("50"),
        calculation_method="per_product", reason="next month",
        effective_from=datetime.now(timezone.utc) + timedelta(days=30),
    )
    assert commission_service.current_rule(db).rate_percent == D("10.00")
    assert [r.rate_percent for r in commission_service.scheduled_rules(db)] == [D("50.00")]


def test_full_payment_through_flutterwave_takes_the_snapshot(client, db, flw_success):
    _set_rule(db, "10.00")
    order, _, a, b = _mixed_checkout(client, db)
    payment = Payment(
        order_id=order.id, buyer_id=order.buyer_id, amount=order.total_amount,
        status="pending", payment_category="order", payment_type="order",
        transaction_id="LEL_COMMISSION1", reference="LEL_COMMISSION1",
        payment_method="flutterwave",
        transaction_metadata={"flw_id": 123456, "channel": "bank_transfer"},
    )
    db.add(payment)
    db.commit()
    flw_success(payment)

    payment_service.verify_transaction(db, payment.reference)
    payment_service.verify_transaction(db, payment.reference)  # webhook replay

    assert _refresh_order(db, order.id).status == "paid"
    assert set(_snapshots(db, order.id)) == {a.id, b.id}
    assert db.query(OrderCommissionSnapshot).count() == 2


# ------------------------------------------------------------ immutability
def test_snapshots_and_rules_reject_update_and_delete(client, db):
    _set_rule(db, "10.00")
    order, _, a, _ = _mixed_checkout(client, db)
    mark_order_paid(db, order)
    db.commit()
    statements = [
        "UPDATE order_commission_snapshots SET commission_amount = 0",
        "DELETE FROM order_commission_snapshots",
        "UPDATE order_commission_snapshot_lines SET line_commission = 0",
        "UPDATE commission_rules SET rate_percent = 99",
        "DELETE FROM commission_rules",
        "UPDATE order_commission_snapshots SET order_id = gen_random_uuid()",
    ]
    for sql in statements:
        with pytest.raises(DBAPIError, match="immutable|only be cleared"):
            db.execute(text(sql))
        db.rollback()


def test_deleting_the_order_keeps_the_financial_record(client, db):
    _set_rule(db, "10.00")
    order, _, a, b = _mixed_checkout(client, db)
    mark_order_paid(db, order)
    db.commit()
    db.delete(order)
    db.commit()

    db.expire_all()
    snaps = db.query(OrderCommissionSnapshot).all()
    assert len(snaps) == 2
    assert all(s.order_id is None and s.group_id is None for s in snaps)
    assert {s.commission_amount for s in snaps} == {D("200.00"), D("300.00")}
    assert all(l.order_item_id is None for l in db.query(OrderCommissionSnapshotLine).all())


# --------------------------------------------------------------------- API
def test_commission_settings_are_admin_only(client, db):
    token, _ = _customer(db)
    assert client.get("/admin/settings/commission", headers=_auth(token)).status_code == 403
    assert client.put(
        "/admin/settings/commission", headers=_auth(token),
        json={"rate_percent": "5", "calculation_method": "per_order", "reason": "x" * 5},
    ).status_code == 403


def test_admin_sets_and_reads_commission(client, db):
    admin, token = _admin(db)
    current = client.get("/admin/settings/commission", headers=_auth(token))
    assert current.status_code == 200, current.text
    assert D(str(current.json()["current"]["rate_percent"])) == D("0.00")

    updated = client.put(
        "/admin/settings/commission", headers=_auth(token),
        json={"rate_percent": "12.50", "calculation_method": "per_order", "reason": "Launch rate"},
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["created_by_email"] == admin.email
    assert body["calculation_method"] == "per_order"

    current = client.get("/admin/settings/commission", headers=_auth(token)).json()
    assert D(str(current["current"]["rate_percent"])) == D("12.50")
    assert current["scheduled"] == []

    history = client.get("/admin/settings/commission/history", headers=_auth(token)).json()
    assert history["total"] == 2
    assert [h["reason"] for h in history["items"]] == ["Launch rate", "Initial default"]


@pytest.mark.parametrize(
    "payload",
    [
        {"rate_percent": "5", "calculation_method": "per_order"},  # no reason
        {"rate_percent": "5", "calculation_method": "per_order", "reason": "  "},
        {"rate_percent": "101", "calculation_method": "per_order", "reason": "too high"},
        {"rate_percent": "-1", "calculation_method": "per_order", "reason": "negative"},
        {"rate_percent": "5.123", "calculation_method": "per_order", "reason": "3 decimals"},
        {"rate_percent": "5", "calculation_method": "flat", "reason": "bad method"},
        {"rate_percent": "5", "calculation_method": "per_order", "reason": "backdated",
         "effective_from": "2020-01-01T00:00:00Z"},
    ],
)
def test_invalid_commission_changes_are_rejected(client, db, payload):
    _, token = _admin(db)
    response = client.put("/admin/settings/commission", headers=_auth(token), json=payload)
    assert response.status_code in (400, 422), response.text
    assert db.query(CommissionRule).filter(CommissionRule.rate_percent == D("5")).count() == 0


def test_preview_uses_the_backend_formula(client, db):
    _, token = _admin(db)
    response = client.post(
        "/admin/settings/commission/preview", headers=_auth(token),
        json={"rate_percent": "10", "calculation_method": "per_product", "delivery_fee": "500",
              "lines": [{"unit_price": "2000", "quantity": 2}, {"unit_price": "0", "quantity": 1}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert D(str(body["commission_amount"])) == D("400.00")
    assert D(str(body["seller_net_amount"])) == D("4100.00")
    assert D(str(body["lines"][1]["line_commission"])) == D("0.00")


def test_admin_reads_order_commission(client, db):
    _set_rule(db, "10.00")
    order, _, a, b = _mixed_checkout(client, db)
    mark_order_paid(db, order)
    db.commit()
    _, token = _admin(db)
    response = client.get(f"/admin/orders/{order.id}/commission", headers=_auth(token))
    assert response.status_code == 200, response.text
    rows = {r["seller_name"]: r for r in response.json()}
    assert set(rows) == {"Ada Gadgets", "Bola Motors"}
    assert D(str(rows["Ada Gadgets"]["commission_amount"])) == D("200.00")


# ------------------------------------------ main-store lookups (receipts)
def test_receipt_payee_is_the_main_store_not_a_seller(client, db):
    from core.receipt_service import build_receipt
    from tests.test_payment_integrity import (
        make_checked_out_order,
        make_customer,
        make_payment,
        make_product,
    )

    _seller(db, "Ada Gadgets")  # a seller store row exists before the main store
    buyer = make_customer(db)
    order = make_checked_out_order(db, buyer, make_product(db))
    payment = make_payment(db, order, "21500.00", status="completed")
    payment.seller_id = None
    db.commit()

    assert build_receipt(db, payment)["payee"]["name"] == "LEL Store"
