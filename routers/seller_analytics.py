"""Phase 11: seller analytics and dashboard.

The seller always comes from the authenticated user; admins can view any
seller's analytics for support and review. Money is returned as strings
with two decimals, like the other finance endpoints.
"""

from datetime import date
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from core.auth import role_required
from core.model import StoreProfile
from core.seller_analytics_service import seller_analytics_service
from core.store_service import get_current_seller
from db.session import get_db

router = APIRouter()  # mounted at /seller
admin_router = APIRouter()  # mounted at /admin


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return f"{value:.2f}"
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _analytics(db, seller_id, preset, start, end, granularity):
    return _plain(seller_analytics_service.analytics(
        db, seller_id, preset=preset, start=start, end=end, granularity=granularity,
    ))


@router.get("/analytics")
def seller_analytics(
    preset: Optional[str] = Query(None, description="7d, 30d (default) or 90d"),
    start: Optional[date] = Query(None, alias="from"),
    end: Optional[date] = Query(None, alias="to"),
    granularity: str = Query("day", description="day, week or month"),
    seller: StoreProfile = Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """Sales over time, order counts, top products and stock alerts."""
    return _analytics(db, seller.id, preset, start, end, granularity)


@router.get("/dashboard")
def seller_dashboard(seller: StoreProfile = Depends(get_current_seller), db: Session = Depends(get_db)):
    """Home screen: listings, orders waiting, sales, balance, what needs attention."""
    return _plain(seller_analytics_service.dashboard(db, seller))


@admin_router.get("/sellers/{seller_id}/analytics")
def admin_seller_analytics(
    seller_id: UUID,
    preset: Optional[str] = Query(None),
    start: Optional[date] = Query(None, alias="from"),
    end: Optional[date] = Query(None, alias="to"),
    granularity: str = Query("day"),
    db: Session = Depends(get_db),
    user=Depends(role_required(["admin"])),
):
    seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).first()
    if seller is None or seller.is_main_store:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Seller not found")
    return _analytics(db, seller.id, preset, start, end, granularity)
