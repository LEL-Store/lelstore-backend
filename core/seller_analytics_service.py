"""Phase 11: seller analytics and dashboard (decided 2026-12-18).

- A sale counts when the order is fully paid: it is the Phase 8 commission
  snapshot, dated when it was taken. Unpaid orders and LEL's own items never
  count, and each seller only sees their own groups.
- Amounts come from the snapshots and completed Phase 9 group refunds, never
  recomputed, so they match the seller's ledger.
- Refunds and cancellations are dated when they happen; past periods are
  never rewritten.
- Days follow Lagos time. Ranges: 7/30/90-day presets or a custom range of
  up to 366 days, grouped by day, week (Monday start) or month, compared with
  the previous period of the same length.
- Product views are counted per product detail page open; conversion is not
  tracked and no conversion metric is returned.
- Low stock: 1–9 units; out of stock: 0 (same cut-off as the admin list).
- Computed on request; no summary tables.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from core.model import (
    AuditLog,
    Car,
    Dispute,
    OrderCommissionSnapshot,
    OrderCommissionSnapshotLine,
    OrderFulfillmentGroup,
    OrderFulfillmentEvent,
    OrderGroupRefund,
    Product,
    Property,
    Review,
    SellerPayout,
    SellerSettlement,
    StoreProfile,
)
from core.payment_validation import money
from core.seller_ledger import finance_settings, ledger_service

LAGOS = ZoneInfo("Africa/Lagos")
ZERO = Decimal("0.00")
PRESETS = {"7d": 7, "30d": 30, "90d": 90}
GRANULARITIES = ("day", "week", "month")
MAX_RANGE_DAYS = 366
LOW_STOCK_BELOW = 10
TOP_N = 10
ACTIVITY_N = 10


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    """Naive timestamps in this database are UTC (server default)."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _lagos_date(value: datetime) -> date:
    return _utc(value).astimezone(LAGOS).date()


def _bounds(start: date, end: date) -> Tuple[datetime, datetime]:
    """UTC instants covering Lagos days ``start``..``end`` inclusive."""
    lo = datetime.combine(start, time.min, LAGOS).astimezone(timezone.utc)
    hi = datetime.combine(end + timedelta(days=1), time.min, LAGOS).astimezone(timezone.utc)
    return lo, hi


def _naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _period_start(day: date, granularity: str) -> date:
    if granularity == "week":
        return day - timedelta(days=day.weekday())
    if granularity == "month":
        return day.replace(day=1)
    return day


def _periods(start: date, end: date, granularity: str) -> List[date]:
    out, seen = [], set()
    day = start
    while day <= end:
        key = _period_start(day, granularity)
        if key not in seen:
            seen.add(key)
            out.append(key)
        day += timedelta(days=1)
    return out


def today_lagos() -> date:
    return datetime.now(LAGOS).date()


def resolve_range(preset: Optional[str], start: Optional[date], end: Optional[date]) -> Tuple[date, date]:
    if start or end:
        if not (start and end):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Give both a start and an end date")
        if end < start:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The end date is before the start date")
        if (end - start).days + 1 > MAX_RANGE_DAYS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"The range can be at most {MAX_RANGE_DAYS} days")
        return start, end
    days = PRESETS.get(preset or "30d")
    if days is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose 7d, 30d or 90d, or give dates")
    end = today_lagos()
    return end - timedelta(days=days - 1), end


