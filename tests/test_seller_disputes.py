"""Phase 10: seller-group disputes, case files and customer reports.

No real money moves: refunds use the Flutterwave client's mock mode.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from core.model import Dispute, DisputeMessage, OrderGroupRefund, SellerSettlement
from core.seller_dispute_service import seller_dispute_service
from core.seller_ledger import settlement_service
from tests.test_mixed_cart_checkout import _auth, _customer, _product
from tests.test_seller_finance import (
    _admin,
    _bal,
    _group,
    _paid_mixed_order,
    _release_all,
    _seller_token,
    _ship,
)

D = Decimal
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


def _confirm(client, db, ctx, seller_key="a"):
    group = _group(db, ctx["order"], ctx[seller_key])
    _ship(db, group)
    r = client.post(f"/orders/{ctx['order'].id}/groups/{group.id}/confirm-receipt", headers=_auth(ctx["token"]))
    assert r.status_code == 200, r.text
    return group


def _open(client, ctx, group, **body):
    payload = {"reason_code": "damaged", "details": "Screen cracked", "requested_outcome": "full_refund"}
    payload.update(body)
    return client.post(
        f"/orders/{ctx['order'].id}/groups/{group.id}/disputes", headers=_auth(ctx["token"]), json=payload
    )


def _settlement(db, group):
    db.expire_all()
    return db.query(SellerSettlement).filter(SellerSettlement.group_id == group.id).one()


def _shift_hold(db, group, days):
    """Pretend the receipt confirmation happened ``days`` ago."""
    s = _settlement(db, group)
    s.available_at = s.available_at - timedelta(days=days)
    db.commit()


# ------------------------------------------------------------------ holds
def test_dispute_holds_only_that_seller_and_pauses_the_timer(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _confirm(client, db, ctx, "a")
    _confirm(client, db, ctx, "b")
    _shift_hold(db, ga, 3)  # 4 of 7 days left

    r = _open(client, ctx, ga)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "awaiting_seller" and body["money_held"] is True
    assert body["disputed_amount"] == "4000.00"
    s = _settlement(db, ga)
    assert s.status == "held" and s.held_from_status == "holding"
    assert 3.9 * 86400 < s.hold_remaining_seconds <= 4 * 86400
    assert _bal(db, ctx["a"])["held"] == D("4100.00")

    _release_all(db, days=30)
    assert _bal(db, ctx["a"])["held"] == D("4100.00"), "nothing releases while the dispute is open"
    assert _bal(db, ctx["b"])["available"] == D("3400.00"), "the other seller is not held"

    _, admin_token = _admin(db)
    r = client.post(f"/admin/disputes/{body['id']}/resolve", headers=_auth(admin_token),
                    json={"outcome": "rejected", "reason": "Photos show the item intact"})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "rejected" and r.json()["money_held"] is False
    s = _settlement(db, ga)
    assert s.status == "holding", "the paused timer continues"
    remaining = (s.available_at - datetime.now(timezone.utc)).total_seconds()
    assert 3.9 * 86400 < remaining <= 4 * 86400
    assert _bal(db, ctx["a"])["pending"] == D("4100.00")

    _release_all(db, days=3)
    assert _bal(db, ctx["a"])["available"] == D("0.00")
    _release_all(db, days=5)
    assert _bal(db, ctx["a"])["available"] == D("4100.00")


def test_dispute_before_receipt_goes_back_to_waiting_for_receipt(client, db):
    ctx = _paid_mixed_order(client, db)
    group = _group(db, ctx["order"], ctx["a"])
    r = _open(client, ctx, group, reason_code="not_received", details="Never arrived")
    assert r.status_code == 201, r.text
    assert _settlement(db, group).held_from_status == "pending"

    _ship(db, group)
    blocked = client.post(f"/orders/{ctx['order'].id}/groups/{group.id}/confirm-receipt",
                          headers=_auth(ctx["token"]))
    assert blocked.status_code == 409

    r = client.post(f"/disputes/{r.json()['id']}/withdraw", headers=_auth(ctx["token"]))
    assert r.status_code == 200 and r.json()["status"] == "closed" and r.json()["outcome"] == "withdrawn"
    s = _settlement(db, group)
    assert s.status == "pending" and s.available_at is None
    assert _bal(db, ctx["a"])["pending"] == D("4100.00")
    _confirm_ok = client.post(f"/orders/{ctx['order'].id}/groups/{group.id}/confirm-receipt",
                              headers=_auth(ctx["token"]))
    assert _confirm_ok.status_code == 200


def test_rejection_with_no_time_left_releases_immediately(client, db):
    ctx = _paid_mixed_order(client, db)
    group = _confirm(client, db, ctx)
    _shift_hold(db, group, 7)  # hold already over, release job not yet run
    assert _open(client, ctx, group).status_code == 201
    dispute = db.query(Dispute).filter(Dispute.group_id == group.id).one()
    _, admin_token = _admin(db)
    r = client.post(f"/admin/disputes/{dispute.id}/resolve", headers=_auth(admin_token),
                    json={"outcome": "rejected", "reason": "Not supported"})
    assert r.status_code == 200, r.text
    assert _settlement(db, group).status == "available"
    assert _bal(db, ctx["a"])["available"] == D("4100.00")


# ------------------------------------------------------------------ who can open
def test_dispute_opening_rules(client, db):
    ctx = _paid_mixed_order(client, db)
    order = ctx["order"]
    ga, gb = _group(db, order, ctx["a"]), _group(db, order, ctx["b"])
    main_group = _group(db, order, ctx["main"])

    other_token, _ = _customer(db)
    r = client.post(f"/orders/{order.id}/groups/{ga.id}/disputes", headers=_auth(other_token),
                    json={"reason_code": "damaged", "details": "x", "requested_outcome": "full_refund"})
    assert r.status_code == 404, "only the buyer"
    assert _open(client, ctx, main_group).status_code == 400, "LEL's own items use the legacy form"
    assert _open(client, ctx, ga, reason_code="nope").status_code == 400
    assert _open(client, ctx, ga, requested_outcome="replacement").status_code == 400
    item = ga.items[0]
    assert _open(client, ctx, ga, items=[{"order_item_id": str(item.id), "quantity": 9}]).status_code == 400

    assert _open(client, ctx, ga).status_code == 201
    assert _open(client, ctx, ga).status_code == 409, "one open dispute per seller group"

    _confirm(client, db, ctx, "b")
    _release_all(db)
    assert _open(client, ctx, gb).status_code == 400, "window closes once the money is available"

    seller_token = _seller_token(db, ctx["a"])
    r = client.post(f"/orders/{order.id}/groups/{ga.id}/disputes", headers=_auth(seller_token),
                    json={"reason_code": "damaged", "details": "x", "requested_outcome": "full_refund"})
    assert r.status_code == 403, "sellers cannot open disputes"


def test_partial_items_are_recorded(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    item = ga.items[0]
    r = _open(client, ctx, ga, requested_outcome="partial_refund",
              items=[{"order_item_id": str(item.id), "quantity": 1}])
    assert r.status_code == 201, r.text
    assert r.json()["items"][0]["quantity"] == 1 and r.json()["disputed_amount"] == "2000.00"


# ------------------------------------------------------------------ case file
def test_case_file_visibility_and_seller_response(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    dispute_id = _open(client, ctx, ga).json()["id"]
    seller_a, seller_b = _seller_token(db, ctx["a"]), _seller_token(db, ctx["b"])
    _, admin_token = _admin(db)

    assert client.get(f"/seller/disputes/{dispute_id}", headers=_auth(seller_b)).status_code == 404
    listed = client.get("/seller/disputes", headers=_auth(seller_a)).json()
    assert listed["total"] == 1 and listed["items"][0]["customer_name"] == "Test"
    assert client.get("/seller/disputes", headers=_auth(seller_b)).json()["total"] == 0

    r = client.post(f"/admin/disputes/{dispute_id}/messages", headers=_auth(admin_token),
                    json={"body": "Seller has a history here", "internal": True})
    assert r.status_code == 201 and r.json()["internal"] is True

    r = client.post(f"/seller/disputes/{dispute_id}/respond", headers=_auth(seller_a),
                    json={"body": "It left our store intact"})
    assert r.status_code == 201, r.text
    detail = client.get(f"/seller/disputes/{dispute_id}", headers=_auth(seller_a)).json()
    assert detail["status"] == "under_review" and detail["seller_responded_at"]
    bodies = [m["body"] for m in detail["messages"]]
    assert "Seller has a history here" not in bodies
    customer_view = client.get(f"/disputes/{dispute_id}", headers=_auth(ctx["token"])).json()
    assert "Seller has a history here" not in [m["body"] for m in customer_view["messages"]]
    assert "It left our store intact" in [m["body"] for m in customer_view["messages"]]
    admin_view = client.get(f"/admin/disputes/{dispute_id}", headers=_auth(admin_token)).json()
    assert "Seller has a history here" in [m["body"] for m in admin_view["messages"]]

    other_token, _ = _customer(db)
    assert client.get(f"/disputes/{dispute_id}", headers=_auth(other_token)).status_code == 404


def test_evidence_rules(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    dispute_id = _open(client, ctx, ga).json()["id"]
    url = f"/disputes/{dispute_id}/evidence"
    up = lambda name, data, ctype: client.post(url, headers=_auth(ctx["token"]),
                                               files={"file": (name, data, ctype)})

    assert up("fake.png", b"MZ not an image", "image/png").status_code == 400
    assert up("notes.txt", b"hello", "text/plain").status_code == 400
    assert up("big.png", b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024), "image/png").status_code == 413
    ids = []
    for i in range(5):
        r = up(f"photo{i}.png", PNG, "image/png")
        assert r.status_code == 201, r.text
        ids.append(r.json()["id"])
    assert up("photo6.png", PNG, "image/png").status_code == 400, "5 files per party"

    seller_a, seller_b = _seller_token(db, ctx["a"]), _seller_token(db, ctx["b"])
    r = client.post(f"/seller/disputes/{dispute_id}/evidence", headers=_auth(seller_a),
                    files={"file": ("doc.pdf", b"%PDF-1.4 test", "application/pdf")})
    assert r.status_code == 201, "the seller has their own 5"
    got = client.get(f"/seller/disputes/{dispute_id}/evidence/{ids[0]}", headers=_auth(seller_a))
    assert got.status_code == 200 and got.content == PNG
    assert client.get(f"/seller/disputes/{dispute_id}/evidence/{ids[0]}",
                      headers=_auth(seller_b)).status_code == 404


# ------------------------------------------------------------------ outcomes
def test_seller_refund_offer_needs_admin_approval(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    dispute_id = _open(client, ctx, ga).json()["id"]
    seller_a = _seller_token(db, ctx["a"])

    r = client.post(f"/seller/disputes/{dispute_id}/accept-refund", headers=_auth(seller_a),
                    json={"full": True, "include_delivery": True})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "under_review" and r.json()["refund"]["status"] == "requested"
    assert _bal(db, ctx["a"])["held"] == D("4100.00"), "no money moves before LEL approves"
    again = client.post(f"/seller/disputes/{dispute_id}/accept-refund", headers=_auth(seller_a),
                        json={"full": True})
    assert again.status_code == 409

    refund_id = r.json()["refund"]["id"]
    _, admin_token = _admin(db)
    r = client.post(f"/admin/refunds/{refund_id}/approve", headers=_auth(admin_token))
    assert r.status_code == 200 and r.json()["status"] == "completed"
    detail = client.get(f"/disputes/{dispute_id}", headers=_auth(ctx["token"])).json()
    assert detail["status"] == "resolved" and detail["outcome"] == "full_refund"
    assert _settlement(db, ga).status == "reversed"
    bal = _bal(db, ctx["a"])
    assert (bal["held"], bal["pending"], bal["available"]) == (D("0.00"), D("0.00"), D("0.00"))


def test_admin_partial_refund_by_amount_returns_commission_pro_rata(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _confirm(client, db, ctx)
    dispute_id = _open(client, ctx, ga, requested_outcome="partial_refund").json()["id"]
    _, admin_token = _admin(db)

    too_much = client.post(f"/admin/disputes/{dispute_id}/resolve", headers=_auth(admin_token),
                           json={"outcome": "partial_refund", "reason": "x", "amount": "5000"})
    assert too_much.status_code == 400
    r = client.post(f"/admin/disputes/{dispute_id}/resolve", headers=_auth(admin_token),
                    json={"outcome": "partial_refund", "reason": "Minor scratch", "amount": "1000"})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "partial_refund" and r.json()["refund"]["amount"] == "1000.00"
    refund = db.query(OrderGroupRefund).filter(OrderGroupRefund.group_id == ga.id).one()
    assert refund.delivery_fee_amount == D("0.00")

    # 4100 - 1000 sale + 100 commission back (10% of 1000)
    assert _bal(db, ctx["a"])["pending"] == D("3200.00")
    assert _settlement(db, ga).status == "holding"
    _release_all(db)
    assert _bal(db, ctx["a"])["available"] == D("3200.00")

    # A later full refund only returns what is left of the items.
    plan = settlement_service.plan_refund(db, _settlement(db, ga), None, True)
    assert plan["items_amount"] == D("3000.00") and plan["commission_amount"] == D("300.00")


def test_admin_full_refund_with_delivery_fee(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    dispute_id = _open(client, ctx, ga, reason_code="not_received").json()["id"]
    _, admin_token = _admin(db)
    r = client.post(f"/admin/disputes/{dispute_id}/resolve", headers=_auth(admin_token),
                    json={"outcome": "full_refund", "reason": "Courier lost it", "include_delivery": True})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "full_refund" and r.json()["refund"]["amount"] == "4500.00"
    assert _settlement(db, ga).status == "reversed"
    assert sum(_bal(db, ctx["a"]).values()) == D("0.00")

    again = client.post(f"/admin/disputes/{dispute_id}/resolve", headers=_auth(admin_token),
                        json={"outcome": "rejected", "reason": "x"})
    assert again.status_code == 409


def test_resolve_needs_a_reason_and_valid_outcome(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    dispute_id = _open(client, ctx, ga).json()["id"]
    _, admin_token = _admin(db)
    url = f"/admin/disputes/{dispute_id}/resolve"
    assert client.post(url, headers=_auth(admin_token), json={"outcome": "rejected", "reason": "  "}).status_code == 400
    assert client.post(url, headers=_auth(admin_token), json={"outcome": "maybe", "reason": "x"}).status_code == 400
    assert client.post(url, headers=_auth(admin_token),
                       json={"outcome": "partial_refund", "reason": "x"}).status_code == 400
    assert client.post(url, headers=_auth(admin_token),
                       json={"outcome": "seller_offer", "reason": "x"}).status_code == 400
    assert client.post(url, headers=_auth(ctx["token"]),
                       json={"outcome": "rejected", "reason": "x"}).status_code == 403


def test_legacy_status_edit_cannot_bypass_the_money_rules(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    dispute_id = _open(client, ctx, ga).json()["id"]
    _, admin_token = _admin(db)
    r = client.patch(f"/disputes/{dispute_id}", headers=_auth(admin_token), json={"status": "resolved"})
    assert r.status_code == 400
    assert _settlement(db, ga).status == "held"


# ------------------------------------------------------------------ deadlines
def test_seller_reminder_then_escalation(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    dispute_id = _open(client, ctx, ga).json()["id"]
    now = datetime.now(timezone.utc)

    assert seller_dispute_service.process_deadlines(db, now=now + timedelta(days=1)) == {"reminded": 0, "escalated": 0}
    assert seller_dispute_service.process_deadlines(db, now=now + timedelta(days=2, hours=12)) == {
        "reminded": 1, "escalated": 0}
    assert seller_dispute_service.process_deadlines(db, now=now + timedelta(days=2, hours=13))["reminded"] == 0
    assert seller_dispute_service.process_deadlines(db, now=now + timedelta(days=3, hours=1)) == {
        "reminded": 0, "escalated": 1}
    db.expire_all()
    dispute = db.get(Dispute, dispute_id)
    assert dispute.status == "under_review" and dispute.escalated_at is not None
    events = db.query(DisputeMessage).filter(DisputeMessage.dispute_id == dispute.id,
                                             DisputeMessage.kind == "event").count()
    assert events == 2


def test_seller_dispute_stats(client, db):
    ctx = _paid_mixed_order(client, db)
    ga = _group(db, ctx["order"], ctx["a"])
    dispute_id = _open(client, ctx, ga).json()["id"]
    _, admin_token = _admin(db)
    client.post(f"/admin/disputes/{dispute_id}/resolve", headers=_auth(admin_token),
                json={"outcome": "rejected", "reason": "No evidence"})
    r = client.get(f"/admin/sellers/{ctx['a'].id}/dispute-stats", headers=_auth(admin_token))
    assert r.status_code == 200
    assert r.json() | {"seller_id": None} == {
        "seller_id": None, "paid_orders": 1, "disputes": 1, "open": 0, "refunded": 0,
        "rejected": 1, "withdrawn": 0, "dispute_rate_percent": 100.0,
    }
    listed = client.get("/admin/disputes", headers=_auth(admin_token), params={"seller_id": str(ctx["a"].id)})
    assert listed.json()["total"] == 1


# ------------------------------------------------------------------ reports
def test_customer_reports(client, db):
    ctx = _paid_mixed_order(client, db)
    product = _product(db, ctx["a"], ctx["category"], "1500.00")
    token = ctx["token"]
    body = {"target_type": "product", "product_id": str(product.id), "reason_code": "counterfeit",
            "details": "Fake logo"}
    r = client.post("/reports", headers=_auth(token), json=body)
    assert r.status_code == 201, r.text
    report_id = r.json()["id"]
    assert r.json()["seller_id"] == str(ctx["a"].id)
    assert client.post("/reports", headers=_auth(token), json=body).status_code == 409
    assert client.post("/reports", headers=_auth(token), json={
        "target_type": "seller", "seller_id": str(ctx["main"].id), "reason_code": "scam", "details": "x",
    }).status_code == 404, "LEL's own store is not reportable as a seller"
    seller_report = client.post("/reports", headers=_auth(token), json={
        "target_type": "seller", "seller_id": str(ctx["a"].id), "reason_code": "scam", "details": "Asked for cash",
    })
    assert seller_report.status_code == 201, "a seller report is separate from the product report"
    assert client.post("/reports", headers=_auth(token), json={**body, "reason_code": "bad"}).status_code == 400

    r = client.post(f"/reports/{report_id}/evidence", headers=_auth(token),
                    files={"file": ("p.png", PNG, "image/png")})
    assert r.status_code == 201
    other_token, _ = _customer(db)
    assert client.post(f"/reports/{report_id}/evidence", headers=_auth(other_token),
                       files={"file": ("p.png", PNG, "image/png")}).status_code == 404

    seller_token = _seller_token(db, ctx["a"])
    assert client.get("/admin/reports", headers=_auth(seller_token)).status_code == 403

    _, admin_token = _admin(db)
    queue = client.get("/admin/reports", headers=_auth(admin_token), params={"status": "open"}).json()
    assert queue["total"] == 2
    r = client.post(f"/admin/reports/{report_id}/resolve", headers=_auth(admin_token),
                    json={"outcome": "action_taken", "note": "Listing hidden"})
    assert r.status_code == 200 and r.json()["status"] == "action_taken"
    mine = client.get("/reports", headers=_auth(token)).json()
    reviewed = next(x for x in mine if x["id"] == report_id)
    assert reviewed["status"] == "reviewed" and "admin_note" not in reviewed
    assert client.post("/reports", headers=_auth(token), json=body).status_code == 201, \
        "a new report is allowed once the old one is closed"
