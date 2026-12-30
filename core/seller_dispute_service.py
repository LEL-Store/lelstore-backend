"""Phase 10: disputes against one independent seller's part of an order.

Decided 2026-12-18:
- Only the customer opens a dispute, against one seller group, from payment
  until that seller's money becomes available. One open dispute per group.
- Opening it holds only that seller's money and pauses the hold timer; when
  the dispute ends the remaining time continues (or it goes back to waiting
  for receipt if receipt was never confirmed).
- The seller has 3 days to answer (message/evidence or accept a refund);
  otherwise it goes to LEL review automatically.
- A refund the seller accepts still needs admin approval (Phase 9 rule).
- Admins reject the claim, or refund all / part of the seller's items
  (chosen items or a set amount), choosing whether the delivery fee goes
  back. A reason is always required.

Legacy disputes (whole order / agreement, ``group_id`` empty) keep the old
``/disputes`` flow untouched.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core import case_storage
from core.config import settings
from core.group_refund_service import group_refund_service
from core.logging_config import get_logger
from core.model import (
    DISPUTE_REASONS,
    CaseEvidence,
    Dispute,
    DisputeMessage,
    Order,
    OrderFulfillmentGroup,
    OrderGroupRefund,
    SellerSettlement,
    StoreProfile,
)
from core.payment_validation import money
from core.seller_ledger import settlement_service

logger = get_logger(__name__)

SELLER_RESPONSE_DAYS = 3
REMINDER_BEFORE = timedelta(hours=24)
OPEN_STATUSES = ("awaiting_seller", "under_review", "open")
OUTCOMES = ("rejected", "full_refund", "partial_refund", "seller_offer")
REQUESTED_OUTCOMES = ("full_refund", "partial_refund")
REASON_LABELS = {
    "not_received": "Not received",
    "damaged": "Damaged",
    "wrong_item": "Wrong item",
    "missing_items": "Missing items",
    "not_as_described": "Not as described",
    "other": "Other",
}
MAX_TEXT = 5000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: Optional[str], what: str) -> str:
    value = (value or "").strip()
    if not value:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{what} is required")
    if len(value) > MAX_TEXT:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{what} is too long (max {MAX_TEXT} characters)")
    return value


def _ref(dispute: Dispute) -> str:
    return str(dispute.id)[:8].upper()


class SellerDisputeService:
    # ------------------------------------------------------------- lookups
    def _lock(self, db: Session, dispute_id) -> Dispute:
        dispute = (
            db.query(Dispute)
            .filter(Dispute.id == dispute_id, Dispute.group_id.isnot(None))
            .with_for_update()
            .populate_existing()
            .first()
        )
        if dispute is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
        return dispute

    def for_customer(self, db: Session, user_id, dispute_id, *, lock: bool = False) -> Dispute:
        dispute = self._lock(db, dispute_id) if lock else (
            db.query(Dispute).filter(Dispute.id == dispute_id, Dispute.group_id.isnot(None)).first()
        )
        if dispute is None or str(dispute.user_id) != str(user_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
        return dispute

    def for_seller(self, db: Session, seller: StoreProfile, dispute_id, *, lock: bool = False) -> Dispute:
        dispute = self._lock(db, dispute_id) if lock else (
            db.query(Dispute).filter(Dispute.id == dispute_id, Dispute.group_id.isnot(None)).first()
        )
        if dispute is None or str(dispute.seller_id) != str(seller.id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
        return dispute

    def for_admin(self, db: Session, dispute_id, *, lock: bool = False) -> Dispute:
        if lock:
            return self._lock(db, dispute_id)
        dispute = db.query(Dispute).filter(Dispute.id == dispute_id, Dispute.group_id.isnot(None)).first()
        if dispute is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
        return dispute

    def _require_open(self, dispute: Dispute) -> None:
        if dispute.status not in OPEN_STATUSES:
            raise HTTPException(status.HTTP_409_CONFLICT, f"This dispute is already {dispute.status}")

    def _event(self, db: Session, dispute: Dispute, body: str, *, internal: bool = False) -> None:
        db.add(DisputeMessage(
            dispute_id=dispute.id, author_role="system", kind="event", body=body, internal=internal,
        ))

    def _pending_refund(self, db: Session, dispute: Dispute) -> Optional[OrderGroupRefund]:
        if dispute.refund_id is None:
            return None
        return (
            db.query(OrderGroupRefund)
            .filter(OrderGroupRefund.id == dispute.refund_id, OrderGroupRefund.status == "requested")
            .first()
        )

    # ------------------------------------------------------------- open
    def _disputed_items(self, group: OrderFulfillmentGroup, settlement: SellerSettlement, db: Session,
                        items: Optional[List[Tuple[str, int]]]) -> List[Dict]:
        done_qty, _, _ = settlement_service.refunded_quantities(db, group.id)
        by_id = {str(i.id): i for i in group.items or [] if i.status != "cancelled"}
        if not items:
            out = [
                {"order_item_id": key, "quantity": i.quantity - done_qty.get(key, 0)}
                for key, i in by_id.items()
                if i.quantity - done_qty.get(key, 0) > 0
            ]
            if not out:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing left to dispute for this seller")
            return out
        out = []
        seen = set()
        for item_id, quantity in items:
            key = str(item_id)
            item = by_id.get(key)
            if item is None or key in seen:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Item is not part of this seller's order")
            seen.add(key)
            left = item.quantity - done_qty.get(key, 0)
            if quantity < 1 or quantity > left:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, f"Only {left} unit(s) of this item can be disputed"
                )
            out.append({"order_item_id": key, "quantity": int(quantity)})
        return out

    def open(
        self,
        db: Session,
        *,
        user_id,
        order_id,
        group_id,
        reason_code: str,
        details: str,
        requested_outcome: str,
        items: Optional[List[Tuple[str, int]]] = None,
    ) -> Dispute:
        if reason_code not in DISPUTE_REASONS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose a valid reason")
        if requested_outcome not in REQUESTED_OUTCOMES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose a full or partial refund")
        details = _text(details, "A description")

        order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
        group = (
            db.query(OrderFulfillmentGroup)
            .filter(OrderFulfillmentGroup.id == group_id, OrderFulfillmentGroup.order_id == order_id)
            .first()
        )
        if order is None or group is None or str(order.buyer_id) != str(user_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
        settlement = settlement_service.for_group(db, group.id, lock=True)
        if settlement is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Only paid items from independent sellers can be disputed here; "
                "use the order dispute form for LEL's own items",
            )
        open_dispute = (
            db.query(Dispute.id)
            .filter(Dispute.group_id == group.id, Dispute.status.in_(OPEN_STATUSES))
            .first()
        )
        if open_dispute:
            raise HTTPException(status.HTTP_409_CONFLICT, "A dispute for this seller's items is already open")
        if group.status == "cancelled" or settlement.status == "reversed":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "These items were cancelled or refunded")
        if settlement.status == "available":
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "The dispute window for these items has closed; contact support instead",
            )
        disputed = self._disputed_items(group, settlement, db, items)

        seller = db.query(StoreProfile).filter(StoreProfile.id == group.seller_id).first()
        now = _now()
        dispute = Dispute(
            user_id=user_id,
            order_id=order.id,
            group_id=group.id,
            seller_id=group.seller_id,
            title=f"{REASON_LABELS[reason_code]} — {seller.business_name if seller else 'seller'}"[:255],
            reason=details,
            reason_code=reason_code,
            requested_outcome=requested_outcome,
            items=disputed,
            status="awaiting_seller",
            seller_response_due_at=now + timedelta(days=SELLER_RESPONSE_DAYS),
        )
        db.add(dispute)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "A dispute for this seller's items is already open")
        settlement_service.hold_for_dispute(db, settlement, dispute)
        self._event(db, dispute, "Customer opened the dispute. The seller has 3 days to respond.")
        db.commit()
        db.refresh(dispute)

        self._notify_seller(
            db, dispute, "New dispute",
            f"A customer opened a dispute ({REASON_LABELS[reason_code].lower()}) on order "
            f"#{str(order.id)[:8].upper()}. Please respond within {SELLER_RESPONSE_DAYS} days.",
            event="opened",
        )
        self._notify_customer(
            db, dispute, "Dispute opened",
            f"Your dispute #{_ref(dispute)} was sent to the seller. They have {SELLER_RESPONSE_DAYS} days to respond.",
            event="opened",
        )
        self._notify_admins(db, dispute, "New seller dispute", f"Dispute #{_ref(dispute)} was opened.")
        return dispute

    # ------------------------------------------------------------- case file
    def add_message(self, db: Session, dispute: Dispute, *, role: str, user_id, body: str,
                    internal: bool = False) -> DisputeMessage:
        """``dispute`` must be locked by the caller."""
        self._require_open(dispute)
        body = _text(body, "A message")
        if internal and role != "admin":
            internal = False
        message = DisputeMessage(
            dispute_id=dispute.id, author_user_id=user_id, author_role=role,
            kind="message", body=body, internal=internal,
        )
        db.add(message)
        responded = False
        if role == "seller":
            if dispute.seller_responded_at is None:
                dispute.seller_responded_at = _now()
            if dispute.status == "awaiting_seller":
                dispute.status = "under_review"
                responded = True
                self._event(db, dispute, "The seller responded. LEL is reviewing the dispute.")
        db.commit()
        db.refresh(message)
        if internal:
            return message
        if role == "seller":
            self._notify_customer(db, dispute, "Seller replied", f"The seller replied on dispute #{_ref(dispute)}.")
            if responded:
                self._notify_admins(db, dispute, "Dispute ready for review",
                                    f"The seller responded on dispute #{_ref(dispute)}.")
        elif role == "customer":
            self._notify_seller(db, dispute, "Customer replied", f"The customer replied on dispute #{_ref(dispute)}.")
        elif role == "admin":
            self._notify_customer(db, dispute, "Update from LEL", f"LEL added a note on dispute #{_ref(dispute)}.")
            self._notify_seller(db, dispute, "Update from LEL", f"LEL added a note on dispute #{_ref(dispute)}.")
        return message

    def add_evidence(self, db: Session, dispute: Dispute, *, role: str, user_id,
                     upload: UploadFile) -> CaseEvidence:
        """``dispute`` must be locked by the caller (serialises the file limit)."""
        self._require_open(dispute)
        count = (
            db.query(func.count(CaseEvidence.id))
            .filter(CaseEvidence.dispute_id == dispute.id, CaseEvidence.uploader_role == role)
            .scalar()
        )
        limit = int(settings.CASE_MAX_FILES_PER_PARTY)
        if count >= limit:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"You can attach up to {limit} files")
        meta = case_storage.save_upload(f"disputes/{dispute.id}", upload)
        evidence = CaseEvidence(dispute_id=dispute.id, uploaded_by_user_id=user_id, uploader_role=role, **meta)
        db.add(evidence)
        if role == "seller" and dispute.seller_responded_at is None:
            dispute.seller_responded_at = _now()
        db.commit()
        db.refresh(evidence)
        return evidence

    def evidence(self, db: Session, dispute: Dispute, evidence_id) -> CaseEvidence:
        row = (
            db.query(CaseEvidence)
            .filter(CaseEvidence.id == evidence_id, CaseEvidence.dispute_id == dispute.id)
            .first()
        )
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
        return row

    # ------------------------------------------------------------- seller
    def accept_refund(self, db: Session, dispute: Dispute, seller: StoreProfile, *, full: bool,
                      lines: Optional[List[Tuple[str, int]]], include_delivery: bool) -> OrderGroupRefund:
        """The seller agrees to refund; LEL still approves it before money moves."""
        self._require_open(dispute)
        if self._pending_refund(db, dispute) is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "A refund offer is already waiting for LEL approval")
        if not full and not lines:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose the items to refund")
        group = db.query(OrderFulfillmentGroup).filter(OrderFulfillmentGroup.id == dispute.group_id).first()
        if group is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
        refund = group_refund_service.request(
            db, group,
            reason=f"Seller accepted dispute #{_ref(dispute)}",
            role="seller", user_id=seller.user_id,
            lines=None if full else lines, include_delivery=include_delivery,
        )
        dispute.refund_id = refund.id
        if dispute.seller_responded_at is None:
            dispute.seller_responded_at = _now()
        dispute.status = "under_review"
        self._event(
            db, dispute,
            f"The seller offered a {'full' if full else 'partial'} refund of ₦{money(refund.amount):,.2f}. "
            "LEL will approve it before it is sent.",
        )
        db.commit()
        db.refresh(refund)
        self._notify_customer(
            db, dispute, "Refund offered",
            f"The seller offered ₦{money(refund.amount):,.2f} on dispute #{_ref(dispute)}. LEL will confirm it.",
        )
        self._notify_admins(db, dispute, "Refund awaiting approval",
                            f"The seller accepted a refund on dispute #{_ref(dispute)}.")
        return refund

    # ------------------------------------------------------------- customer
    def withdraw(self, db: Session, dispute: Dispute, user_id) -> Dispute:
        self._require_open(dispute)
        pending = self._pending_refund(db, dispute)
        if pending is not None:
            pending.status = "rejected"
            pending.failure_reason = "The customer withdrew the dispute"
            pending.decided_at = _now()
        now = _now()
        dispute.status = "closed"
        dispute.outcome = "withdrawn"
        dispute.resolution_reason = "Withdrawn by the customer"
        dispute.resolved_at = now
        db.flush()
        self._resume(db, dispute)
        self._event(db, dispute, "The customer withdrew the dispute.")
        db.commit()
        self._notify_seller(db, dispute, "Dispute withdrawn",
                            f"The customer withdrew dispute #{_ref(dispute)}.")
        return dispute

    # ------------------------------------------------------------- admin
    def _resume(self, db: Session, dispute: Dispute) -> None:
        settlement = settlement_service.for_group(db, dispute.group_id, lock=True)
        if settlement is not None:
            settlement_service.resume_after_dispute(db, settlement, dispute)

    def _close_resolved(self, dispute: Dispute, *, outcome: str, reason: str, admin_id) -> None:
        dispute.status = "resolved"
        dispute.outcome = outcome
        dispute.resolution_reason = reason
        dispute.resolution_notes = reason
        dispute.resolved_by_user_id = admin_id
        dispute.resolved_at = _now()

    def resolve(
        self,
        db: Session,
        dispute: Dispute,
        admin_id,
        *,
        outcome: str,
        reason: str,
        lines: Optional[List[Tuple[str, int]]] = None,
        amount: Optional[Decimal] = None,
        include_delivery: bool = False,
    ) -> Tuple[Dispute, Optional[OrderGroupRefund]]:
        """``dispute`` must be locked by the caller."""
        self._require_open(dispute)
        if outcome not in OUTCOMES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose a valid outcome")
        reason = _text(reason, "A reason")
        pending = self._pending_refund(db, dispute)

        if outcome == "seller_offer":
            if pending is None:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "There is no seller refund offer to approve")
            # Resolution happens in on_refund_completed when the refund is sent.
            dispute.resolution_reason = reason
            db.flush()
            refund = group_refund_service.approve(db, pending.id, admin_id)
            return self._after_refund(db, dispute, refund)

        if pending is not None:
            pending.status = "rejected"
            pending.failure_reason = "Replaced by LEL's decision on the dispute"
            pending.decided_by_user_id = admin_id
            pending.decided_at = _now()

        if outcome == "rejected":
            self._close_resolved(dispute, outcome="rejected", reason=reason, admin_id=admin_id)
            db.flush()
            self._resume(db, dispute)
            self._event(db, dispute, f"LEL rejected the claim: {reason}")
            db.commit()
            self.notify_resolved(db, dispute)
            return dispute, None

        if outcome == "partial_refund" and not lines and amount is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose the items or an amount to refund")
        if lines and amount is not None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Refund either chosen items or an amount, not both")
        group = db.query(OrderFulfillmentGroup).filter(OrderFulfillmentGroup.id == dispute.group_id).first()
        if group is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
        refund = group_refund_service.request(
            db, group, reason=f"Dispute #{_ref(dispute)}: {reason}", role="admin", user_id=admin_id,
            lines=None if outcome == "full_refund" else lines,
            amount=None if outcome == "full_refund" else amount,
            include_delivery=include_delivery,
        )
        dispute.refund_id = refund.id
        dispute.resolution_reason = reason
        db.flush()
        refund = group_refund_service.approve(db, refund.id, admin_id)
        return self._after_refund(db, dispute, refund)

    def _after_refund(self, db: Session, dispute: Dispute, refund: OrderGroupRefund):
        db.refresh(dispute)
        if refund.status != "completed":
            self._event(
                db, dispute, f"Refund could not be sent: {refund.failure_reason or 'provider error'}",
                internal=True,
            )
            db.commit()
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                "The refund could not be sent; the dispute stays open. See the refund for details.",
            )
        return dispute, refund

    def on_refund_completed(self, db: Session, refund: OrderGroupRefund, admin_id) -> Optional[Dispute]:
        """Called by the refund service before it commits a completed refund."""
        dispute = (
            db.query(Dispute)
            .filter(Dispute.refund_id == refund.id, Dispute.status.in_(OPEN_STATUSES))
            .with_for_update()
            .first()
        )
        if dispute is None:
            return None
        settlement = settlement_service.for_group(db, dispute.group_id, lock=True)
        full = settlement is not None and settlement.status == "reversed"
        reason = dispute.resolution_reason or refund.reason
        self._close_resolved(dispute, outcome="full_refund" if full else "partial_refund",
                             reason=reason, admin_id=admin_id)
        db.flush()
        if settlement is not None:
            settlement_service.resume_after_dispute(db, settlement, dispute)
        self._event(db, dispute, f"Refund of ₦{money(refund.amount):,.2f} sent to the customer. {reason}")
        return dispute

    def on_refund_rejected(self, db: Session, refund: OrderGroupRefund) -> None:
        dispute = (
            db.query(Dispute)
            .filter(Dispute.refund_id == refund.id, Dispute.status.in_(OPEN_STATUSES))
            .first()
        )
        if dispute is not None:
            self._event(db, dispute, "LEL declined the seller's refund offer; the dispute is still under review.")

    # ------------------------------------------------------------- deadlines
    def process_deadlines(self, db: Session, now: Optional[datetime] = None) -> Dict[str, int]:
        """Remind sellers a day before the deadline; escalate when it passes."""
        now = now or _now()
        counts = {"reminded": 0, "escalated": 0}
        overdue = (
            db.query(Dispute)
            .filter(Dispute.status == "awaiting_seller", Dispute.seller_response_due_at <= now)
            .with_for_update(skip_locked=True)
            .all()
        )
        escalated = []
        for dispute in overdue:
            dispute.status = "under_review"
            dispute.escalated_at = now
            self._event(db, dispute, "The seller did not respond in time. LEL is reviewing the dispute.")
            escalated.append(dispute)
        db.commit()
        for dispute in escalated:
            counts["escalated"] += 1
            self._notify_seller(db, dispute, "Dispute sent to LEL",
                                f"You did not respond to dispute #{_ref(dispute)} in time; LEL will decide it.",
                                event="escalated")
            self._notify_customer(db, dispute, "Dispute under review",
                                  f"LEL is now reviewing dispute #{_ref(dispute)}.", event="escalated")
            self._notify_admins(db, dispute, "Dispute escalated",
                                f"The seller did not respond to dispute #{_ref(dispute)}.")

        due_soon = (
            db.query(Dispute)
            .filter(
                Dispute.status == "awaiting_seller",
                Dispute.seller_reminded_at.is_(None),
                Dispute.seller_response_due_at <= now + REMINDER_BEFORE,
                Dispute.seller_response_due_at > now,
            )
            .with_for_update(skip_locked=True)
            .all()
        )
        for dispute in due_soon:
            dispute.seller_reminded_at = now
        db.commit()
        for dispute in due_soon:
            counts["reminded"] += 1
            self._notify_seller(db, dispute, "Dispute deadline tomorrow",
                                f"Please respond to dispute #{_ref(dispute)} within 24 hours.", event="deadline")
        return counts

    # ------------------------------------------------------------- stats
    def seller_stats(self, db: Session, seller_id) -> Dict:
        orders = (
            db.query(func.count(SellerSettlement.id)).filter(SellerSettlement.seller_id == seller_id).scalar()
        ) or 0
        rows = dict(
            db.query(Dispute.outcome, func.count(Dispute.id))
            .filter(Dispute.seller_id == seller_id)
            .group_by(Dispute.outcome)
            .all()
        )
        total = sum(rows.values())
        open_count = (
            db.query(func.count(Dispute.id))
            .filter(Dispute.seller_id == seller_id, Dispute.status.in_(OPEN_STATUSES))
            .scalar()
        ) or 0
        return {
            "seller_id": seller_id,
            "paid_orders": orders,
            "disputes": total,
            "open": open_count,
            "refunded": rows.get("full_refund", 0) + rows.get("partial_refund", 0),
            "rejected": rows.get("rejected", 0),
            "withdrawn": rows.get("withdrawn", 0),
            "dispute_rate_percent": round(total * 100 / orders, 2) if orders else 0.0,
        }

    # ------------------------------------------------------------- notify
    def _send(self, db: Session, user_id, title: str, message: str, dispute: Dispute, event: str) -> None:
        # Phase 12: dispute notices use the Disputes preference group; deadlines
        # and outcomes (opened, reminders, escalation, resolution) are always on.
        critical = event in ("opened", "deadline", "escalated", "resolved")
        from core.notifications_service import create_notification

        if user_id is None:
            return
        try:
            create_notification(db, {
                "user_id": str(user_id),
                "type": "system_announcement",
                "title": title,
                "message": message,
                "priority": "high",
                "channels": ["in_app", "email"],
                "preference_group": "dispute_updates",
                "critical": critical,
                "data": {
                    "dispute_id": str(dispute.id),
                    "dispute_event": event,
                    "order_id": str(dispute.order_id) if dispute.order_id else None,
                    "group_id": str(dispute.group_id) if dispute.group_id else None,
                },
            })
        except Exception:
            logger.exception("Non-fatal: dispute notification failed")
            db.rollback()

    def _notify_customer(self, db, dispute, title, message, event="updated"):
        self._send(db, dispute.user_id, title, message, dispute, event)

    def _notify_seller(self, db, dispute, title, message, event="updated"):
        seller = db.query(StoreProfile).filter(StoreProfile.id == dispute.seller_id).first()
        self._send(db, seller.user_id if seller else None, title, message, dispute, event)

    def _notify_admins(self, db, dispute, title, message):
        from core.system_settings_service import system_settings_service

        try:
            system_settings_service.notify_admins(
                db=db, event_key="dispute", title=title, message=message,
                data={"dispute_id": str(dispute.id), "seller_id": str(dispute.seller_id)},
                priority="high",
            )
        except Exception:
            logger.exception("Non-fatal: admin dispute notification failed")
            db.rollback()

    def notify_resolved(self, db: Session, dispute: Dispute) -> None:
        text = {
            "rejected": "LEL reviewed it and did not approve a refund",
            "full_refund": "a full refund was sent",
            "partial_refund": "a partial refund was sent",
        }.get(dispute.outcome, "it was resolved")
        message = f"Dispute #{_ref(dispute)}: {text}. Reason: {dispute.resolution_reason}"
        self._notify_customer(db, dispute, "Dispute resolved", message, event="resolved")
        self._notify_seller(db, dispute, "Dispute resolved", message, event="resolved")


seller_dispute_service = SellerDisputeService()
