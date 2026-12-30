"""Phase 9: seller ledger and settlement (release) rules.

Decided 2026-12-15:
- When an order is fully paid, each independent seller group's sale,
  commission (Phase 8 snapshot) and delivery fee are recorded as *pending*.
- The money starts an N-day hold only when the customer confirms receipt
  (or an admin confirms delivery when the customer does not respond). The
  seller marking a group delivered is not enough.
- After the hold it becomes *available* automatically, unless a dispute on
  the order is open: then it is *held* until the dispute closes.
- Refunds reverse the refunded lines' sale and commission (pro-rata) and,
  when refunded, the delivery fee, in whichever bucket the money sits. A
  refund after withdrawal can make *available* negative; it is repaid from
  future sales and no withdrawal is possible while it is not positive.

Balances are never stored: they are sums of immutable ledger entries.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from core.model import (
    LEDGER_BUCKETS,
    Dispute,
    OrderCommissionSnapshot,
    OrderFulfillmentGroup,
    OrderGroupRefund,
    SellerLedgerEntry,
    SellerSettlement,
    SystemSettings,
)
from core.payment_validation import money

logger = logging.getLogger(__name__)

DEFAULT_HOLD_DAYS = 7
DEFAULT_MIN_PAYOUT = Decimal("1000.00")
OPEN_DISPUTE_STATUSES = ("open", "under_review", "awaiting_seller")
ZERO = Decimal("0.00")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def finance_settings(db: Session) -> Tuple[int, Decimal]:
    """(settlement_hold_days, min_payout_amount) without creating rows."""
    row = db.query(SystemSettings).filter(SystemSettings.scope == "default").first()
    if row is None:
        return DEFAULT_HOLD_DAYS, DEFAULT_MIN_PAYOUT
    hold = row.settlement_hold_days if row.settlement_hold_days is not None else DEFAULT_HOLD_DAYS
    minimum = row.min_payout_amount if row.min_payout_amount is not None else DEFAULT_MIN_PAYOUT
    return int(hold), money(minimum)


# ---------------------------------------------------------------- ledger
class LedgerService:
    def post(
        self,
        db: Session,
        *,
        seller_id,
        entry_type: str,
        bucket: str,
        amount,
        description: str,
        idempotency_key: str,
        event_key: str,
        settlement_id=None,
        order_id=None,
        group_id=None,
        payout_id=None,
        refund_id=None,
        user_id=None,
    ) -> Optional[SellerLedgerEntry]:
        amount = money(amount)
        if amount == 0:
            return None
        if bucket not in LEDGER_BUCKETS:
            raise ValueError(f"Unknown ledger bucket {bucket}")
        existing = (
            db.query(SellerLedgerEntry)
            .filter(SellerLedgerEntry.idempotency_key == idempotency_key)
            .first()
        )
        if existing:
            return existing
        entry = SellerLedgerEntry(
            seller_id=seller_id,
            entry_type=entry_type,
            bucket=bucket,
            amount=amount,
            description=description,
            idempotency_key=idempotency_key,
            event_key=event_key,
            settlement_id=settlement_id,
            order_id=order_id,
            group_id=group_id,
            payout_id=payout_id,
            refund_id=refund_id,
            created_by_user_id=user_id,
        )
        db.add(entry)
        db.flush()
        return entry

    def move(
        self,
        db: Session,
        *,
        seller_id,
        amount,
        from_bucket: str,
        to_bucket: str,
        entry_type: str,
        description: str,
        event_key: str,
        **refs,
    ) -> None:
        """Move money between buckets: two entries sharing ``event_key``."""
        amount = money(amount)
        if amount == 0 or from_bucket == to_bucket:
            return
        self.post(
            db, seller_id=seller_id, entry_type=entry_type, bucket=from_bucket,
            amount=-amount, description=description,
            idempotency_key=f"{event_key}:from:{from_bucket}", event_key=event_key, **refs,
        )
        self.post(
            db, seller_id=seller_id, entry_type=entry_type, bucket=to_bucket,
            amount=amount, description=description,
            idempotency_key=f"{event_key}:to:{to_bucket}", event_key=event_key, **refs,
        )

    def balances(self, db: Session, seller_id) -> Dict[str, Decimal]:
        rows = (
            db.query(SellerLedgerEntry.bucket, func.coalesce(func.sum(SellerLedgerEntry.amount), 0))
            .filter(SellerLedgerEntry.seller_id == seller_id)
            .group_by(SellerLedgerEntry.bucket)
            .all()
        )
        out = {bucket: ZERO for bucket in LEDGER_BUCKETS}
        for bucket, total in rows:
            out[bucket] = money(total)
        return out

    def settlement_remaining(self, db: Session, settlement: SellerSettlement) -> Decimal:
        """What this settlement still contributes to its current bucket."""
        total = (
            db.query(func.coalesce(func.sum(SellerLedgerEntry.amount), 0))
            .filter(
                SellerLedgerEntry.settlement_id == settlement.id,
                SellerLedgerEntry.bucket == settlement.bucket,
            )
            .scalar()
        )
        return money(total)


ledger_service = LedgerService()


# ------------------------------------------------------------ settlement
class SettlementService:
    def open_for_order(self, db: Session, order) -> List[SellerSettlement]:
        """Record pending earnings for every commission snapshot of a paid order.

        Idempotent (one settlement per group; ledger keys are unique).
        """
        created = []
        snapshots = (
            db.query(OrderCommissionSnapshot)
            .filter(OrderCommissionSnapshot.order_id == order.id)
            .all()
        )
        for snap in snapshots:
            if snap.group_id is None:
                continue
            exists = (
                db.query(SellerSettlement.id)
                .filter(SellerSettlement.group_id == snap.group_id)
                .first()
            )
            if exists:
                continue
            settlement = SellerSettlement(
                seller_id=snap.seller_id,
                order_id=snap.order_id,
                group_id=snap.group_id,
                snapshot_id=snap.id,
                status="pending",
                bucket="pending",
            )
            db.add(settlement)
            db.flush()
            order_no = str(order.id)[:8].upper()
            refs = dict(settlement_id=settlement.id, order_id=order.id, group_id=snap.group_id)
            key = f"settlement:{settlement.id}:open"
            ledger_service.post(
                db, seller_id=snap.seller_id, entry_type="sale", bucket="pending",
                amount=snap.base_amount, description=f"Sale, order #{order_no}",
                idempotency_key=f"{key}:sale", event_key=key, **refs,
            )
            ledger_service.post(
                db, seller_id=snap.seller_id, entry_type="commission", bucket="pending",
                amount=-snap.commission_amount,
                description=f"Platform commission ({snap.rate_percent}%), order #{order_no}",
                idempotency_key=f"{key}:commission", event_key=key, **refs,
            )
            ledger_service.post(
                db, seller_id=snap.seller_id, entry_type="delivery_fee", bucket="pending",
                amount=snap.delivery_fee, description=f"Delivery fee, order #{order_no}",
                idempotency_key=f"{key}:delivery", event_key=key, **refs,
            )
            created.append(settlement)
        return created

    def for_group(self, db: Session, group_id, *, lock: bool = False) -> Optional[SellerSettlement]:
        query = db.query(SellerSettlement).filter(SellerSettlement.group_id == group_id)
        if lock:
            query = query.with_for_update().populate_existing()
        return query.first()

    # ---- receipt confirmation -------------------------------------------
    def confirm_receipt(
        self,
        db: Session,
        group: OrderFulfillmentGroup,
        *,
        by: str,
        user_id,
        note: Optional[str] = None,
    ) -> SellerSettlement:
        """Customer (or admin) confirms the seller's items arrived.

        Starts the N-day hold. If the seller had only marked the group
        shipped, the group becomes delivered as well.
        """
        from core.seller_order_service import seller_order_service

        settlement = self.for_group(db, group.id, lock=True)
        if settlement is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "This part of the order has no seller earnings to confirm",
            )
        if settlement.status == "held" and settlement.held_from_status == "pending":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "A dispute is open for these items; close it before confirming receipt",
            )
        if settlement.status != "pending":
            raise HTTPException(status.HTTP_409_CONFLICT, "Receipt has already been confirmed")
        if group.status not in ("shipped", "delivered"):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Receipt can be confirmed once the seller has shipped the items",
            )

        delivered_now = False
        if group.status == "shipped":
            delivered_now = True
            group.status = "delivered"
            for item in group.items or []:
                if item.status not in ("cancelled", "delivered"):
                    item.status = "delivered"
            seller_order_service._add_event(
                db, group, "delivered",
                note=note or ("Customer confirmed receipt" if by == "customer" else "Admin confirmed delivery"),
                actor_role=by, actor_user_id=user_id,
            )
            seller_order_service._recompute_order_status(db, group.order)

        # The buyer hears about a delivery confirmed on their behalf, and when
        # their own confirmation is what moved the group to delivered. A buyer
        # confirming a group the seller already marked delivered is not sent a
        # duplicate "delivered" notice.
        if by == "admin" or delivered_now:
            from core.notification_utils import send_order_notification

            order_number = str(group.order_id)[:8].upper()
            if by == "admin":
                message = (
                    f"LEL Store confirmed delivery of your items for order "
                    f"#{order_number}."
                )
            else:
                message = (
                    f"Your items for order #{order_number} have been delivered. "
                    "Thanks for confirming."
                )
            try:
                send_order_notification(
                    db=db,
                    user_id=str(group.order.buyer_id),
                    order_id=str(group.order_id),
                    status="delivered",
                    message=message,
                    is_seller=False,
                    order_data={
                        "order_id": str(group.order_id),
                        "fulfillment_group_id": str(group.id),
                        "seller_id": str(group.seller_id),
                        "status": "delivered",
                        "actor_role": by,
                    },
                    preference_group="order_updates",
                )
            except Exception as exc:  # notifications must never fail the action
                logger.warning(
                    "Failed to queue buyer delivery notice for group %s: %s",
                    group.id,
                    exc,
                )

        hold_days, _ = finance_settings(db)
        now = _now()
        settlement.status = "holding"
        settlement.confirmed_by = by
        settlement.confirmed_by_user_id = user_id
        settlement.confirmed_at = now
        settlement.hold_days = hold_days
        settlement.available_at = now + timedelta(days=hold_days)
        db.flush()
        from core.seller_notifications import defer, receipt_confirmed

        defer(db, receipt_confirmed, settlement.id)
        if hold_days == 0:
            self.release_due(db, now=now, settlement_ids=[settlement.id])
        return settlement

    # ---- release job ------------------------------------------------------
    def _has_open_dispute(self, db: Session, settlement: SellerSettlement) -> bool:
        """An open dispute on this seller's group, or a legacy whole-order
        dispute (no group) on the order."""
        from sqlalchemy import and_, or_

        if settlement.order_id is None and settlement.group_id is None:
            return False
        scopes = []
        if settlement.group_id is not None:
            scopes.append(Dispute.group_id == settlement.group_id)
        if settlement.order_id is not None:
            scopes.append(and_(Dispute.group_id.is_(None), Dispute.order_id == settlement.order_id))
        return (
            db.query(Dispute.id)
            .filter(or_(*scopes), Dispute.status.in_(OPEN_DISPUTE_STATUSES))
            .first()
            is not None
        )

    # ---- phase 10: dispute hold / resume ------------------------------------
    def hold_for_dispute(self, db: Session, settlement: SellerSettlement, dispute) -> None:
        """Freeze the seller's money for a disputed group and pause the timer.

        The caller holds the settlement row lock.
        """
        now = _now()
        if settlement.status in ("pending", "holding"):
            settlement.held_from_status = settlement.status
            remaining = None
            if settlement.status == "holding" and settlement.available_at is not None:
                remaining = max(0, int((settlement.available_at - now).total_seconds()))
            settlement.hold_remaining_seconds = remaining
            order_no = str(settlement.order_id)[:8].upper() if settlement.order_id else "-"
            self._move_settlement(
                db, settlement, "held", "hold",
                f"Held: dispute opened on order #{order_no}", f"dispute:{dispute.id}:hold",
            )
        elif settlement.status == "held":
            # Already held by a legacy whole-order dispute at release time.
            settlement.held_from_status = settlement.held_from_status or "holding"
            settlement.hold_remaining_seconds = settlement.hold_remaining_seconds or 0
        else:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "This seller has already been paid for these items; contact support instead",
            )
        settlement.status = "held"
        settlement.available_at = None
        settlement.held_reason = "A dispute on these items is open"
        db.flush()

    def resume_after_dispute(self, db: Session, settlement: SellerSettlement, dispute) -> None:
        """Undo the dispute hold: back to waiting for receipt, or continue the
        hold with the time that was left (released now if none was).

        Call after the dispute's status is closed/resolved, with the row lock.
        """
        if settlement.status != "held":
            return  # e.g. fully refunded (reversed)
        if self._has_open_dispute(db, settlement):
            return
        now = _now()
        previous = settlement.held_from_status or "holding"
        order_no = str(settlement.order_id)[:8].upper() if settlement.order_id else "-"
        self._move_settlement(
            db, settlement, "pending", "release",
            f"Dispute closed on order #{order_no}", f"dispute:{dispute.id}:resume",
        )
        settlement.held_reason = None
        settlement.held_from_status = None
        if previous == "pending":
            settlement.status = "pending"
            settlement.available_at = None
            settlement.hold_remaining_seconds = None
            db.flush()
            return
        remaining = settlement.hold_remaining_seconds or 0
        settlement.hold_remaining_seconds = None
        settlement.status = "holding"
        settlement.available_at = now + timedelta(seconds=remaining)
        db.flush()
        if remaining <= 0:
            self.release_due(db, now=now, settlement_ids=[settlement.id])

    def _move_settlement(self, db, settlement, to_bucket, entry_type, description, event):
        amount = ledger_service.settlement_remaining(db, settlement)
        ledger_service.move(
            db, seller_id=settlement.seller_id, amount=amount,
            from_bucket=settlement.bucket, to_bucket=to_bucket, entry_type=entry_type,
            description=description, event_key=f"settlement:{settlement.id}:{event}",
            settlement_id=settlement.id, order_id=settlement.order_id, group_id=settlement.group_id,
        )
        settlement.bucket = to_bucket

    def release_due(
        self, db: Session, *, now: Optional[datetime] = None, settlement_ids: Optional[Sequence] = None
    ) -> Dict[str, int]:
        """Release settlements whose hold has ended; hold any with an open dispute.

        Safe to run concurrently: rows are locked with SKIP LOCKED.
        """
        now = now or _now()
        query = (
            db.query(SellerSettlement)
            .filter(
                SellerSettlement.status.in_(("holding", "held")),
                SellerSettlement.available_at <= now,
            )
        )
        if settlement_ids is not None:
            query = query.filter(SellerSettlement.id.in_(list(settlement_ids)))
        rows = query.with_for_update(skip_locked=True).all()
        counts = {"released": 0, "held": 0}
        for settlement in rows:
            order_no = str(settlement.order_id)[:8].upper() if settlement.order_id else "-"
            if self._has_open_dispute(db, settlement):
                if settlement.status != "held":
                    self._move_settlement(
                        db, settlement, "held", "hold",
                        f"Held: open dispute on order #{order_no}", f"hold:{now.timestamp()}",
                    )
                    settlement.status = "held"
                    settlement.held_reason = "An open dispute on this order"
                    counts["held"] += 1
                continue
            self._move_settlement(
                db, settlement, "available", "release",
                f"Released, order #{order_no}", f"release:{now.timestamp()}",
            )
            settlement.status = "available"
            settlement.released_at = now
            settlement.held_reason = None
            counts["released"] += 1
        db.flush()
        return counts

    # ---- refunds ------------------------------------------------------------
    def refunded_quantities(self, db: Session, group_id) -> Tuple[Dict[str, int], Dict[str, Decimal], bool]:
        """Per item: quantity refunded and commission already reversed; and
        whether the delivery fee was refunded. Completed refunds only."""
        qty: Dict[str, int] = {}
        commission: Dict[str, Decimal] = {}
        delivery = False
        refunds = (
            db.query(OrderGroupRefund)
            .filter(OrderGroupRefund.group_id == group_id, OrderGroupRefund.status == "completed")
            .all()
        )
        for refund in refunds:
            delivery = delivery or money(refund.delivery_fee_amount) > 0
            for line in refund.lines or []:
                if line.get("order_item_id") is None:
                    continue  # an amount refund (phase 10), not tied to units
                key = str(line["order_item_id"])
                qty[key] = qty.get(key, 0) + int(line["quantity"])
                commission[key] = commission.get(key, ZERO) + money(line.get("commission", 0))
        return qty, commission, delivery

    def refunded_totals(self, db: Session, group_id) -> Tuple[Decimal, Decimal]:
        """(items amount refunded, commission reversed) over completed refunds."""
        items = ZERO
        commission = ZERO
        refunds = (
            db.query(OrderGroupRefund)
            .filter(OrderGroupRefund.group_id == group_id, OrderGroupRefund.status == "completed")
            .all()
        )
        for refund in refunds:
            items += money(refund.items_amount)
            for line in refund.lines or []:
                commission += money(line.get("commission", 0))
        return money(items), money(commission)

    def plan_amount_refund(
        self, db: Session, settlement: SellerSettlement, amount, include_delivery: bool
    ) -> Dict:
        """A refund of a set amount of the seller's items (phase 10 partial
        dispute outcome). Commission is returned in proportion to it."""
        snapshot = settlement.snapshot
        amount = money(amount)
        if amount <= 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Refund amount must be greater than zero")
        refunded_items, reversed_commission = self.refunded_totals(db, settlement.group_id)
        left_items = money(snapshot.base_amount) - refunded_items
        left_commission = money(snapshot.commission_amount) - reversed_commission
        if amount > left_items:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Only ₦{left_items:,.2f} of this seller's items can still be refunded",
            )
        commission = money(left_commission * amount / left_items) if left_items > 0 else ZERO
        _, _, delivery_done = self.refunded_quantities(db, settlement.group_id)
        delivery_fee = money(snapshot.delivery_fee) if include_delivery and not delivery_done else ZERO
        return {
            "lines": [{"order_item_id": None, "quantity": 0, "amount": str(amount), "commission": str(commission)}],
            "items_amount": amount,
            "commission_amount": commission,
            "delivery_fee_amount": delivery_fee,
            "amount": money(amount + delivery_fee),
            "fully_refunded": False,
        }

    def plan_refund(
        self,
        db: Session,
        settlement: SellerSettlement,
        lines: Optional[Iterable[Tuple[str, int]]],
        include_delivery: bool,
    ) -> Dict:
        """Work out a refund's lines and amounts. ``lines=None`` = everything left."""
        snapshot = settlement.snapshot
        by_item = {str(l.order_item_id): l for l in snapshot.lines if l.order_item_id}
        done_qty, done_comm, delivery_done = self.refunded_quantities(db, settlement.group_id)

        if lines is None:
            lines = [
                (key, l.quantity - done_qty.get(key, 0))
                for key, l in by_item.items()
                if l.quantity - done_qty.get(key, 0) > 0
            ]
        planned = []
        items_total = ZERO
        commission_total = ZERO
        for item_id, quantity in lines:
            key = str(item_id)
            line = by_item.get(key)
            if line is None:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Item is not part of this seller's order")
            left = line.quantity - done_qty.get(key, 0)
            if quantity < 1 or quantity > left:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"Only {left} unit(s) of this item can still be refunded",
                )
            base = money(money(line.unit_price) * quantity)
            if quantity == left:
                # Last refund for the line takes exactly what is left, so
                # rounding never leaves or over-reverses a kobo.
                comm = money(line.line_commission - done_comm.get(key, ZERO))
            else:
                comm = money(line.line_commission * quantity / line.quantity)
            planned.append({"order_item_id": key, "quantity": quantity, "amount": str(base), "commission": str(comm)})
            items_total += base
            commission_total += comm

        # An earlier amount refund (phase 10) already returned part of the
        # items' value: never refund or reverse more than what is left.
        refunded_items, reversed_commission = self.refunded_totals(db, settlement.group_id)
        left_items = money(snapshot.base_amount) - refunded_items
        left_commission = money(snapshot.commission_amount) - reversed_commission
        if planned and items_total > left_items:
            excess = items_total - left_items
            last = planned[-1]
            if money(last["amount"]) < excess:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"Only ₦{left_items:,.2f} of this seller's items can still be refunded",
                )
            last["amount"] = str(money(money(last["amount"]) - excess))
            items_total = left_items
        if planned and commission_total > left_commission:
            excess = commission_total - left_commission
            last = planned[-1]
            last["commission"] = str(max(ZERO, money(money(last["commission"]) - excess)))
            commission_total = left_commission

        delivery_fee = ZERO
        if include_delivery and not delivery_done:
            delivery_fee = money(snapshot.delivery_fee)
        if items_total == 0 and delivery_fee == 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing left to refund for this seller")

        fully = (
            delivery_done or delivery_fee > 0 or money(snapshot.delivery_fee) == 0
        ) and all(
            done_qty.get(key, 0) + next((p["quantity"] for p in planned if p["order_item_id"] == key), 0)
            >= l.quantity
            for key, l in by_item.items()
        )
        return {
            "lines": planned,
            "items_amount": money(items_total),
            "commission_amount": money(commission_total),
            "delivery_fee_amount": delivery_fee,
            "amount": money(items_total + delivery_fee),
            "fully_refunded": fully,
        }

    def reverse_for_refund(self, db: Session, settlement: SellerSettlement, refund: OrderGroupRefund, user_id=None) -> None:
        """Ledger side of a completed refund, in the settlement's current bucket."""
        commission = money(sum((Decimal(str(l.get("commission", 0))) for l in refund.lines or []), ZERO))
        key = f"refund:{refund.id}"
        refs = dict(
            settlement_id=settlement.id, order_id=settlement.order_id,
            group_id=settlement.group_id, refund_id=refund.id, user_id=user_id,
        )
        bucket = settlement.bucket
        ledger_service.post(
            db, seller_id=settlement.seller_id, entry_type="refund", bucket=bucket,
            amount=-money(refund.items_amount), description=f"Refund to customer: {refund.reason}",
            idempotency_key=f"{key}:items", event_key=key, **refs,
        )
        ledger_service.post(
            db, seller_id=settlement.seller_id, entry_type="commission_reversal", bucket=bucket,
            amount=commission, description="Commission returned on refunded items",
            idempotency_key=f"{key}:commission", event_key=key, **refs,
        )
        ledger_service.post(
            db, seller_id=settlement.seller_id, entry_type="delivery_fee_refund", bucket=bucket,
            amount=-money(refund.delivery_fee_amount), description="Delivery fee refunded to customer",
            idempotency_key=f"{key}:delivery", event_key=key, **refs,
        )
        db.flush()
        _, _, delivery_done = self.refunded_quantities(db, settlement.group_id)
        snapshot = settlement.snapshot
        done_qty, _, _ = self.refunded_quantities(db, settlement.group_id)
        all_items = all(
            done_qty.get(str(l.order_item_id), 0) >= l.quantity for l in snapshot.lines if l.order_item_id
        )
        if all_items and (delivery_done or money(snapshot.delivery_fee) == 0):
            if settlement.status in ("pending", "holding", "held"):
                settlement.status = "reversed"
        db.flush()


settlement_service = SettlementService()
