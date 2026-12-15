"""Release stock held by abandoned carts.

Adding a product to the cart reserves (decrements) its stock immediately. A
cart nobody touches for ``STALE_CART_DAYS`` gives that stock back: the cart's
items are removed, stock is restored, and the customer is told.

Only untouched standard carts (`pending`, no pending payment) are affected.
Orders whose payment has started are `processing` and are never touched here.
"""

import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import exists, or_
from sqlalchemy.orm import Session

from core.model import Order, OrderItem, Payment, Product

logger = logging.getLogger(__name__)


def _stale_cart_ids(db: Session, threshold: datetime):
    recent_item = exists().where(
        OrderItem.order_id == Order.id,
        or_(OrderItem.created_at >= threshold, OrderItem.updated_at >= threshold),
    )
    pending_payment = exists().where(
        Payment.order_id == Order.id, Payment.status == "pending"
    )
    rows = (
        db.query(Order.id)
        .filter(
            Order.status == "pending",
            Order.order_type == "standard",
            Order.updated_at < threshold,
            ~recent_item,
            ~pending_payment,
        )
        .all()
    )
    return [row.id for row in rows]


def _notify_buyer(db: Session, buyer_id, order_id, item_count: int) -> None:
    try:
        from core.notifications_service import create_notification

        create_notification(db, {
            "user_id": str(buyer_id),
            "type": "order_cancelled",
            "title": "Your cart was cleared",
            "message": (
                f"The {item_count} item(s) left in your cart were released back to "
                "stock after a period of inactivity. Add them again whenever you're ready."
            ),
            "priority": "low",
            "channels": ["in_app"],
            "data": {"context": "cart", "order_id": str(order_id)},
        })
    except Exception:
        logger.exception(f"Non-fatal: failed to notify buyer about cleared cart {order_id}")
        db.rollback()


def release_stale_carts(db: Session, days: int, now: Optional[datetime] = None) -> int:
    """Empty carts idle for ``days`` days and restore their stock. Returns the count."""
    now = now or datetime.utcnow()
    threshold = now - timedelta(days=days)
    released = 0

    for order_id in _stale_cart_ids(db, threshold):
        try:
            order = (
                db.query(Order)
                .filter(Order.id == order_id, Order.status == "pending")
                .with_for_update(skip_locked=True)
                .first()
            )
            if order is None:
                continue  # paid, changed or locked meanwhile

            items = list(order.order_items or [])
            for item in items:
                product = (
                    db.query(Product)
                    .filter(Product.id == item.product_id)
                    .with_for_update()
                    .first()
                )
                if product is None:
                    continue
                product.stock_quantity = int(product.stock_quantity or 0) + int(item.quantity or 0)
                if product.status == "out_of_stock" and product.stock_quantity > 0:
                    product.status = "active"

            buyer_id = order.buyer_id
            db.delete(order)
            db.commit()
            released += 1
            logger.info(f"Released stale cart {order_id} ({len(items)} line(s))")
            _notify_buyer(db, buyer_id, order_id, len(items))
        except Exception:
            db.rollback()
            logger.exception(f"Failed to release stale cart {order_id}")

    return released