class SellerAnalyticsService:
    # ---------------------------------------------------------------- raw rows
    def _sales(self, db: Session, seller_id, lo: datetime, hi: datetime) -> List[OrderCommissionSnapshot]:
        return (
            db.query(OrderCommissionSnapshot)
            .filter(
                OrderCommissionSnapshot.seller_id == seller_id,
                OrderCommissionSnapshot.created_at >= lo,
                OrderCommissionSnapshot.created_at < hi,
            )
            .all()
        )

    def _refunds(self, db: Session, seller_id, lo: datetime, hi: datetime) -> List[OrderGroupRefund]:
        return (
            db.query(OrderGroupRefund)
            .filter(
                OrderGroupRefund.seller_id == seller_id,
                OrderGroupRefund.status == "completed",
                OrderGroupRefund.decided_at >= lo,
                OrderGroupRefund.decided_at < hi,
            )
            .all()
        )

    @staticmethod
    def _refund_commission(refund: OrderGroupRefund) -> Decimal:
        return money(sum((Decimal(str(l.get("commission", 0))) for l in refund.lines or []), ZERO))

    def _empty(self) -> Dict[str, Decimal]:
        return {k: ZERO for k in ("gross_sales", "commission", "delivery_fees", "refunds", "commission_returned")}

    @staticmethod
    def _finish(row: Dict[str, Decimal]) -> Dict:
        out = {k: money(v) for k, v in row.items()}
        out["net"] = money(
            out["gross_sales"] - out["commission"] + out["delivery_fees"] - out["refunds"] + out["commission_returned"]
        )
        return out

    def _counts(self, db: Session, seller_id, lo: datetime, hi: datetime, sales, refunds) -> Dict[str, int]:
        paid_groups = (
            db.query(OrderCommissionSnapshot.group_id).filter(OrderCommissionSnapshot.seller_id == seller_id)
        )

        def events(state: str) -> int:
            return (
                db.query(func.count(func.distinct(OrderFulfillmentEvent.group_id)))
                .filter(
                    OrderFulfillmentEvent.group_id.in_(paid_groups),
                    OrderFulfillmentEvent.status == state,
                    OrderFulfillmentEvent.created_at >= _naive(lo),
                    OrderFulfillmentEvent.created_at < _naive(hi),
                )
                .scalar()
            ) or 0

        refunded = {r.group_id for r in refunds if r.group_id}
        fully = 0
        if refunded:
            fully = (
                db.query(func.count(SellerSettlement.id))
                .filter(SellerSettlement.group_id.in_(refunded), SellerSettlement.status == "reversed")
                .scalar()
            ) or 0
        return {
            "paid": len(sales),
            "delivered": events("delivered"),
            "cancelled": events("cancelled"),
            "refunded": len(refunded),
            "fully_refunded": fully,
            "partly_refunded": len(refunded) - fully,
        }

    def _totals(self, db: Session, seller_id, start: date, end: date) -> Dict:
        lo, hi = _bounds(start, end)
        sales = self._sales(db, seller_id, lo, hi)
        refunds = self._refunds(db, seller_id, lo, hi)
        row = self._empty()
        for s in sales:
            row["gross_sales"] += money(s.base_amount)
            row["commission"] += money(s.commission_amount)
            row["delivery_fees"] += money(s.delivery_fee)
        for r in refunds:
            row["refunds"] += money(r.items_amount) + money(r.delivery_fee_amount)
            row["commission_returned"] += self._refund_commission(r)
        return {**self._finish(row), "orders": self._counts(db, seller_id, lo, hi, sales, refunds)}

    def _lifetime_totals(self, db: Session, seller_id) -> Dict:
        """All-time paid sales, refunds and net earnings for the dashboard."""
        sales = (
            db.query(OrderCommissionSnapshot)
            .filter(OrderCommissionSnapshot.seller_id == seller_id)
            .all()
        )
        refunds = (
            db.query(OrderGroupRefund)
            .filter(
                OrderGroupRefund.seller_id == seller_id,
                OrderGroupRefund.status == "completed",
            )
            .all()
        )
        row = self._empty()
        for s in sales:
            row["gross_sales"] += money(s.base_amount)
            row["commission"] += money(s.commission_amount)
            row["delivery_fees"] += money(s.delivery_fee)
        for r in refunds:
            row["refunds"] += money(r.items_amount) + money(r.delivery_fee_amount)
            row["commission_returned"] += self._refund_commission(r)
        finished = self._finish(row)
        return {
            "gross_sales": finished["gross_sales"],
            "net": finished["net"],
            "paid_orders": len(sales),
        }

    def _total_views(self, db: Session, seller_id) -> int:
        return int(
            db.query(func.coalesce(func.sum(Product.views_count), 0))
            .filter(Product.seller_id == seller_id)
            .scalar()
            or 0
        )

    def _listing_performance(
        self, db: Session, seller_id, lo: datetime, hi: datetime, limit: int = 10
    ) -> List[Dict]:
        units_expr = func.coalesce(func.sum(OrderCommissionSnapshotLine.quantity), 0)
        unit_rows = (
            db.query(OrderCommissionSnapshotLine.product_id, units_expr)
            .join(
                OrderCommissionSnapshot,
                OrderCommissionSnapshot.id == OrderCommissionSnapshotLine.snapshot_id,
            )
            .filter(
                OrderCommissionSnapshot.seller_id == seller_id,
                OrderCommissionSnapshot.created_at >= lo,
                OrderCommissionSnapshot.created_at < hi,
                OrderCommissionSnapshotLine.product_id.isnot(None),
            )
            .group_by(OrderCommissionSnapshotLine.product_id)
            .all()
        )
        units = {pid: int(count or 0) for pid, count in unit_rows}
        rows = (
            db.query(Product.id, Product.name, Product.views_count)
            .filter(Product.seller_id == seller_id)
            .all()
        )
        performance = [
            {
                "product_id": pid,
                "name": name or "Deleted product",
                "views": int(views or 0),
                "units_sold": units.get(pid, 0),
            }
            for pid, name, views in rows
        ]
        # Listings that sold in the range come first, then the most viewed.
        performance.sort(
            key=lambda item: (
                -item["units_sold"],
                -item["views"],
                item["name"].lower(),
            )
        )
        return performance[:limit] if limit else performance

    # ---------------------------------------------------------------- analytics
    def analytics(self, db: Session, seller_id, *, preset: Optional[str] = None, start: Optional[date] = None,
                  end: Optional[date] = None, granularity: str = "day") -> Dict:
        if granularity not in GRANULARITIES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Granularity must be day, week or month")
        start, end = resolve_range(preset, start, end)
        lo, hi = _bounds(start, end)
        sales = self._sales(db, seller_id, lo, hi)
        refunds = self._refunds(db, seller_id, lo, hi)

        buckets = {p: self._empty() for p in _periods(start, end, granularity)}
        for s in sales:
            row = buckets[_period_start(_lagos_date(s.created_at), granularity)]
            row["gross_sales"] += money(s.base_amount)
            row["commission"] += money(s.commission_amount)
            row["delivery_fees"] += money(s.delivery_fee)
        for r in refunds:
            row = buckets[_period_start(_lagos_date(r.decided_at), granularity)]
            row["refunds"] += money(r.items_amount) + money(r.delivery_fee_amount)
            row["commission_returned"] += self._refund_commission(r)

        totals = self._totals(db, seller_id, start, end)
        length = (end - start).days + 1
        prev_end = start - timedelta(days=1)
        previous = self._totals(db, seller_id, prev_end - timedelta(days=length - 1), prev_end)

        def change(now: Decimal, before: Decimal) -> Optional[float]:
            if before == 0:
                return None
            return round(float((now - before) * 100 / abs(before)), 1)

        return {
            "start": start,
            "end": end,
            "granularity": granularity,
            "timezone": "Africa/Lagos",
            "series": [{"period": p, **self._finish(v)} for p, v in buckets.items()],
            "totals": totals,
            "previous": {"start": prev_end - timedelta(days=length - 1), "end": prev_end, **previous},
            "change_percent": {
                "gross_sales": change(totals["gross_sales"], previous["gross_sales"]),
                "net": change(totals["net"], previous["net"]),
                "paid_orders": change(Decimal(totals["orders"]["paid"]), Decimal(previous["orders"]["paid"])),
            },
            "top_by_revenue": self._top(db, seller_id, lo, hi, "revenue"),
            "top_by_units": self._top(db, seller_id, lo, hi, "units"),
            "listing_performance": self._listing_performance(db, seller_id, lo, hi),
            "total_views": self._total_views(db, seller_id),
            "stock": self.stock(db, seller_id),
            "excluded": [
                "Unpaid orders",
                "LEL's own items",
                "Refunds and cancellations are counted on the day they happen",
                "Product views count product detail page opens; conversion is not tracked",
            ],
        }

    def _top(self, db: Session, seller_id, lo: datetime, hi: datetime, by: str) -> List[Dict]:
        units = func.sum(OrderCommissionSnapshotLine.quantity)
        revenue = func.sum(OrderCommissionSnapshotLine.line_base)
        rows = (
            db.query(OrderCommissionSnapshotLine.product_id, units, revenue)
            .join(OrderCommissionSnapshot, OrderCommissionSnapshot.id == OrderCommissionSnapshotLine.snapshot_id)
            .filter(
                OrderCommissionSnapshot.seller_id == seller_id,
                OrderCommissionSnapshot.created_at >= lo,
                OrderCommissionSnapshot.created_at < hi,
                OrderCommissionSnapshotLine.product_id.isnot(None),
            )
            .group_by(OrderCommissionSnapshotLine.product_id)
            .order_by((revenue if by == "revenue" else units).desc(), OrderCommissionSnapshotLine.product_id)
            .limit(TOP_N)
            .all()
        )
        ids = [r[0] for r in rows]
        product_rows = (
            db.query(Product.id, Product.name, Product.views_count)
            .filter(Product.id.in_(ids))
            .all()
        ) if ids else []
        names = {pid: name for pid, name, _ in product_rows}
        views = {pid: int(count or 0) for pid, _, count in product_rows}
        ratings = {
            pid: (avg, n)
            for pid, avg, n in db.query(Review.product_id, func.avg(Review.rating), func.count(Review.id))
            .filter(Review.product_id.in_(ids)).group_by(Review.product_id).all()
        } if ids else {}
        return [
            {
                "product_id": pid,
                "name": names.get(pid) or "Deleted product",
                "views": views.get(pid, 0),
                "units": int(u or 0),
                "revenue": money(rev or 0),
                "average_rating": round(float(ratings[pid][0]), 2) if pid in ratings else None,
                "reviews": int(ratings[pid][1]) if pid in ratings else 0,
            }
            for pid, u, rev in rows
        ]

    def stock(self, db: Session, seller_id) -> Dict:
        base = db.query(Product).filter(Product.seller_id == seller_id, Product.status != "inactive")
        low = (
            base.filter(Product.stock_quantity > 0, Product.stock_quantity < LOW_STOCK_BELOW)
            .order_by(Product.stock_quantity, Product.name).limit(50).all()
        )
        out = (
            base.filter(or_(Product.stock_quantity <= 0, Product.stock_quantity.is_(None),
                            Product.status == "out_of_stock"))
            .order_by(Product.name).limit(50).all()
        )
        item = lambda p: {"product_id": p.id, "name": p.name, "stock_quantity": int(p.stock_quantity or 0)}
        return {"low_stock": [item(p) for p in low], "out_of_stock": [item(p) for p in out]}

    # ---------------------------------------------------------------- dashboard
    def dashboard(self, db: Session, seller: StoreProfile) -> Dict:
        seller_id = seller.id
        today = today_lagos()
        sales = {
            "today": self._totals(db, seller_id, today, today),
            "last_7_days": self._totals(db, seller_id, today - timedelta(days=6), today),
            "last_30_days": self._totals(db, seller_id, today - timedelta(days=29), today),
        }
        sales = {k: {"gross_sales": v["gross_sales"], "net": v["net"], "paid_orders": v["orders"]["paid"]}
                 for k, v in sales.items()}
        sales["lifetime"] = self._lifetime_totals(db, seller_id)

        listings = {
            "products": db.query(func.count(Product.id)).filter(
                Product.seller_id == seller_id, Product.status == "active").scalar() or 0,
            "cars": db.query(func.count(Car.id)).filter(
                Car.seller_id == seller_id, Car.status == "available").scalar() or 0,
            "properties": db.query(func.count(Property.id)).filter(
                Property.seller_id == seller_id, Property.status == "available").scalar() or 0,
        }
        listings["total"] = sum(listings.values())

        waiting = (
            db.query(OrderFulfillmentGroup, OrderCommissionSnapshot.created_at)
            .join(OrderCommissionSnapshot, OrderCommissionSnapshot.group_id == OrderFulfillmentGroup.id)
            .filter(OrderFulfillmentGroup.seller_id == seller_id,
                    OrderFulfillmentGroup.status.in_(("paid", "processing")))
            .order_by(OrderCommissionSnapshot.created_at)
            .all()
        )
        now = datetime.now(timezone.utc)
        oldest = waiting[0][1] if waiting else None
        to_accept = [g for g, _ in waiting if g.status == "paid"]
        to_ship = [g for g, _ in waiting if g.status == "processing"]

        balances = ledger_service.balances(db, seller_id)
        _, min_payout = finance_settings(db)

        disputes = (
            db.query(Dispute)
            .filter(Dispute.seller_id == seller_id, Dispute.status == "awaiting_seller")
            .order_by(Dispute.seller_response_due_at)
            .all()
        )
        failed_payouts = (
            db.query(SellerPayout)
            .filter(SellerPayout.seller_id == seller_id, SellerPayout.status == "failed",
                    SellerPayout.updated_at >= now - timedelta(days=30))
            .order_by(SellerPayout.updated_at.desc())
            .all()
        )
        stock = self.stock(db, seller_id)
        hidden = self._hidden_listings(db, seller_id)

        attention = []
        if to_accept:
            attention.append({"type": "orders_to_accept", "count": len(to_accept),
                              "message": f"{len(to_accept)} order(s) waiting to be accepted"})
        if to_ship:
            attention.append({"type": "orders_to_ship", "count": len(to_ship),
                              "message": f"{len(to_ship)} order(s) waiting to be shipped"})
        for d in disputes:
            attention.append({"type": "dispute_response", "count": 1, "id": d.id, "due_at": d.seller_response_due_at,
                              "message": f"Respond to dispute #{str(d.id)[:8].upper()}"})
        if failed_payouts:
            attention.append({"type": "payout_failed", "count": len(failed_payouts),
                              "id": failed_payouts[0].id, "message": "A payout failed; the money is back in your balance"})
        if stock["out_of_stock"]:
            attention.append({"type": "out_of_stock", "count": len(stock["out_of_stock"]),
                              "message": f"{len(stock['out_of_stock'])} product(s) out of stock"})
        if stock["low_stock"]:
            attention.append({"type": "low_stock", "count": len(stock["low_stock"]),
                              "message": f"{len(stock['low_stock'])} product(s) running low"})
        if hidden:
            attention.append({"type": "listing_hidden", "count": len(hidden),
                              "message": f"{len(hidden)} listing(s) hidden by LEL"})
        if seller.kyc_status == "rejected" or seller.account_status == "rejected":
            attention.append({"type": "kyc_changes", "count": 1,
                              "message": "Your verification needs changes"})

        return {
            "account_status": seller.account_status,
            "kyc_status": seller.kyc_status,
            "active_listings": listings,
            "orders_waiting": {
                "count": len(waiting),
                "to_accept": len(to_accept),
                "to_ship": len(to_ship),
                "oldest_paid_at": oldest,
                "oldest_age_hours": round((now - _utc(oldest)).total_seconds() / 3600, 1) if oldest else None,
            },
            "sales": sales,
            "product_views": self._total_views(db, seller_id),
            "balance": {
                "pending": balances["pending"],
                "available": balances["available"],
                "held": balances["held"],
                "payout_processing": balances["payout_processing"],
                "min_payout_amount": min_payout,
            },
            "needs_attention": attention,
            "recent_activity": self._activity(db, seller_id),
            "timezone": "Africa/Lagos",
        }

    def _listing_ids(self, db: Session, seller_id) -> Dict:
        return {
            "product": [i for (i,) in db.query(Product.id).filter(Product.seller_id == seller_id).all()],
            "car": [i for (i,) in db.query(Car.id).filter(Car.seller_id == seller_id).all()],
            "property": [i for (i,) in db.query(Property.id).filter(Property.seller_id == seller_id).all()],
        }

    def _moderation_rows(self, db: Session, seller_id, limit: Optional[int] = None):
        ids = [i for group in self._listing_ids(db, seller_id).values() for i in group]
        if not ids:
            return []
        query = (
            db.query(AuditLog)
            .filter(AuditLog.target_id.in_(ids), AuditLog.action.like("%_listing_%"))
            .order_by(AuditLog.timestamp.desc())
        )
        return query.limit(limit).all() if limit else query.all()

    def _hidden_listings(self, db: Session, seller_id) -> List:
        latest: Dict = {}
        for row in self._moderation_rows(db, seller_id):
            latest.setdefault(row.target_id, row)
        return [r.target_id for r in latest.values() if r.action.endswith("_listing_disable")]

    def _activity(self, db: Session, seller_id) -> List[Dict]:
        events: List[Dict] = []
        for s in (
            db.query(OrderCommissionSnapshot).filter(OrderCommissionSnapshot.seller_id == seller_id)
            .order_by(OrderCommissionSnapshot.created_at.desc()).limit(ACTIVITY_N).all()
        ):
            events.append({"type": "order_paid", "at": _utc(s.created_at), "order_id": s.order_id,
                           "group_id": s.group_id,
                           "message": f"New paid order #{str(s.order_id)[:8].upper()} (₦{money(s.base_amount):,.2f})"})
        for e, order_id, group_id in (
            db.query(OrderFulfillmentEvent, OrderFulfillmentGroup.order_id, OrderFulfillmentGroup.id)
            .join(OrderFulfillmentGroup, OrderFulfillmentGroup.id == OrderFulfillmentEvent.group_id)
            .filter(OrderFulfillmentGroup.seller_id == seller_id,
                    OrderFulfillmentEvent.status.in_(("delivered", "cancelled")))
            .order_by(OrderFulfillmentEvent.created_at.desc()).limit(ACTIVITY_N).all()
        ):
            events.append({"type": f"order_{e.status}", "at": _utc(e.created_at), "order_id": order_id,
                           "group_id": group_id,
                           "message": f"Order #{str(order_id)[:8].upper()} {e.status}"})
        for p in (
            db.query(SellerPayout).filter(SellerPayout.seller_id == seller_id,
                                          SellerPayout.status.in_(("paid", "failed", "rejected")))
            .order_by(SellerPayout.updated_at.desc()).limit(ACTIVITY_N).all()
        ):
            events.append({"type": f"payout_{p.status}", "at": _utc(p.completed_at or p.updated_at),
                           "payout_id": p.id, "message": f"Payout of ₦{money(p.amount):,.2f} {p.status}"})
        for d in (
            db.query(Dispute).filter(Dispute.seller_id == seller_id)
            .order_by(Dispute.created_at.desc()).limit(ACTIVITY_N).all()
        ):
            events.append({"type": "dispute_opened", "at": _utc(d.created_at), "dispute_id": d.id,
                           "message": f"Dispute #{str(d.id)[:8].upper()} opened"})
        labels = {
            "disable": "hidden",
            "enable": "re-enabled",
            "remove": "removed",
            "approve": "approved and published",
            "reject": "rejected",
        }
        for a in self._moderation_rows(db, seller_id, ACTIVITY_N):
            asset, _, action = a.action.partition("_listing_")
            events.append({"type": "listing_moderated", "at": _utc(a.timestamp), "listing_id": a.target_id,
                           "message": f"A {asset} listing was {labels.get(action, action)} by LEL"})
        events = [e for e in events if e["at"] is not None]
        events.sort(key=lambda e: e["at"], reverse=True)
        return events[:ACTIVITY_N]


seller_analytics_service = SellerAnalyticsService()
