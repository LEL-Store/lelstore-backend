"""Seller self-service endpoints.

Phase 1 is identity only: a seller can read and update their own business
profile and onboarding status. Listing, order, delivery and financial
endpoints arrive in later phases.

Ownership always comes from the authenticated user via `get_current_seller`;
no endpoint accepts a client-supplied seller id.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from core.logging_config import get_logger
from core.store_service import get_current_seller
from db.session import get_db
from schemas.seller import (
    SellerProfileResponse,
    SellerProfileUpdate,
    SellerStatusResponse,
)

router = APIRouter()
seller_logger = get_logger("routers.seller")


@router.get("/profile", response_model=SellerProfileResponse)
def get_seller_profile(seller=Depends(get_current_seller)):
    """Return the caller's own seller account."""
    return seller


@router.put("/profile", response_model=SellerProfileResponse)
def update_seller_profile(
    body: SellerProfileUpdate,
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """Update the caller's business profile.

    `seller_type`, account status, KYC status and approval metadata are not in
    the schema, so a seller cannot change them here.
    """
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields provided for update",
        )

    for field, value in updates.items():
        setattr(seller, field, value)

    db.commit()
    db.refresh(seller)
    seller_logger.info(f"Seller profile updated: {seller.id}")
    return seller


@router.get("/status", response_model=SellerStatusResponse)
def get_seller_status(seller=Depends(get_current_seller)):
    """Return onboarding/approval state and whether the seller can sell."""
    return SellerStatusResponse(
        seller_type=seller.seller_type,
        account_status=seller.account_status,
        kyc_status=seller.kyc_status,
        can_sell=seller.account_status == "active",
        status_reason=seller.status_reason,
        approved_at=seller.approved_at,
    )
