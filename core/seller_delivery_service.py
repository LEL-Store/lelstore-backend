"""Seller delivery configuration and fee resolution (phase 5).

This module is intentionally separate from `core/delivery_service.py`:

* the main LEL Store keeps its admin base price, state overrides, activation,
  base-price fallback, free delivery and pickup rules;
* an independent seller is served only in states they explicitly configured
  and left active, at their own price. There is no fallback to main-store
  prices and no main-store free delivery.

`resolve_seller_delivery_fee` returns `None` when the seller does not serve the
destination. Phase 6 checkout turns that into a rejection. It must only be
called for independent sellers; main-store items keep using
`core.delivery_service.resolve_delivery_fee`.
"""

from decimal import Decimal, InvalidOperation
from typing import Iterable, List, Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from core.model import SellerDeliveryState
from core.nigeria_states import NIGERIAN_STATES, normalize_state_name


class SellerDeliveryService:
    def _canonical(self, state_name: str) -> str:
        canonical = normalize_state_name(state_name)
        if not canonical:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Unknown Nigerian state: {state_name!r}. "
                    "Use one of the 36 states or the FCT."
                ),
            )
        return canonical

    def _price(
        self, delivery_price: Optional[Decimal], is_active: bool
    ) -> Optional[Decimal]:
        if delivery_price is None:
            if is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A delivery price is required when a state is active",
                )
            return None
        try:
            price = Decimal(str(delivery_price))
        except (InvalidOperation, TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Delivery price must be a number",
            )
        if price < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Delivery price cannot be negative",
            )
        return price

    def _days(
        self,
        days_min: Optional[int],
        days_max: Optional[int],
    ) -> tuple[Optional[int], Optional[int]]:
        if days_min is None and days_max is None:
            return None, None
        if days_min is None or days_max is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provide both a minimum and maximum estimated delivery time",
            )
        try:
            lo, hi = int(days_min), int(days_max)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Estimated delivery days must be whole numbers",
            )
        if lo < 0 or hi < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Estimated delivery days cannot be negative",
            )
        if hi < lo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Maximum estimated delivery days cannot be less than the minimum",
            )
        return lo, hi

    def list_for_seller(
        self, db: Session, seller_id: UUID
    ) -> List[SellerDeliveryState]:
        return (
            db.query(SellerDeliveryState)
            .filter(SellerDeliveryState.seller_id == seller_id)
            .order_by(SellerDeliveryState.state_name.asc())
            .all()
        )

    def overview(self, db: Session, seller_id: UUID) -> dict:
        """Coverage for every supported state, including unconfigured ones."""
        configured = {
            row.state_name: row for row in self.list_for_seller(db, seller_id)
        }
        items = []
        for state_name in NIGERIAN_STATES:
            row = configured.get(state_name)
            items.append(
                {
                    "state_name": state_name,
                    "delivery_price": row.delivery_price if row else None,
                    "is_active": bool(row.is_active) if row else False,
                    "estimated_days_min": row.estimated_days_min if row else None,
                    "estimated_days_max": row.estimated_days_max if row else None,
                    "configured": row is not None,
                }
            )
        return {
            "states": items,
            "configured_count": sum(1 for item in items if item["configured"]),
            "active_count": sum(1 for item in items if item["is_active"]),
        }

    def upsert(
        self,
        db: Session,
        seller_id: UUID,
        state_name: str,
        delivery_price: Optional[Decimal],
        is_active: bool = True,
        estimated_days_min: Optional[int] = None,
        estimated_days_max: Optional[int] = None,
    ) -> SellerDeliveryState:
        canonical = self._canonical(state_name)
        price = self._price(delivery_price, is_active)
        days_min, days_max = self._days(estimated_days_min, estimated_days_max)
        row = (
            db.query(SellerDeliveryState)
            .filter(
                SellerDeliveryState.seller_id == seller_id,
                SellerDeliveryState.state_name == canonical,
            )
            .first()
        )
        if row:
            row.delivery_price = price
            row.is_active = is_active
            row.estimated_days_min = days_min
            row.estimated_days_max = days_max
        else:
            row = SellerDeliveryState(
                seller_id=seller_id,
                state_name=canonical,
                delivery_price=price,
                is_active=is_active,
                estimated_days_min=days_min,
                estimated_days_max=days_max,
            )
            db.add(row)
        db.commit()
        db.refresh(row)
        return row

    def bulk_upsert(
        self, db: Session, seller_id: UUID, items: Iterable[dict]
    ) -> List[SellerDeliveryState]:
        """Upsert many states atomically.

        Duplicate or unknown state names and invalid prices reject the whole
        request before anything is written.
        """
        prepared = {}
        for item in items:
            canonical = self._canonical(item["state_name"])
            if canonical in prepared:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Duplicate state in request: {canonical}",
                )
            days_min, days_max = self._days(
                item.get("estimated_days_min"), item.get("estimated_days_max")
            )
            prepared[canonical] = {
                "delivery_price": self._price(
                    item.get("delivery_price"), item.get("is_active", True)
                ),
                "is_active": item.get("is_active", True),
                "estimated_days_min": days_min,
                "estimated_days_max": days_max,
            }

        rows = []
        for canonical, values in prepared.items():
            row = (
                db.query(SellerDeliveryState)
                .filter(
                    SellerDeliveryState.seller_id == seller_id,
                    SellerDeliveryState.state_name == canonical,
                )
                .first()
            )
            if row:
                row.delivery_price = values["delivery_price"]
                row.is_active = values["is_active"]
                row.estimated_days_min = values["estimated_days_min"]
                row.estimated_days_max = values["estimated_days_max"]
            else:
                row = SellerDeliveryState(
                    seller_id=seller_id,
                    state_name=canonical,
                    delivery_price=values["delivery_price"],
                    is_active=values["is_active"],
                    estimated_days_min=values["estimated_days_min"],
                    estimated_days_max=values["estimated_days_max"],
                )
                db.add(row)
            rows.append(row)

        db.commit()
        for row in rows:
            db.refresh(row)
        return rows

    def remove(self, db: Session, seller_id: UUID, state_name: str) -> bool:
        canonical = self._canonical(state_name)
        row = (
            db.query(SellerDeliveryState)
            .filter(
                SellerDeliveryState.seller_id == seller_id,
                SellerDeliveryState.state_name == canonical,
            )
            .first()
        )
        if not row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Delivery state is not configured",
            )
        db.delete(row)
        db.commit()
        return True

    def resolve_fee(
        self, db: Session, seller_id: UUID, state_name: str
    ) -> Optional[Decimal]:
        """The seller's active price for a destination, or None if unserved."""
        canonical = normalize_state_name(state_name)
        if not canonical:
            return None
        row = (
            db.query(SellerDeliveryState)
            .filter(
                SellerDeliveryState.seller_id == seller_id,
                SellerDeliveryState.state_name == canonical,
                SellerDeliveryState.is_active.is_(True),
            )
            .first()
        )
        if not row or row.delivery_price is None:
            return None
        return Decimal(str(row.delivery_price))

    def serves(self, db: Session, seller_id: UUID, state_name: str) -> bool:
        return self.resolve_fee(db, seller_id, state_name) is not None


seller_delivery_service = SellerDeliveryService()
