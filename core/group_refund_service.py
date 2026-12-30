"""Phase 9: refunds of one seller's part of an order.

- A seller cancelling a paid group creates a refund *request* for everything
  in it (items + that seller's delivery fee). Nothing is sent to the customer
  until an admin approves it (decided 2026-12-15).
- An admin can also refund part of a group (e.g. a returned item); that is
  approved by the act of creating it.
- Approval sends the money back through Flutterwave (partial refund on the
  order's completed payment) and then reverses the seller's ledger.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from core.flutterwave_service import flutterwave_service
from core.logging_config import get_logger
from core.model import (
    Order,
    OrderFulfillmentGroup,
    OrderGroupRefund,
    Payment,
    SellerSettlement,
)
from core.payment_validation import money
from core.seller_ledger import settlement_service

logger = get_logger(__name__)


def _refundable_payments(db: Session, order_id) -> List[Tuple[Payment, Decimal]]:
    """Completed Flutterwave payments of the order with what is left to refund."""
    payments = (
        db.query(Payment)
        .filter(Payment.order_id == order_id, Payment.status == "completed")
        .order_by(Payment.created_at.desc())
        .with_for_update()
        .all()
    )
    out = []
    for payment in payments:
        meta = payment.transaction_metadata or {}
        if payment.payment_method != "flutterwave" or not meta.get("flw_id"):
            continue
        left = money(payment.amount) - money(meta.get("refunded_amount", 0))
        if left > 0:
            out.append((payment, left))
    return out


class GroupRefundService:
    def _settlement(self, db: Session, group: OrderFulfillmentGroup) -> SellerSettlement:
        settlement = settlement_service.for_group(db, group.id, lock=True)
        if settlement is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Only paid orders from independent sellers can be refunded here",
            )
        return settlement

    def request(
        self,
        db: Session,
        group: OrderFulfillmentGroup,
        *,
        reason: str,
        role: str,
        user_id,
        lines: Optional[List[Tuple[str, int]]] = None,
        include_delivery: bool = True,
        amount: Optional[Decimal] = None,
    ) -> OrderGroupRefund:
        reason = (reason or "").strip()
        if not reason:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A reason is required")
        settlement = self._settlement(db, group)
        open_request = (
            db.query(OrderGroupRefund.id)
            .filter(OrderGroupRefund.group_id == group.id, OrderGroupRefund.status == "requested")
            .first()
        )
        if open_request:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "A refund for this seller's items is already waiting for approval"
            )
        if amount is not None:
            plan = settlement_service.plan_amount_refund(db, settlement, amount, include_delivery)
        else:
            plan = settlement_service.plan_refund(db, settlement, lines, include_delivery)
        refund = OrderGroupRefund(
            order_id=group.order_id,
            group_id=group.id,
            seller_id=group.seller_id,
            amount=plan["amount"],
            items_amount=plan["items_amount"],
            delivery_fee_amount=plan["delivery_fee_amount"],
            lines=plan["lines"],
            reason=reason,
            status="requested",
            requested_by_role=role,
            requested_by_user_id=user_id,
        )
        db.add(refund)
        db.flush()
        return refund

    def approve(self, db: Session, refund_id, admin_id) -> OrderGroupRefund:
        refund = (
            db.query(OrderGroupRefund)
            .filter(OrderGroupRefund.id == refund_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if refund is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Refund not found")
        if refund.status != "requested":
            raise HTTPException(status.HTTP_409_CONFLICT, f"Refund is already {refund.status}")
        settlement = settlement_service.for_group(db, refund.group_id, lock=True)
        if settlement is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Seller earnings for this refund were not found")

        sent, error = self._send(db, refund)
        now = datetime.now(timezone.utc)
        refund.decided_by_user_id = admin_id
        refund.decided_at = now
        refund.provider_data = sent
        if error:
            refund.status = "failed"
            refund.failure_reason = error
            from core.seller_notifications import defer, refund_decided

            defer(db, refund_decided, refund.id)
            self._notify_buyer(db, refund, status="failed")
            defer(db, _notify_admins_refund_failed, refund.id)
            db.commit()
            return refund

        refund.status = "completed"
        db.flush()
        settlement_service.reverse_for_refund(db, settlement, refund, user_id=admin_id)
        from core.seller_dispute_service import seller_dispute_service

        dispute = seller_dispute_service.on_refund_completed(db, refund, admin_id)
        from core.seller_notifications import defer, refund_decided

        defer(db, refund_decided, refund.id)
        self._notify_buyer(db, refund, status="completed")
        db.commit()
        if dispute is not None:
            seller_dispute_service.notify_resolved(db, dispute)
        return refund

    def reject(self, db: Session, refund_id, admin_id, reason: str) -> OrderGroupRefund:
        refund = (
            db.query(OrderGroupRefund)
            .filter(OrderGroupRefund.id == refund_id)
            .with_for_update()
            .first()
        )
        if refund is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Refund not found")
        if refund.status != "requested":
            raise HTTPException(status.HTTP_409_CONFLICT, f"Refund is already {refund.status}")
        if not (reason or "").strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A reason is required")
        refund.status = "rejected"
        refund.failure_reason = reason.strip()
        refund.decided_by_user_id = admin_id
        refund.decided_at = datetime.now(timezone.utc)
        from core.seller_dispute_service import seller_dispute_service

        seller_dispute_service.on_refund_rejected(db, refund)
        from core.seller_notifications import defer, refund_decided

        defer(db, refund_decided, refund.id)
        self._notify_buyer(db, refund, status="rejected")
        db.commit()
        return refund

    def _send(self, db: Session, refund: OrderGroupRefund) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Refund ``refund.amount`` through Flutterwave. Prefers one payment
        that covers it; otherwise spreads it over the order's payments."""
        amount = money(refund.amount)
        payments = _refundable_payments(db, refund.order_id)
        if sum((left for _, left in payments), Decimal("0")) < amount:
            return [], "The order's payments do not cover this refund; refund it manually"
        single = next(((p, left) for p, left in payments if left >= amount), None)
        plan = [(single[0], amount)] if single else []
        if not plan:
            remaining = amount
            for payment, left in payments:
                part = min(left, remaining)
                plan.append((payment, part))
                remaining -= part
                if remaining == 0:
                    break

        sent: List[Dict[str, Any]] = []
        for payment, part in plan:
            meta = dict(payment.transaction_metadata or {})
            try:
                result = flutterwave_service.initiate_refund(int(meta["flw_id"]), amount=float(part))
                if not result.get("status") or result.get("status") == "error":
                    raise RuntimeError(result.get("message") or "refund rejected")
            except Exception as exc:  # provider said no, or did not answer
                logger.error(f"Group refund {refund.id} failed on payment {payment.id}: {exc}")
                if sent:
                    return sent, (
                        f"Partly refunded ({sum(Decimal(s['amount']) for s in sent)} of {amount}); "
                        f"the rest failed: {exc}. Finish it manually and record an adjustment."
                    )
                return sent, f"Refund failed: {exc}"
            meta["refunded_amount"] = str(money(meta.get("refunded_amount", 0)) + part)
            meta.setdefault("partial_refunds", [])
            meta["partial_refunds"] = [*meta["partial_refunds"], {"refund_id": str(refund.id), "amount": str(part)}]
            payment.transaction_metadata = meta
            if money(meta["refunded_amount"]) >= money(payment.amount):
                payment.status = "refunded"
            sent.append({"payment_id": str(payment.id), "amount": str(part), "provider": result.get("data")})
            db.flush()
        return sent, None

    def record_full_order_refund(self, db: Session, order_id, admin_id, reason: str) -> int:
        """The whole order was refunded outside this service (admin full
        payment refund): reverse every seller's remaining earnings."""
        groups = db.query(OrderFulfillmentGroup).filter(OrderFulfillmentGroup.order_id == order_id).all()
        count = 0
        for group in groups:
            settlement = settlement_service.for_group(db, group.id, lock=True)
            if settlement is None:
                continue
            try:
                plan = settlement_service.plan_refund(db, settlement, None, True)
            except HTTPException:
                continue  # nothing left
            refund = OrderGroupRefund(
                order_id=order_id, group_id=group.id, seller_id=group.seller_id,
                amount=plan["amount"], items_amount=plan["items_amount"],
                delivery_fee_amount=plan["delivery_fee_amount"], lines=plan["lines"],
                reason=reason or "Full order refund", status="completed",
                requested_by_role="admin", requested_by_user_id=admin_id,
                decided_by_user_id=admin_id, decided_at=datetime.now(timezone.utc),
                provider_data=[{"note": "refunded with the full payment refund"}],
            )
            db.add(refund)
            db.flush()
            settlement_service.reverse_for_refund(db, settlement, refund, user_id=admin_id)
            from core.seller_notifications import defer, refund_decided

            defer(db, refund_decided, refund.id)
            count += 1
        return count

    def _notify_buyer(
        self, db: Session, refund: OrderGroupRefund, *, status: str = "completed"
    ) -> None:
        """Queue the buyer's refund outcome notice for after commit."""
        from core.notifications_service import notify_after_commit

        order = db.query(Order).filter(Order.id == refund.order_id).first()
        if order is None:
            return
        order_ref = str(order.id)[:8].upper()
        amount = f"₦{money(refund.amount):,.2f}"
        if status == "completed":
            title = "Refund sent"
            message = f"{amount} for order #{order_ref} is on its way back to you."
        elif status == "failed":
            title = "Refund failed"
            message = (
                f"We could not send your {amount} refund for order #{order_ref} "
                "yet. LEL Store is reviewing it and will follow up."
            )
        elif status == "rejected":
            title = "Refund request declined"
            reason = (refund.failure_reason or "No reason provided").strip()
            message = f"The refund request for order #{order_ref} was declined: {reason}"
        else:
            return
        try:
            notify_after_commit(
                db,
                {
                    "user_id": str(order.buyer_id),
                    "type": "payment_refunded",
                    "title": title,
                    "message": message,
                    "channels": ["in_app", "email"],
                    "data": {
                        "order_id": str(order.id),
                        "refund_id": str(refund.id),
                        "amount": float(refund.amount),
                        "status": status,
                        "reason": refund.failure_reason,
                    },
                },
            )
        except Exception:
            logger.exception("Non-fatal: refund notification failed")


def _notify_admins_refund_failed(db: Session, refund_id) -> None:
    """Post-commit admin alert when the provider could not send a refund."""
    from core.system_settings_service import system_settings_service

    refund = (
        db.query(OrderGroupRefund).filter(OrderGroupRefund.id == refund_id).first()
    )
    if refund is None:
        return
    order_ref = str(refund.order_id)[:8].upper()
    try:
        system_settings_service.notify_admins(
            db=db,
            event_key="system_alert",
            priority="high",
            title="Refund failed",
            message=(
                f"The ₦{money(refund.amount):,.2f} refund for order #{order_ref} "
                f"could not be sent: {refund.failure_reason or 'provider error'}. "
                "Review it in Refunds."
            ),
            data={
                "refund_id": str(refund.id),
                "order_id": str(refund.order_id),
                "group_id": str(refund.group_id) if refund.group_id else None,
                "seller_id": str(refund.seller_id),
                "reason": refund.failure_reason,
            },
        )
    except Exception:
        logger.exception("Non-fatal: admin refund failure notification failed")


group_refund_service = GroupRefundService()
