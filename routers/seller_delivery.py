"""Seller delivery configuration (phase 5).

Sellers configure, per Nigerian state, whether they deliver there and at what
price. Coverage and prices are private to each seller and never inherit the
main store's base price, state overrides or free-delivery rules.

Ownership comes from the authenticated seller profile, never from the request.
Reads are available to any seller (including pending ones, so onboarding can
show coverage); writes require an active seller.
"""

from typing import List

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from core.logging_config import get_logger
from core.seller_delivery_service import seller_delivery_service
from core.store_service import (
    get_current_seller,
    require_onboarded_active_seller,
)
from db.session import get_db
from schemas.seller_delivery import (
    SellerDeliveryBulkRequest,
    SellerDeliveryOverviewResponse,
    SellerDeliveryStateResponse,
    SellerDeliveryStateUpsert,
)

router = APIRouter(tags=["Seller Delivery"])
delivery_logger = get_logger("routers.seller_delivery")


@router.get("/delivery", response_model=SellerDeliveryOverviewResponse)
def get_delivery_coverage(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    """Return the caller's coverage for all 36 states and the FCT."""
    return seller_delivery_service.overview(db, seller.id)


@router.put("/delivery/states/{state_name}", response_model=SellerDeliveryStateResponse)
def upsert_delivery_state(
    state_name: str,
    body: SellerDeliveryStateUpsert,
    seller=Depends(require_onboarded_active_seller),
    db: Session = Depends(get_db),
):
    """Configure (or re-configure) one state.

    Send `{ "is_active": false }` to stop serving a state; its previous price
    is cleared. Activating a state requires a delivery price.
    """
    row = seller_delivery_service.upsert(
        db,
        seller.id,
        state_name,
        body.delivery_price,
        body.is_active,
        body.estimated_days_min,
        body.estimated_days_max,
    )
    delivery_logger.info(
        f"Seller {seller.id} delivery state {row.state_name} "
        f"price={row.delivery_price} active={row.is_active}"
    )
    return row


@router.post(
    "/delivery/states/bulk",
    response_model=List[SellerDeliveryStateResponse],
    status_code=status.HTTP_200_OK,
)
def bulk_upsert_delivery_states(
    body: SellerDeliveryBulkRequest,
    seller=Depends(require_onboarded_active_seller),
    db: Session = Depends(get_db),
):
    """Configure several states in one atomic request.

    States not included are left untouched. The whole request is rejected if
    any state name is unknown, duplicated, or active without a price.
    """
    rows = seller_delivery_service.bulk_upsert(
        db, seller.id, [item.model_dump() for item in body.states]
    )
    delivery_logger.info(
        f"Seller {seller.id} bulk-updated {len(rows)} delivery states"
    )
    return rows


@router.delete("/delivery/states/{state_name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_delivery_state(
    state_name: str,
    seller=Depends(require_onboarded_active_seller),
    db: Session = Depends(get_db),
):
    """Remove a state from the seller's coverage entirely."""
    seller_delivery_service.remove(db, seller.id, state_name)
    delivery_logger.info(f"Seller {seller.id} removed delivery state {state_name}")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
