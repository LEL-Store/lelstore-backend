"""Server-side checks that run before any money is requested from a customer.

The amount a client sends is never trusted on its own. Before a card charge or
bank-transfer account is created, the target (order or agreement) must belong
to the payer, still be payable, and the amount must match what the server says
is owed. Installment orders keep their own rules in
``order_installment_service.validate_installment_payment``.
"""

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from core.model import GeneralAgreement, Order, Payment

KOBO = Decimal("0.01")

ORDER_PAYABLE_STATUSES = ("pending", "processing")
AGREEMENT_PAYABLE_STATUSES = ("pending_deposit", "active", "defaulted")


def money(value: Any) -> Decimal:
    """Decimal naira rounded half-up to the kobo."""
    return Decimal(str(value if value is not None else 0)).quantize(
        KOBO, rounding=ROUND_HALF_UP
    )


def order_items_subtotal(order: Order) -> Decimal:
    return sum(
        (money(item.price) * int(item.quantity or 0) for item in order.order_items or []),
        Decimal("0.00"),
    )


def order_completed_total(db: Session, order_id) -> Decimal:
    rows = (
        db.query(Payment.amount)
        .filter(Payment.order_id == order_id, Payment.status == "completed")
        .all()
    )
    return sum((money(row.amount) for row in rows), Decimal("0.00"))


def order_outstanding(db: Session, order: Order) -> Decimal:
    return max(Decimal("0.00"), money(order.total_amount) - order_completed_total(db, order.id))


def order_checkout_completed(order: Order) -> bool:
    """True once checkout has chosen how the order reaches the customer."""
    if order.delivery_type == "pickup":
        return bool(order.pickup_location or order.pickup_address)
    return order.delivery_address is not None


def assert_order_total_consistent(order: Order) -> None:
    expected = order_items_subtotal(order) + money(order.delivery_fee)
    if expected != money(order.total_amount):
        raise HTTPException(
            status_code=409,
            detail="Your order total has changed. Please review checkout and try again.",
        )


def assert_fulfillment_split_consistent(db: Session, order: Order) -> None:
    """Multi-vendor: money is only taken for an order checkout has split.

    Every item must sit in a fulfilment group, the groups must add up to the
    order total, and every seller must still be able to sell (a seller may
    have been suspended between checkout and payment). Referral reward orders
    are main-store only and never split; legacy orders that already received
    money before mixed-cart checkout keep their existing behaviour.
    """
    if order.order_type == "referral_reward":
        return
    groups = list(order.fulfillment_groups or [])
    if not groups:
        if order_completed_total(db, order.id) > 0:
            return
        raise HTTPException(
            status_code=400,
            detail="Complete checkout (delivery or pickup) before paying for this order",
        )
    if any(item.fulfillment_group_id is None for item in order.order_items or []):
        raise HTTPException(
            status_code=409,
            detail="Your cart changed after checkout. Please review checkout and try again.",
        )
    split_total = sum(
        (money(g.subtotal) + money(g.delivery_fee) for g in groups), Decimal("0.00")
    )
    if split_total != money(order.total_amount):
        raise HTTPException(
            status_code=409,
            detail="Your order total has changed. Please review checkout and try again.",
        )

    from core.fulfillment_service import fulfillment_service

    for item in order.order_items or []:
        if item.product is not None:
            fulfillment_service.assert_product_sellable(item.product)


def validate_order_payment(
    db: Session,
    user_id: str,
    order: Optional[Order],
    amount_naira: Any,
    *,
    is_installment: bool,
) -> None:
    """Raise when ``amount_naira`` cannot be charged for ``order`` by ``user_id``."""
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    if str(order.buyer_id) != str(user_id):
        raise HTTPException(status_code=403, detail="You can only pay for your own orders")
    if order.status not in ORDER_PAYABLE_STATUSES:
        raise HTTPException(status_code=400, detail="This order can no longer be paid")
    if not order.order_items:
        raise HTTPException(status_code=400, detail="This order has no items")
    if not order_checkout_completed(order):
        raise HTTPException(
            status_code=400,
            detail="Complete checkout (delivery or pickup) before paying for this order",
        )
    assert_order_total_consistent(order)
    assert_fulfillment_split_consistent(db, order)

    if is_installment:
        # Installment plans have their own minimum/balance rules.
        from core.order_installment_service import order_installment_service

        order_installment_service.validate_installment_payment(
            db, user_id, order, amount_naira
        )
        return

    outstanding = order_outstanding(db, order)
    if outstanding <= 0:
        raise HTTPException(status_code=400, detail="This order has already been paid in full")
    if money(amount_naira) != outstanding:
        raise HTTPException(
            status_code=400,
            detail=f"Payment amount must be the order balance of ₦{outstanding:,.2f}",
        )


def agreement_remaining(agreement: GeneralAgreement) -> Decimal:
    if agreement.remaining_balance is not None:
        return money(agreement.remaining_balance)
    return money(agreement.total_price) - money(agreement.deposit_paid)


def validate_agreement_payment(
    user_id: str,
    agreement: Optional[GeneralAgreement],
    category: str,
    amount_naira: Any,
) -> None:
    """Raise when ``amount_naira`` cannot be charged for ``agreement`` by ``user_id``."""
    if agreement is None:
        raise HTTPException(status_code=404, detail="Agreement not found")
    if str(agreement.user_id) != str(user_id):
        raise HTTPException(status_code=403, detail="You can only pay for your own agreements")
    if agreement.status not in AGREEMENT_PAYABLE_STATUSES:
        raise HTTPException(status_code=400, detail="This agreement can no longer receive payments")

    amount = money(amount_naira)
    remaining = agreement_remaining(agreement)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be greater than zero")
    if remaining <= 0:
        raise HTTPException(status_code=400, detail="This agreement has no outstanding balance")
    if amount > remaining:
        raise HTTPException(
            status_code=400,
            detail=f"Payment amount cannot exceed the outstanding balance of ₦{remaining:,.2f}",
        )
    if category == "full_pay" and amount != remaining:
        raise HTTPException(
            status_code=400,
            detail=f"Full payment must be the outstanding balance of ₦{remaining:,.2f}",
        )
