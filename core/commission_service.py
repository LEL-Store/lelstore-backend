"""Phase 8: platform commission rules and immutable commission snapshots.

Rules decided with the business (2026-12-15):
- Commission is charged on the seller's item subtotal only: the price the
  customer actually paid per unit (sale discounts included) × quantity.
- Delivery fees are excluded; the seller keeps their own delivery fee.
- Zero-price lines earn zero commission.
- Main-store groups never earn commission.
- Each seller group in a mixed cart is calculated on its own.
- per_product: the rate is applied to each line and each line is rounded.
  per_order: the rate is applied once to the group subtotal and rounded; the
  result is spread across lines (for later partial refunds) so the lines add
  up exactly to the group commission.
- The snapshot is taken once, when the order becomes fully paid, with the
  rule in force at that moment. It is never edited; cancellations and refunds
  reverse it through Phase 9 ledger entries.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Iterable, List, Optional, Sequence, Tuple
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from core.model import (
    CommissionRule,
    Order,
    OrderCommissionSnapshot,
    OrderCommissionSnapshotLine,
    OrderFulfillmentGroup,
    OrderItem,
)
from core.payment_validation import KOBO, money

CALCULATION_METHODS = ("per_product", "per_order")
HUNDRED = Decimal("100")
# Small allowance for clock differences between the admin's browser and us.
EFFECTIVE_FROM_GRACE = timedelta(minutes=5)


@dataclass(frozen=True)
class LineInput:
    unit_price: Decimal
    quantity: int
    order_item_id: Optional[UUID] = None
    product_id: Optional[UUID] = None


@dataclass(frozen=True)
class LineResult:
    line: LineInput
    line_base: Decimal
    line_commission: Decimal


@dataclass(frozen=True)
class CommissionResult:
    base_amount: Decimal
    commission_amount: Decimal
    lines: Tuple[LineResult, ...]


def _rate_amount(base: Decimal, rate_percent: Decimal) -> Decimal:
    return money(base * Decimal(rate_percent) / HUNDRED)


def calculate(
    lines: Sequence[LineInput], rate_percent: Decimal, method: str
) -> CommissionResult:
    """The one commission formula; snapshots and the admin preview use it."""
    if method not in CALCULATION_METHODS:
        raise ValueError(f"Unknown calculation method: {method}")
    rate = Decimal(rate_percent)
    bases = [money(money(l.unit_price) * l.quantity) for l in lines]
    base_total = money(sum(bases, Decimal("0.00")))

    if method == "per_product":
        commissions = [_rate_amount(b, rate) for b in bases]
    else:
        total = _rate_amount(base_total, rate)
        commissions = _allocate(total, bases)

    return CommissionResult(
        base_amount=base_total,
        commission_amount=money(sum(commissions, Decimal("0.00"))),
        lines=tuple(
            LineResult(line=l, line_base=b, line_commission=c)
            for l, b, c in zip(lines, bases, commissions)
        ),
    )


def _allocate(total: Decimal, bases: List[Decimal]) -> List[Decimal]:
    """Split ``total`` across lines in proportion to their base, to the kobo,
    so the parts add up exactly (largest remainder method)."""
    base_sum = sum(bases, Decimal("0"))
    if total == 0 or base_sum == 0:
        return [Decimal("0.00") for _ in bases]
    exact = [total * b / base_sum for b in bases]
    parts = [e.quantize(KOBO, rounding=ROUND_DOWN) for e in exact]
    leftover = int(((total - sum(parts, Decimal("0"))) / KOBO).to_integral_value())
    order = sorted(range(len(bases)), key=lambda i: (exact[i] - parts[i], bases[i]), reverse=True)
    for i in order[:leftover]:
        parts[i] += KOBO
    return [money(p) for p in parts]


def _two_places(value) -> bool:
    return value == value.quantize(KOBO)


def validate_rate(rate_percent) -> Decimal:
    rate = Decimal(str(rate_percent))
    if not rate.is_finite() or rate < 0 or rate > 100 or not _two_places(rate):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Rate must be between 0 and 100 with at most two decimal places",
        )
    return rate


def validate_amount(value, label: str) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0 or not _two_places(amount):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{label} must be zero or more with at most two decimal places",
        )
    return amount


class CommissionService:
    # ---------------- rules ----------------

    def current_rule(self, db: Session) -> CommissionRule:
        rule = (
            db.query(CommissionRule)
            .filter(CommissionRule.effective_from <= func.now())
            .order_by(
                CommissionRule.effective_from.desc(), CommissionRule.created_at.desc()
            )
            .first()
        )
        if rule is not None:
            return rule
        # The migration seeds a 0% rule; this covers databases built without
        # it (tests) so payment completion never fails for lack of a rule.
        rule = CommissionRule(
            rate_percent=Decimal("0.00"),
            calculation_method="per_product",
            effective_from=datetime.now(timezone.utc) - timedelta(seconds=1),
            reason="Initial default",
        )
        db.add(rule)
        db.flush()
        return rule

    def scheduled_rules(self, db: Session) -> List[CommissionRule]:
        return (
            db.query(CommissionRule)
            .filter(CommissionRule.effective_from > func.now())
            .order_by(CommissionRule.effective_from.asc(), CommissionRule.created_at.asc())
            .all()
        )

    def history(self, db: Session, *, page: int, limit: int) -> Tuple[List[CommissionRule], int]:
        query = db.query(CommissionRule)
        total = query.count()
        rules = (
            query.order_by(
                CommissionRule.effective_from.desc(), CommissionRule.created_at.desc()
            )
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )
        return rules, total

    def set_rule(
        self,
        db: Session,
        *,
        admin_user_id: str,
        rate_percent: Decimal,
        calculation_method: str,
        reason: str,
        effective_from: Optional[datetime] = None,
    ) -> CommissionRule:
        reason = (reason or "").strip()
        if not reason:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A reason is required")
        if calculation_method not in CALCULATION_METHODS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown calculation method")
        rate = validate_rate(rate_percent)

        now = datetime.now(timezone.utc)
        if effective_from is None:
            effective_from = now
        else:
            if effective_from.tzinfo is None:
                effective_from = effective_from.replace(tzinfo=timezone.utc)
            if effective_from < now - EFFECTIVE_FROM_GRACE:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "Commission changes cannot be backdated; they apply only to future orders",
                )
            effective_from = max(effective_from, now)

        rule = CommissionRule(
            rate_percent=rate,
            calculation_method=calculation_method,
            effective_from=effective_from,
            reason=reason,
            created_by_user_id=admin_user_id,
        )
        db.add(rule)
        db.flush()
        from core.seller_notifications import defer

        # Phase 12: tell sellers in the background once the rule is saved.
        defer(db, _queue_commission_notice, rule.id)
        db.commit()
        db.refresh(rule)
        return rule

    # ---------------- snapshots ----------------

    def snapshot_paid_order(self, db: Session, order: Order) -> List[OrderCommissionSnapshot]:
        """Record commission for each independent seller group of a paid order.

        Idempotent: a group that already has a snapshot is skipped, so webhook
        replays and repeated admin actions never record commission twice.
        """
        groups: Iterable[OrderFulfillmentGroup] = (
            db.query(OrderFulfillmentGroup)
            .filter(OrderFulfillmentGroup.order_id == order.id)
            .all()
        )
        created: List[OrderCommissionSnapshot] = []
        rule: Optional[CommissionRule] = None
        for group in groups:
            seller = group.seller
            if seller is None or seller.is_main_store or group.status == "cancelled":
                continue
            exists = (
                db.query(OrderCommissionSnapshot.id)
                .filter(OrderCommissionSnapshot.group_id == group.id)
                .first()
            )
            if exists:
                continue
            items = (
                db.query(OrderItem)
                .filter(
                    OrderItem.fulfillment_group_id == group.id,
                    OrderItem.status != "cancelled",
                )
                .order_by(OrderItem.id)
                .all()
            )
            if not items:
                continue
            if rule is None:
                rule = self.current_rule(db)

            result = calculate(
                [
                    LineInput(
                        unit_price=Decimal(str(item.price or 0)),
                        quantity=int(item.quantity),
                        order_item_id=item.id,
                        product_id=item.product_id,
                    )
                    for item in items
                ],
                rule.rate_percent,
                rule.calculation_method,
            )
            delivery_fee = money(group.delivery_fee)
            snapshot = OrderCommissionSnapshot(
                order_id=order.id,
                group_id=group.id,
                seller_id=group.seller_id,
                rule_id=rule.id,
                rate_percent=rule.rate_percent,
                calculation_method=rule.calculation_method,
                base_amount=result.base_amount,
                commission_amount=result.commission_amount,
                delivery_fee=delivery_fee,
                seller_net_amount=money(
                    result.base_amount - result.commission_amount + delivery_fee
                ),
            )
            db.add(snapshot)
            db.flush()
            for line in result.lines:
                db.add(
                    OrderCommissionSnapshotLine(
                        snapshot_id=snapshot.id,
                        order_item_id=line.line.order_item_id,
                        product_id=line.line.product_id,
                        quantity=line.line.quantity,
                        unit_price=money(line.line.unit_price),
                        line_base=line.line_base,
                        line_commission=line.line_commission,
                    )
                )
            db.flush()
            created.append(snapshot)
        return created

    def snapshots_for_order(self, db: Session, order_id: UUID) -> List[OrderCommissionSnapshot]:
        return (
            db.query(OrderCommissionSnapshot)
            .filter(OrderCommissionSnapshot.order_id == order_id)
            .order_by(OrderCommissionSnapshot.created_at.asc())
            .all()
        )


commission_service = CommissionService()


def _queue_commission_notice(db, rule_id) -> None:
    from core.tasks import notify_commission_change

    notify_commission_change.delay(str(rule_id))
