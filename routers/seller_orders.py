"""Seller order management and fulfilment (phase 7).

A mixed cart creates one `order_fulfillment_group` per seller. These endpoints
operate on the authenticated seller's own group only: the rest of the customer
order, other sellers' items and the combined order total are never returned.

Reads are available to any seller account, including suspended, banned and
pending-KYC sellers, so they can see the work they already own. Writes that
change a buyer's order require an active, KYC-approved, onboarded seller.
"""

from typing import NamedTuple, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from core.auth import role_required
from core.logging_config import get_logger
from core.seller_order_service import seller_order_service
from core.store_service import (
    get_main_store,
    require_sellable_seller_account,
    require_seller_account,
)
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


class OrderActor(NamedTuple):
    """The fulfilment owner resolved from the authenticated role.

    Sellers act on their own store; admins act on the main LEL Store only.
    The role comes from the verified JWT, never from request data.
    """

    store: object
    role: str
    user_id: UUID


def _resolve_actor(user, db: Session, *, writable: bool) -> OrderActor:
    if user["role"] == "admin":
        store = get_main_store(db)
    elif writable:
        store = require_sellable_seller_account(db, user["id"])
    else:
        store = require_seller_account(db, user["id"], active_only=False)
    return OrderActor(store=store, role=user["role"], user_id=UUID(str(user["id"])))


def get_order_actor(
    user=Depends(role_required(["seller", "admin"])),
    db: Session = Depends(get_db),
) -> OrderActor:
    """Read access to the caller's fulfilment groups (seller or main store)."""
    return _resolve_actor(user, db, writable=False)


def get_writable_order_actor(
    user=Depends(role_required(["seller", "admin"])),
    db: Session = Depends(get_db),
) -> OrderActor:
    """Write access; seller eligibility is enforced for sellers only."""
    return _resolve_actor(user, db, writable=True)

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
    actor: OrderActor = Depends(get_order_actor),
    db: Session = Depends(get_db),
):
    """List only the caller's fulfilment groups.

    Unpaid groups are hidden unless `status=pending` is requested explicitly.
    Admin callers operate on the main LEL Store's groups only.
    """
    items, total = seller_order_service.list_orders(
        db,
        actor.store.id,
        status_filter=_status_filter(status_filter),
        search=search,
        page=page,
        limit=limit,
        actor_role=actor.role,
    )
    return SellerOrderListResponse(
        items=items, total=total, page=page, limit=limit
    )


@router.get("/orders/summary", response_model=SellerOrderSummaryResponse)
def seller_order_summary(
    actor: OrderActor = Depends(get_order_actor), db: Session = Depends(get_db)
):
    """Counts for the orders tabs and dashboard badge."""
    return seller_order_service.summary(db, actor.store.id)


@router.get("/orders/{order_id}", response_model=SellerOrderDetailResponse)
def get_seller_order(
    order_id: UUID,
    actor: OrderActor = Depends(get_order_actor),
    db: Session = Depends(get_db),
):
    """Detail for one of the caller's fulfilment groups, never the whole order."""
    return seller_order_service.get_order(
        db, actor.store.id, order_id, actor_role=actor.role
    )


@router.patch(
    "/orders/{order_id}/fulfilment",
    response_model=SellerOrderDetailResponse,
)
def update_seller_fulfilment(
    order_id: UUID,
    body: SellerFulfilmentUpdate,
    actor: OrderActor = Depends(get_writable_order_actor),
    db: Session = Depends(get_db),
):
    """Move the caller's group to the next allowed fulfilment status."""
    result = seller_order_service.update_fulfilment(
        db,
        actor.store,
        order_id,
        new_status=body.status.value,
        note=body.note,
        carrier=body.carrier,
        tracking_number=body.tracking_number,
        actor_role=actor.role,
        actor_user_id=actor.user_id,
    )
    orders_logger.info(
        f"{actor.role.title()} {actor.store.id} moved group {order_id} "
        f"to {body.status.value}"
    )
    return result


@router.post(
    "/orders/{order_id}/cancel",
    response_model=SellerOrderDetailResponse,
)
def cancel_seller_order(
    order_id: UUID,
    body: SellerOrderCancelRequest,
    actor: OrderActor = Depends(get_writable_order_actor),
    db: Session = Depends(get_db),
):
    """Cancel the caller's group and release its stock back to inventory."""
    reason = body.reason.strip()
    if len(reason) < 3:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A cancellation reason of at least 3 characters is required",
        )
    result = seller_order_service.cancel_group(
        db,
        actor.store,
        order_id,
        reason,
        actor_role=actor.role,
        actor_user_id=actor.user_id,
    )
    orders_logger.info(
        f"{actor.role.title()} {actor.store.id} cancelled group {order_id}"
    )
    return result
