"""Phase 11: seller analytics and dashboard."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from core.model import Address, AuditLog, DeliveryState, OrderGroupRefund, Review
from core.seller_analytics_service import today_lagos
from tests.test_mixed_cart_checkout import _add_to_cart, _auth, _checkout, _customer, _product
from tests.test_seller_finance import _admin, _bal, _group, _paid_mixed_order, _seller_token

D = Decimal


def _get(client, token, url, **params):
    r = client.get(url, headers=_auth(token), params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _refund_one_unit(client, db, ctx, admin_token):
    group = _group(db, ctx["order"], ctx["a"])
    item = group.items[0]
    r = client.post(
        f"/admin/orders/{ctx['order'].id}/groups/{group.id}/refunds", headers=_auth(admin_token),
        json={"reason": "Returned", "lines": [{"order_item_id": str(item.id), "quantity": 1}],
              "include_delivery": False},
    )
    assert r.status_code == 201, r.text
    return db.query(OrderGroupRefund).filter(OrderGroupRefund.id == r.json()["id"]).one()


def test_totals_match_the_ledger_including_refunds(client, db):
    ctx = _paid_mixed_order(client, db)
    token = _seller_token(db, ctx["a"])
    data = _get(client, token, "/seller/analytics", preset="7d")
    t = data["totals"]
    assert (t["gross_sales"], t["commission"], t["delivery_fees"], t["net"]) == ("4000.00", "400.00", "500.00", "4100.00")
    assert t["orders"]["paid"] == 1
    assert data["timezone"] == "Africa/Lagos" and len(data["series"]) == 7

    _, admin_token = _admin(db)
    _refund_one_unit(client, db, ctx, admin_token)
    t = _get(client, token, "/seller/analytics", preset="7d")["totals"]
    assert (t["refunds"], t["commission_returned"], t["net"]) == ("2000.00", "200.00", "2300.00")
    assert t["orders"]["refunded"] == 1 and t["orders"]["partly_refunded"] == 1
    assert D(t["net"]) == sum(_bal(db, ctx["a"]).values()), "matches the seller's ledger"


def test_refunds_are_dated_when_they_happen(client, db):
    ctx = _paid_mixed_order(client, db)
    token = _seller_token(db, ctx["a"])
    _, admin_token = _admin(db)
    refund = _refund_one_unit(client, db, ctx, admin_token)
    refund.decided_at = datetime.now(timezone.utc) + timedelta(days=2)
    db.commit()

    today = today_lagos()
    sale_day = _get(client, token, "/seller/analytics", **{"from": str(today), "to": str(today)})["totals"]
    assert sale_day["net"] == "4100.00", "the sale day is not rewritten by a later refund"
    later = today + timedelta(days=2)
    refund_day = _get(client, token, "/seller/analytics", **{"from": str(later), "to": str(later)})
    assert refund_day["totals"]["gross_sales"] == "0.00" and refund_day["totals"]["net"] == "-1800.00"
    assert refund_day["previous"]["start"] == str(later - timedelta(days=1))


def test_each_seller_sees_only_their_own_paid_items(client, db):
    ctx = _paid_mixed_order(client, db)
    token_b = _seller_token(db, ctx["b"])
    t = _get(client, token_b, "/seller/analytics")["totals"]
    assert (t["gross_sales"], t["net"]) == ("3000.00", "3400.00"), "Bola only; LEL's 1000 item never counts"

    # An unpaid order for Bola is not a sale.
    buyer, profile = _customer(db)
    state = db.query(DeliveryState).filter(DeliveryState.state_name == "Lagos").one()
    address = Address(user_id=profile.id, title="Home", street_address="2 Test Road", city="Ikeja",
                      state_province="Lagos", delivery_state_id=state.id, postal_code="100001",
                      country="Nigeria", is_default=True)
    db.add(address)
    db.commit()
    _add_to_cart(client, buyer, _product(db, ctx["b"], ctx["category"], "9000.00"))
    assert _checkout(client, buyer, address).status_code == 200
    assert _get(client, token_b, "/seller/analytics")["totals"]["gross_sales"] == "3000.00"


def test_ranges_and_granularity(client, db):
    ctx = _paid_mixed_order(client, db)
    token = _seller_token(db, ctx["a"])
    today = today_lagos()
    weekly = _get(client, token, "/seller/analytics", preset="90d", granularity="week")
    starts = [p["period"] for p in weekly["series"]]
    assert all(datetime.fromisoformat(s).weekday() == 0 for s in starts), "weeks start on Monday"
    assert sum(D(p["gross_sales"]) for p in weekly["series"]) == D("4000.00")
    monthly = _get(client, token, "/seller/analytics", preset="90d", granularity="month")
    assert all(p["period"].endswith("-01") for p in monthly["series"])

    bad = [
        {"preset": "1y"},
        {"granularity": "hour"},
        {"from": str(today)},
        {"from": str(today), "to": str(today - timedelta(days=1))},
        {"from": str(today - timedelta(days=366)), "to": str(today)},
    ]
    for params in bad:
        assert client.get("/seller/analytics", headers=_auth(token), params=params).status_code == 400, params
    ok = {"from": str(today - timedelta(days=365)), "to": str(today)}
    assert client.get("/seller/analytics", headers=_auth(token), params=ok).status_code == 200


def test_top_products_and_stock_alerts(client, db):
    ctx = _paid_mixed_order(client, db)
    token = _seller_token(db, ctx["a"])
    group = _group(db, ctx["order"], ctx["a"])
    product = group.items[0].product
    _, profile = _customer(db)
    db.add(Review(product_id=product.id, user_id=profile.id, rating=4, comment="Good"))
    low = _product(db, ctx["a"], ctx["category"], "100.00")
    low.stock_quantity = 3
    empty = _product(db, ctx["a"], ctx["category"], "100.00")
    empty.stock_quantity = 0
    db.commit()

    data = _get(client, token, "/seller/analytics")
    top = data["top_by_revenue"][0]
    assert (top["product_id"], top["units"], top["revenue"]) == (str(product.id), 2, "4000.00")
    assert (top["average_rating"], top["reviews"]) == (4.0, 1)
    assert data["top_by_units"][0]["units"] == 2
    assert [p["product_id"] for p in data["stock"]["low_stock"]] == [str(low.id)]
    assert str(empty.id) in [p["product_id"] for p in data["stock"]["out_of_stock"]]
    # Views are tracked now; conversion is still not returned as a metric.
    assert data["listing_performance"][0]["views"] == 0
    assert data["total_views"] == 0
    assert "conversion_percent" not in str(data).lower()
    assert not any("conversion" in k.lower() for k in data)


def test_dashboard(client, db):
    ctx = _paid_mixed_order(client, db)
    token = _seller_token(db, ctx["a"])
    group = _group(db, ctx["order"], ctx["a"])
    r = client.post(f"/orders/{ctx['order'].id}/groups/{group.id}/disputes", headers=_auth(ctx["token"]),
                    json={"reason_code": "not_received", "details": "Late", "requested_outcome": "full_refund"})
    assert r.status_code == 201, r.text
    hidden = _product(db, ctx["a"], ctx["category"], "50.00")
    admin, _ = _admin(db)
    db.add(AuditLog(admin_id=admin.id, target_id=hidden.id, action="product_listing_disable", details="Fake"))
    hidden.status = "inactive"
    db.commit()

    data = _get(client, token, "/seller/dashboard")
    assert data["orders_waiting"]["count"] == 1 and data["orders_waiting"]["oldest_age_hours"] is not None
    assert data["sales"]["today"] == {"gross_sales": "4000.00", "net": "4100.00", "paid_orders": 1}
    assert data["sales"]["lifetime"] == {"gross_sales": "4000.00", "net": "4100.00", "paid_orders": 1}
    assert data["product_views"] == 0
    assert data["balance"]["held"] == "4100.00" and data["balance"]["min_payout_amount"] == "1000.00"
    assert data["active_listings"]["products"] >= 1
    kinds = {a["type"] for a in data["needs_attention"]}
    assert {"dispute_response", "listing_hidden"} <= kinds
    assert kinds & {"orders_to_accept", "orders_to_ship"}
    activity = [a["type"] for a in data["recent_activity"]]
    assert {"order_paid", "dispute_opened", "listing_moderated"} <= set(activity)
    assert len(activity) <= 10

    other = _get(client, _seller_token(db, ctx["b"]), "/seller/dashboard")
    assert not any(a["type"] == "dispute_response" for a in other["needs_attention"])


def test_admin_can_view_a_sellers_analytics(client, db):
    ctx = _paid_mixed_order(client, db)
    _, admin_token = _admin(db)
    data = _get(client, admin_token, f"/admin/sellers/{ctx['a'].id}/analytics")
    assert data["totals"]["gross_sales"] == "4000.00"
    assert client.get(f"/admin/sellers/{ctx['main'].id}/analytics", headers=_auth(admin_token)).status_code == 404
    seller_token = _seller_token(db, ctx["a"])
    assert client.get(f"/admin/sellers/{ctx['b'].id}/analytics", headers=_auth(seller_token)).status_code == 403
    assert client.get("/seller/analytics", headers=_auth(ctx["token"])).status_code == 403


def test_product_views_and_listing_performance(client, db):
    ctx = _paid_mixed_order(client, db)
    token = _seller_token(db, ctx["a"])
    group = _group(db, ctx["order"], ctx["a"])
    product = group.items[0].product

    # Each public detail open is counted and returned on the product.
    for expected in (1, 2, 3):
        detail = client.get(f"/products/{product.id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["views_count"] == expected
    assert client.get(f"/products/{product.id}").json()["data"]["views_count"] == 4

    data = _get(client, token, "/seller/analytics")
    assert data["total_views"] == 4
    performance = data["listing_performance"]
    assert performance[0]["product_id"] == str(product.id)
    assert performance[0]["views"] == 4
    assert performance[0]["units_sold"] == 2
    assert data["top_by_revenue"][0]["views"] == 4
    assert data["top_by_units"][0]["views"] == 4


def test_dashboard_lifetime_totals_and_views(client, db):
    ctx = _paid_mixed_order(client, db)
    token = _seller_token(db, ctx["a"])
    group = _group(db, ctx["order"], ctx["a"])
    product = group.items[0].product
    assert client.get(f"/products/{product.id}").status_code == 200

    data = _get(client, token, "/seller/dashboard")
    assert data["sales"]["last_30_days"]["gross_sales"] == "4000.00"
    assert data["sales"]["lifetime"] == {
        "gross_sales": "4000.00",
        "net": "4100.00",
        "paid_orders": 1,
    }
    assert data["product_views"] == 1
