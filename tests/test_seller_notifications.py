"""Phase 12: seller notifications, preference groups and contact privacy."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from core import tasks
from core.auth import create_access_token
from core.commission_service import commission_service
from core.model import (
    Notification,
    OrderFulfillmentEvent,
    OrderGroupRefund,
    Profile,
    StoreProfile,
)
from core.notifications_service import create_notification, get_or_create_preferences
from core.seller_notifications import check_stock_levels, commission_changed, defer, money_available_summaries
from tests.test_mixed_cart_checkout import _auth, _product
from tests.test_seller_finance import (
    _admin,
    _group,
    _paid_mixed_order,
    _release_all,
    _seller_token,
    _ship,
    _verified_account,
)

D = Decimal


def _notes(db, seller, title=None):
    db.expire_all()
    q = db.query(Notification).filter(Notification.user_id == seller.user_id)
    if title:
        q = q.filter(Notification.title == title)
    return q.all()


# ------------------------------------------------------------------ plumbing
def test_deferred_notices_only_run_after_commit(db):
    ran = []
    defer(db, lambda s, x: ran.append(x), 1)
    db.rollback()
    db.commit()
    assert ran == [], "a rolled-back change never notifies"
    defer(db, lambda s, x: ran.append(x), 2)
    db.commit()
    assert ran == [2]


# ------------------------------------------------------------------ order events
def test_new_paid_order_and_receipt_confirmed(client, db):
    ctx = _paid_mixed_order(client, db)
    for key in ("a", "b"):
        notes = _notes(db, ctx[key], "New paid order")
        assert len(notes) == 1, "one notice per seller per order"
    assert "2 item(s), ₦4,000.00" in _notes(db, ctx["a"], "New paid order")[0].message

    group = _group(db, ctx["order"], ctx["a"])
    _ship(db, group)
    r = client.post(f"/orders/{ctx['order'].id}/groups/{group.id}/confirm-receipt", headers=_auth(ctx["token"]))
    assert r.status_code == 200
    [note] = _notes(db, ctx["a"], "Receipt confirmed")
    assert note.message.startswith("The customer confirmed") and "becomes available on" in note.message
    assert _notes(db, ctx["b"], "Receipt confirmed") == []


def test_daily_money_available_summary(client, db):
    ctx = _paid_mixed_order(client, db)
    for key in ("a", "b"):
        group = _group(db, ctx["order"], ctx[key])
        _ship(db, group)
        client.post(f"/orders/{ctx['order'].id}/groups/{group.id}/confirm-receipt", headers=_auth(ctx["token"]))
    _release_all(db)
    assert money_available_summaries(db) == 2
    [note] = _notes(db, ctx["a"], "Money available")
    assert "₦4,100.00 from 1 order(s)" in note.message
    assert money_available_summaries(db) == 0, "each release is summarised once"


def test_refund_decisions_reach_the_seller(client, db):
    from core.seller_order_service import seller_order_service

    ctx = _paid_mixed_order(client, db)
    _, admin_token = _admin(db)
    ga, gb = _group(db, ctx["order"], ctx["a"]), _group(db, ctx["order"], ctx["b"])
    seller_order_service.cancel_group(db, ctx["a"], ga.id, "Out of stock")
    seller_order_service.cancel_group(db, ctx["b"], gb.id, "Out of stock")
    refunds = {r.seller_id: r for r in db.query(OrderGroupRefund).all()}

    client.post(f"/admin/refunds/{refunds[ctx['a'].id].id}/approve", headers=_auth(admin_token))
    client.post(f"/admin/refunds/{refunds[ctx['b'].id].id}/reject", headers=_auth(admin_token),
                json={"reason": "Ship it please"})
    [sent] = _notes(db, ctx["a"], "Refund sent")
    assert sent.message.startswith("Your refund request was approved") and "₦4,500.00" in sent.message
    [declined] = _notes(db, ctx["b"], "Refund request declined")
    assert "Ship it please" in declined.message


def test_payout_account_notices_are_critical(client, db, monkeypatch):
    ctx = _paid_mixed_order(client, db)
    seller = ctx["a"]
    _seller_token(db, seller)
    account = _verified_account(db, seller, monkeypatch, name="SOMEONE ELSE")
    [changed] = _notes(db, seller, "Payout account changed")
    assert "ending 6789" in changed.message

    _, admin_token = _admin(db)
    r = client.post(f"/admin/payout-accounts/{account.id}/reject", headers=_auth(admin_token),
                    json={"reason": "Name does not match"})
    assert r.status_code == 200, r.text
    [reviewed] = _notes(db, seller, "Payout account reviewed")
    assert "not approved" in reviewed.message and "Name does not match" in reviewed.message


def test_commission_change_reaches_every_seller(client, db):
    ctx = _paid_mixed_order(client, db)
    admin, _ = _admin(db)
    rule = commission_service.set_rule(db, admin_user_id=str(admin.id), rate_percent=D("12.50"),
                                       calculation_method="per_product", reason="New pricing")
    assert commission_changed(db, rule.id) >= 2
    assert "12.50%" in _notes(db, ctx["a"], "Commission rate update")[0].message
    assert _notes(db, ctx["b"], "Commission rate update")


def test_stock_alerts_once_per_drop(client, db):
    ctx = _paid_mixed_order(client, db)
    product = _product(db, ctx["a"], ctx["category"], "100.00")
    main_product = _product(db, ctx["main"], ctx["category"], "100.00")
    main_product.stock_quantity = 2

    def at(qty):
        product.stock_quantity = qty
        db.commit()
        return check_stock_levels(db)

    assert at(5)["low"] == 1
    assert at(4)["low"] == 0, "no repeat while still low"
    assert at(0)["out"] == 1
    assert at(3)["low"] == 0, "partly restocked: no new alert"
    assert at(20)["reset"] == 1
    assert at(2)["low"] == 1, "alerts again after a real restock"
    titles = [n.title for n in _notes(db, ctx["a"]) if n.title in ("Running low", "Out of stock")]
    assert titles.count("Running low") == 2 and titles.count("Out of stock") == 1


# ------------------------------------------------------------------ preferences
def test_preference_groups_and_critical_notices(client, db, monkeypatch):
    ctx = _paid_mixed_order(client, db)
    seller = ctx["a"]
    token = _seller_token(db, seller)
    r = client.patch("/notifications/preferences", headers=_auth(token),
                     json={"push_notifications": {"dispute_updates": False},
                           "email_notifications": {"dispute_updates": False}})
    assert r.status_code == 200, r.text
    prefs = r.json()
    assert prefs["push_notifications"]["dispute_updates"] is False
    assert prefs["push_notifications"]["listing_updates"] is True
    assert prefs["push_notifications"]["order_updates"] is True, "other groups untouched"

    pushes, emails = [], []
    monkeypatch.setattr(tasks.send_push_notification, "delay", lambda **kw: pushes.append(kw))
    monkeypatch.setattr(tasks.send_notification_email, "delay", lambda **kw: emails.append(kw))
    base = {"user_id": str(seller.user_id), "type": "system_announcement", "title": "t", "message": "m",
            "preference_group": "dispute_updates"}
    create_notification(db, dict(base))
    assert pushes == [] and emails == [], "switched off"
    create_notification(db, {**base, "critical": True})
    assert len(pushes) == 1, "critical notices ignore preferences"


# ------------------------------------------------------------------ privacy
def _buyer_with_phone(db, ctx, name="Ada Buyer", phone="08031234567"):
    profile = db.query(Profile).filter(Profile.id == ctx["order"].buyer_id).one()
    profile.name, profile.phone = name, phone
    db.commit()


def test_seller_sees_contact_only_while_needed(client, db):
    ctx = _paid_mixed_order(client, db)
    _buyer_with_phone(db, ctx)
    token = _seller_token(db, ctx["a"])
    group = _group(db, ctx["order"], ctx["a"])
    url = f"/seller/orders/{group.id}"

    data = client.get(url, headers=_auth(token)).json()
    assert data["buyer"] == {"name": "Ada Buyer", "phone": "08031234567", "contact_visibility": "full"}
    assert data["delivery"]["street"]
    assert "email" not in str(data["buyer"]).lower()

    group.status = "delivered"
    event = OrderFulfillmentEvent(group_id=group.id, status="delivered", actor_role="customer")
    db.add(event)
    db.commit()
    assert client.get(url, headers=_auth(token)).json()["buyer"]["contact_visibility"] == "full", \
        "still visible for 30 days after delivery"

    event.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=31)
    group.updated_at = event.created_at
    db.commit()
    data = client.get(url, headers=_auth(token)).json()
    assert data["buyer"] == {"name": "Ada B.", "phone": "•••• 4567", "contact_visibility": "masked"}
    assert data["delivery"]["street"] is None and data["delivery"]["city"]
    listed = client.get("/seller/orders", headers=_auth(token)).json()
    assert listed["items"][0]["buyer_name"] == "Ada B."


def test_lel_delivered_groups_show_first_name_only(client, db):
    ctx = _paid_mixed_order(client, db)
    _buyer_with_phone(db, ctx)
    token = _seller_token(db, ctx["a"])
    group = _group(db, ctx["order"], ctx["a"])
    group.delivery_policy = "main_store"
    db.commit()
    data = client.get(f"/seller/orders/{group.id}", headers=_auth(token)).json()
    assert data["buyer"] == {"name": "Ada", "phone": None, "contact_visibility": "first_name"}
    assert data["delivery"] is None


def test_customer_sees_store_name_and_city_only(client, db):
    ctx = _paid_mixed_order(client, db)
    seller = db.get(StoreProfile, ctx["a"].id)
    seller.store_city, seller.store_address, seller.contact_phone = "Ikeja", "5 Shop Lane", "08099999999"
    db.commit()
    group = _group(db, ctx["order"], ctx["a"])
    db.refresh(group)
    assert group.seller_city == "Ikeja" and group.pickup_contact is None, "delivery orders get no store contact"
    group.delivery_policy = "pickup"
    db.commit()
    assert group.pickup_contact == {"address": "5 Shop Lane", "city": "Ikeja",
                                    "state": seller.store_state_name, "phone": "08099999999"}
    main_group = _group(db, ctx["order"], ctx["main"])
    assert main_group.seller_city is None and main_group.pickup_contact is None


def test_buyer_name_search_only_matches_what_the_seller_can_see(client, db):
    ctx = _paid_mixed_order(client, db)
    _buyer_with_phone(db, ctx, name="Ada Okonkwo")
    token = _seller_token(db, ctx["a"])
    group = _group(db, ctx["order"], ctx["a"])
    search = lambda term: client.get("/seller/orders", headers=_auth(token), params={"search": term}).json()["total"]

    assert search("Okonkwo") == 1, "contact visible: full name matches"
    assert search("Ada") == 1

    group.status = "delivered"
    event = OrderFulfillmentEvent(group_id=group.id, status="delivered", actor_role="customer",
                                  created_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=31))
    db.add(event)
    group.updated_at = event.created_at
    db.commit()
    assert search("Okonkwo") == 0, "a hidden surname cannot be confirmed by searching"
    assert search("Ada") == 1, "the first name shown still matches"

    group.status = "processing"
    group.delivery_policy = "main_store"
    db.commit()
    assert search("Okonkwo") == 0, "LEL-delivered: first name only"
    assert search(str(ctx["order"].id)[:8]) == 1, "order number search is unaffected"
