"""Seller order management and fulfilment (phase 7).

A mixed cart creates one `order_fulfillment_group` per seller. These endpoints
operate on the authenticated seller's own group only: the rest of the customer
order, other sellers' items and the combined order total are never returned.

Reads are available to any seller account, including suspended, banned and
pending-KYC sellers, so they can see the work they already own. Writes that
change a buyer's order require an active, KYC-approved, onboarded seller.
"""

from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from core.logging_config import get_logger
from core.seller_order_service import seller_order_service
from core.store_service import get_current_seller, require_sellable_seller
from db.session import get_db
from schemas.seller_order import (
    SellerFulfilmentUpdate,
    SellerOrderCancelRequest,
    SellerOrderDetailResponse,
    SellerOrderListResponse,
    SellerOrderSummaryResponse,
)

router = APIRouter(tags=["Seller Orders"])
orders_logger = get_logger("routers.seller_orders")

# `new` is the buyer-facing tab name for a paid group awaiting seller action.
_STATUS_FILTERS = {
    "new": "paid",
    "paid": "paid",
    "processing": "processing",
    "shipped": "shipped",
    "delivered": "delivered",
    "cancelled": "cancelled",
    "pending": "pending",
}


def _status_filter(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    key = value.strip().lower()
    if key not in _STATUS_FILTERS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Unknown order status filter. Use one of: "
                + ", ".join(sorted(_STATUS_FILTERS))
            ),
        )
    return _STATUS_FILTERS[key]


@router.get("/orders", response_model=SellerOrderListResponse)
def list_seller_orders(
    status_filter: Optional[str] = Query(None, alias="status"),
    search: Optional[str] = Query(None, max_length=200),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """List only the caller's fulfilment groups.

    Unpaid groups are hidden unless `status=pending` is requested explicitly.
    """
    items, total = seller_order_service.list_orders(
        db,
        seller.id,
        status_filter=_status_filter(status_filter),
        search=search,
        page=page,
        limit=limit,
    )
    return SellerOrderListResponse(
        items=items, total=total, page=page, limit=limit
    )


@router.get("/orders/summary", response_model=SellerOrderSummaryResponse)
def seller_order_summary(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    """Counts for the orders tabs and dashboard badge."""
    return seller_order_service.summary(db, seller.id)


@router.get("/orders/{order_id}", response_model=SellerOrderDetailResponse)
def get_seller_order(
    order_id: UUID,
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """Detail for one of the caller's fulfilment groups, never the whole order."""
    return seller_order_service.get_order(db, seller.id, order_id)


@router.patch(
    "/orders/{order_id}/fulfilment",
    response_model=SellerOrderDetailResponse,
)
def update_seller_fulfilment(
    order_id: UUID,
    body: SellerFulfilmentUpdate,
    seller=Depends(require_sellable_seller),
    db: Session = Depends(get_db),
):
    """Move the caller's group to the next allowed fulfilment status."""
    result = seller_order_service.update_fulfilment(
        db,
        seller,
        order_id,
        new_status=body.status.value,
        note=body.note,
        carrier=body.carrier,
        tracking_number=body.tracking_number,
    )
    orders_logger.info(
        f"Seller {seller.id} moved group {order_id} to {body.status.value}"
    )
    return result


@router.post(
    "/orders/{order_id}/cancel",
    response_model=SellerOrderDetailResponse,
)
def cancel_seller_order(
    order_id: UUID,
    body: SellerOrderCancelRequest,
    seller=Depends(require_sellable_seller),
    db: Session = Depends(get_db),
):
    """Cancel the caller's group and release its stock back to inventory."""
    reason = body.reason.strip()
    if len(reason) < 3:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A cancellation reason of at least 3 characters is required",
        )
    result = seller_order_service.cancel_group(db, seller, order_id, reason)
    orders_logger.info(f"Seller {seller.id} cancelled group {order_id}")
    return result
