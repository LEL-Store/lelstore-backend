from uuid import UUID

from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session

from core.auth import role_required
from core.model import StoreProfile
from core.seller_onboarding_service import seller_onboarding_service
from db.session import get_db


def _as_uuid(value):
    """Coerce a token subject (str) to UUID for Postgres comparisons."""
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid user identity",
        )


def get_main_store(db: Session) -> StoreProfile:
    """Return the single main LEL Store account.

    Independent sellers are also rows in `store_profiles`, so every lookup of
    the site-wide store must filter on `is_main_store` rather than taking the
    first row.
    """
    store = (
        db.query(StoreProfile)
        .filter(StoreProfile.is_main_store.is_(True))
        .first()
    )
    if not store:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Main store profile is not configured",
        )
    return store


def get_main_store_id(db: Session) -> UUID:
    """Return the id of the main store profile (single-vendor inventory owner)."""
    return get_main_store(db).id


def get_seller_by_user_id(db: Session, user_id) -> StoreProfile | None:
    """Resolve a seller account from the authenticated user, never a client id."""
    return (
        db.query(StoreProfile)
        .filter(
            StoreProfile.user_id == _as_uuid(user_id),
            StoreProfile.is_main_store.is_(False),
        )
        .first()
    )


def require_seller_account(
    db: Session, user_id, *, active_only: bool = False
) -> StoreProfile:
    """Return the caller's seller account or raise 403/404.

    `active_only` is for actions that require an approved, sellable account.
    Onboarding/status endpoints use `active_only=False` so pending and
    suspended sellers can still see and correct their application.
    """
    seller = get_seller_by_user_id(db, user_id)
    if not seller:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Seller account not found",
        )
    if active_only and seller.account_status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Seller account is not active",
        )
    return seller


def get_current_seller(
    user=Depends(role_required(["seller"])),
    db: Session = Depends(get_db),
) -> StoreProfile:
    """Dependency: the authenticated seller's account, any status."""
    return require_seller_account(db, user["id"], active_only=False)


def require_active_seller(
    user=Depends(role_required(["seller"])),
    db: Session = Depends(get_db),
) -> StoreProfile:
    """Dependency: the authenticated seller's account, active only."""
    return require_seller_account(db, user["id"], active_only=True)


def require_onboarded_active_seller(
    seller: StoreProfile = Depends(require_active_seller),
) -> StoreProfile:
    """Dependency: active seller who has completed compulsory onboarding."""
    seller_onboarding_service.require_complete(
        seller, action="change listings or delivery coverage"
    )
    return seller


def require_sellable_seller_account(db: Session, user_id) -> StoreProfile:
    """Return an active, KYC-approved, onboarded seller account for writes."""
    seller = require_seller_account(db, user_id, active_only=True)
    if seller.kyc_status != "approved":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your seller verification must be approved first",
        )
    seller_onboarding_service.require_complete(
        seller, action="manage orders"
    )
    return seller


def require_sellable_seller(
    seller: StoreProfile = Depends(require_active_seller),
) -> StoreProfile:
    """Dependency: active, KYC-approved, onboarded seller.

    Reads stay available to suspended/rejected sellers through
    `get_current_seller`; this dependency gates actions that change a buyer's
    order (accept, ship, deliver, cancel).
    """
    if seller.kyc_status != "approved":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your seller verification must be approved first",
        )
    seller_onboarding_service.require_complete(
        seller, action="manage orders"
    )
    return seller


SELLER_TYPE_LABELS = {
    "retailer": "retailer",
    "car_dealer": "car dealer",
    "real_agent": "real estate agent",
}


def require_seller_type(*allowed_types: str, require_onboarding: bool = False):
    """Dependency factory: an active seller of one of `allowed_types`.

    Seller types are exclusive: retailers list products, car dealers list
    cars, and real estate agents list properties. Listing ownership always
    comes from this profile, never from a request body.

    Reads may pass `require_onboarding=False`; publishing writes must pass
    `require_onboarding=True` so an approved seller cannot bypass the
    compulsory contact and store-location step.
    """

    def dependency(seller: StoreProfile = Depends(require_active_seller)):
        if seller.seller_type not in allowed_types:
            wanted = " or ".join(
                SELLER_TYPE_LABELS.get(t, t) for t in allowed_types
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"This action is only available to {wanted} accounts",
            )
        if require_onboarding:
            seller_onboarding_service.require_complete(
                seller, action="publish or change listings"
            )
        return seller

    return dependency


# Backwards-compatible alias for call sites that predate the multi-vendor
# work. Remove once every import has moved to `get_main_store_id`.
get_store_id = get_main_store_id
