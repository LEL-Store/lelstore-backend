"""Phase 12: seller notifications (decided 2026-12-19).

New seller events (in-app, email and push): new paid order, receipt
confirmed, a daily "money available" summary, refund decisions, payout
account review, payout approved, low / out of stock, commission rate
changes. Critical notices (account/KYC status, payout account changes,
dispute deadlines and outcomes, payout sent/failed) ignore preferences.

Notifications must never be sent for changes that are later rolled back,
and ``create_notification`` commits its session. ``defer`` therefore runs a
notifier only after the caller's transaction commits, in a fresh session on
the same database.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Optional

from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from core.logging_config import get_logger
from core.payment_validation import money

logger = get_logger(__name__)

LOW_STOCK_BELOW = 10
_LEVELS = {None: 0, "low": 1, "out": 2}


# ------------------------------------------------------------------ plumbing
def _run_deferred(session: Session) -> None:
    jobs = session.info.pop("lel_after_commit", [])
    if not jobs:
        return
    fresh = sessionmaker(bind=session.get_bind(), autoflush=False, expire_on_commit=False)()
    try:
        for fn, args in jobs:
            try:
                fn(fresh, *args)
            except Exception:
                logger.exception("Non-fatal: deferred seller notification failed")
                fresh.rollback()
    finally:
        fresh.close()


def _clear_deferred(session: Session) -> None:
    session.info.pop("lel_after_commit", None)


def defer(db: Session, fn: Callable[..., Any], *args) -> None:
    """Run ``fn(session, *args)`` once ``db`` commits; dropped on rollback."""
    db.connection()  # make sure a transaction is open, so a rollback is seen
    db.info.setdefault("lel_after_commit", []).append((fn, args))
    if not db.info.get("lel_after_commit_hooked"):
        db.info["lel_after_commit_hooked"] = True
        event.listen(db, "after_commit", _run_deferred)
        event.listen(db, "after_soft_rollback", lambda s, prev: _clear_deferred(s))


def _seller_user(db: Session, seller_id):
    from core.model import StoreProfile

    seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).first()
    if seller is None or seller.is_main_store or seller.user_id is None:
        return None, None
    return seller, seller.user_id


def send(db: Session, seller_id, *, type: str, title: str, message: str, group: str,
         data: Optional[Dict] = None, critical: bool = False, skip_email: bool = False) -> None:
    from core.notifications_service import create_notification

    seller, user_id = _seller_user(db, seller_id)
    if user_id is None:
        return
    try:
        create_notification(db, {
            "user_id": str(user_id),
            "type": type,
            "title": title,
            "message": message,
            "priority": "high" if critical else "medium",
            "channels": ["in_app", "email"],
            "preference_group": group,
            "critical": critical,
            "skip_email": skip_email,
            "data": {"seller_event": True, **(data or {})},
        })
    except Exception:
        logger.exception("Non-fatal: seller notification failed")
        db.rollback()


def _order_no(order_id) -> str:
    return str(order_id)[:8].upper() if order_id else "-"


# ------------------------------------------------------------------ events
def new_paid_order(db: Session, order_id) -> None:
    """One notice per seller per paid order, with their items and total."""
    from core.model import OrderCommissionSnapshot

    for snap in db.query(OrderCommissionSnapshot).filter(OrderCommissionSnapshot.order_id == order_id).all():
        units = sum(int(l.quantity) for l in snap.lines)
        send(
            db, snap.seller_id, type="order_confirmed", group="order_updates",
            title="New paid order",
            message=(f"Order #{_order_no(order_id)} is paid: {units} item(s), "
                     f"₦{money(snap.base_amount):,.2f}. Please accept and ship it."),
            data={"order_id": str(order_id), "group_id": str(snap.group_id)},
        )


def receipt_confirmed(db: Session, settlement_id) -> None:
    from core.model import SellerSettlement

    s = db.query(SellerSettlement).filter(SellerSettlement.id == settlement_id).first()
    if s is None:
        return
    who = "The customer" if s.confirmed_by == "customer" else "LEL"
    when = s.available_at.astimezone(timezone.utc).strftime("%d %b %Y") if s.available_at else "soon"
    send(
        db, s.seller_id, type="order_delivered", group="order_updates",
        title="Receipt confirmed",
        message=f"{who} confirmed order #{_order_no(s.order_id)} was received. "
                f"Your money for it becomes available on {when}.",
        data={"order_id": str(s.order_id),
              "group_id": str(s.group_id) if s.group_id else None,
              "settlement_id": str(s.id),
              "available_at": s.available_at.isoformat() if s.available_at else None},
    )


def money_available_summaries(db: Session, now: Optional[datetime] = None) -> int:
    """Daily: one summary per seller of settlements released since the last run."""
    from core.model import SellerSettlement
    from core.seller_ledger import ledger_service

    now = now or datetime.now(timezone.utc)
    rows = (
        db.query(SellerSettlement)
        .filter(SellerSettlement.status == "available", SellerSettlement.released_at.isnot(None),
                SellerSettlement.release_notified_at.is_(None))
        .with_for_update(skip_locked=True)
        .all()
    )
    totals: Dict[Any, Decimal] = defaultdict(lambda: Decimal("0.00"))
    counts: Dict[Any, int] = defaultdict(int)
    for s in rows:
        totals[s.seller_id] += ledger_service.settlement_remaining(db, s)
        counts[s.seller_id] += 1
        s.release_notified_at = now
    db.commit()
    for seller_id, total in totals.items():
        send(
            db, seller_id, type="payment_successful", group="payment_updates",
            title="Money available",
            message=f"₦{money(total):,.2f} from {counts[seller_id]} order(s) is now available to withdraw.",
            data={"amount": str(money(total)), "orders": counts[seller_id]},
        )
    return len(totals)


def refund_decided(db: Session, refund_id) -> None:
    from core.model import OrderGroupRefund

    r = db.query(OrderGroupRefund).filter(OrderGroupRefund.id == refund_id).first()
    if r is None:
        return
    order = _order_no(r.order_id)
    group_data = {
        "refund_id": str(r.id),
        "order_id": str(r.order_id),
        "group_id": str(r.group_id) if r.group_id else None,
    }
    if r.status == "completed":
        prefix = "Your refund request was approved. " if r.requested_by_role == "seller" else ""
        send(db, r.seller_id, type="payment_refunded", group="payment_updates", title="Refund sent",
             message=f"{prefix}₦{money(r.amount):,.2f} for order #{order} was refunded to the customer "
                     "and taken from your earnings for it.",
             data={**group_data, "status": r.status})
    elif r.status == "rejected" and r.requested_by_role == "seller":
        send(db, r.seller_id, type="payment_refunded", group="payment_updates", title="Refund request declined",
             message=f"Your refund request for order #{order} was declined: {r.failure_reason}",
             data={**group_data, "status": r.status})
    elif r.status == "failed":
        send(db, r.seller_id, type="payment_refunded", group="payment_updates", title="Refund failed",
             message=f"The ₦{money(r.amount):,.2f} refund for order #{order} could not be sent automatically. "
                     "LEL is reviewing it; your earnings have not been reversed.",
             data={**group_data, "status": r.status,
                   "reason": r.failure_reason})


def payout_account_reviewed(db: Session, account_id) -> None:
    from core.model import SellerPayoutAccount

    a = db.query(SellerPayoutAccount).filter(SellerPayoutAccount.id == account_id).first()
    if a is None:
        return
    if a.status == "verified":
        message = f"Your payout account ending {a.account_number[-4:]} was approved."
    else:
        message = f"Your payout account ending {a.account_number[-4:]} was not approved. {a.review_note or ''}".strip()
    send(db, a.seller_id, type="account_verified", group="account_updates", title="Payout account reviewed",
         message=message, data={"payout_account_id": str(a.id), "status": a.status}, critical=True)


def payout_account_changed(db: Session, account_id) -> None:
    """Security notice on every new payout account; cannot be switched off."""
    from core.model import SellerPayoutAccount

    a = db.query(SellerPayoutAccount).filter(SellerPayoutAccount.id == account_id).first()
    if a is None:
        return
    paused = a.payouts_allowed_from and a.payouts_allowed_from > datetime.now(timezone.utc)
    message = f"Your payout account was set to {a.bank_name or 'your bank'} ending {a.account_number[-4:]}."
    if paused:
        message += " Payouts are paused for 48 hours. If this wasn't you, contact LEL support now."
    send(db, a.seller_id, type="account_verified", group="account_updates", title="Payout account changed",
         message=message, data={"payout_account_id": str(a.id), "status": a.status}, critical=True)


def payout_approved(db: Session, payout_id) -> None:
    from core.model import SellerPayout

    p = db.query(SellerPayout).filter(SellerPayout.id == payout_id).first()
    if p is None:
        return
    send(db, p.seller_id, type="payment_successful", group="payment_updates", title="Payout approved",
         message=f"Your payout of ₦{money(p.net_amount):,.2f} was approved and is on its way to your bank.",
         data={"payout_id": str(p.id), "status": p.status})


def commission_changed(db: Session, rule_id) -> int:
    """Tell every independent seller about a new commission rule."""
    from core.model import CommissionRule, StoreProfile

    rule = db.query(CommissionRule).filter(CommissionRule.id == rule_id).first()
    if rule is None:
        return 0
    effective = rule.effective_from.astimezone(timezone.utc).strftime("%d %b %Y") if rule.effective_from else "now"
    sellers = (
        db.query(StoreProfile.id)
        .filter(StoreProfile.is_main_store.is_(False), StoreProfile.user_id.isnot(None),
                StoreProfile.account_status.in_(("active", "pending", "suspended")))
        .all()
    )
    for (seller_id,) in sellers:
        send(db, seller_id, type="system_announcement", group="payment_updates", title="Commission rate update",
             message=f"LEL's commission will be {rule.rate_percent}% on orders paid from {effective}.",
             data={"rule_id": str(rule.id), "rate_percent": str(rule.rate_percent)})
    return len(sellers)


def check_stock_levels(db: Session) -> Dict[str, int]:
    """Alert once when a seller's product drops to low (1–9) or out of stock;
    the alert resets when it is restocked (10 or more)."""
    from core.model import Product, StoreProfile

    counts = {"low": 0, "out": 0, "reset": 0}
    products = (
        db.query(Product)
        .join(StoreProfile, StoreProfile.id == Product.seller_id)
        .filter(StoreProfile.is_main_store.is_(False), Product.status != "inactive")
        .filter((Product.stock_quantity < LOW_STOCK_BELOW) | Product.stock_alert_level.isnot(None))
        .with_for_update(of=Product, skip_locked=True)
        .all()
    )
    alerts = []
    for p in products:
        qty = int(p.stock_quantity or 0)
        level = "out" if qty <= 0 else ("low" if qty < LOW_STOCK_BELOW else None)
        if level is None:
            if p.stock_alert_level is not None:
                counts["reset"] += 1
            p.stock_alert_level = None
            continue
        if _LEVELS[level] > _LEVELS[p.stock_alert_level]:
            alerts.append((p.seller_id, p.id, p.name, level, qty))
            counts[level] += 1
        p.stock_alert_level = level
    db.commit()
    for seller_id, product_id, name, level, qty in alerts:
        if level == "out":
            title, message = "Out of stock", f"{name} is out of stock. Restock it to keep selling."
        else:
            title, message = "Running low", f"Only {qty} left of {name}."
        send(db, seller_id, type="system_announcement", group="listing_updates", title=title,
             message=message, data={"product_id": str(product_id), "stock_level": level, "stock_quantity": qty})
    return counts
