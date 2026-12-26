"""Admin listing moderation with a recorded reason (phase 4).

Admins can disable (hide), re-enable, or remove any seller listing. Disabling
is always preferred and works even when a listing is tied to agreements or
inspections; removal is refused in that case so financial records survive.

Every action writes an `AuditLog` row and notifies the listing's seller.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from core.auth import role_required
from core.logging_config import get_logger
from core.model import (
    AssetImage,
    AuditLog,
    Car,
    GeneralAgreement,
    GeneralInspection,
    Order,
    OrderItem,
    Product,
    Property,
    StoreProfile,
)
from core.listing_lifecycle import apply_lifecycle
from core.notifications_service import create_notification
from core.product_cache import invalidate_product
from core.products import product_service
from db.session import get_db
from schemas.admin_listing import ListingModerationRequest
from schemas.automotive import CarResponse
from schemas.products import ProductResponse
from schemas.property import PropertyResponse

router = APIRouter(tags=["Admin Listings"])
admin_logger = get_logger("routers.admin_listings")

ASSET_TYPES = {"product", "car", "property"}


@router.get("/products")
def list_all_products(
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    """Return every product listing across all sellers and lifecycle states."""
    products = db.query(Product).order_by(Product.created_at.desc()).all()
    return {
        "success": True,
        "message": "Products fetched successfully",
        "data": [ProductResponse.with_discount(p).model_dump(mode="json") for p in products],
    }


@router.get("/cars")
def list_all_cars(
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    """Return every car listing across all sellers and lifecycle states."""
    cars = db.query(Car).order_by(Car.created_at.desc()).all()
    return {
        "success": True,
        "message": "Cars fetched successfully",
        "data": [CarResponse.model_validate(c).model_dump(mode="json") for c in cars],
    }


@router.get("/properties")
def list_all_properties(
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    """Return every property listing across all sellers and lifecycle states."""
    properties = db.query(Property).order_by(Property.created_at.desc()).all()
    return {
        "success": True,
        "message": "Properties fetched successfully",
        "data": [PropertyResponse.model_validate(p).model_dump(mode="json") for p in properties],
    }


def _require_reason(action: str, reason: str | None) -> str:
    reason = (reason or "").strip()
    if action in {"disable", "remove", "reject"} and not reason:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A reason is required for this action",
        )
    return reason


def _audit(db: Session, admin_id, listing_id, asset_type: str, action: str, reason: str):
    try:
        db.add(
            AuditLog(
                admin_id=UUID(str(admin_id)),
                target_id=listing_id,
                action=f"{asset_type}_listing_{action}",
                details=reason or None,
            )
        )
        db.commit()
    except Exception as exc:  # pragma: no cover - audit must not block moderation
        db.rollback()
        admin_logger.warning(f"Listing moderation audit failed: {exc}")


def _notify(db: Session, seller_id, asset_type: str, action: str, reason: str):
    seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).first()
    if not seller or not seller.user_id:
        return
    labels = {
        "disable": "hidden",
        "enable": "re-enabled",
        "remove": "removed",
        "approve": "approved and published",
        "reject": "rejected",
    }
    try:
        create_notification(
            db,
            {
                "user_id": str(seller.user_id),
                "type": "system_announcement",
                "title": f"Listing {labels[action]}",
                "message": (
                    f"One of your {asset_type} listings was {labels[action]} "
                    f"by an administrator. Reason: {reason or 'not provided'}"
                ),
                "priority": "high" if action == "remove" else "medium",
                "channels": ["in_app"],
                "preference_group": "listing_updates",
            },
        )
    except Exception:  # pragma: no cover - notification is best effort
        pass


def _has_agreements(db: Session, asset_type: str, listing_id) -> bool:
    return (
        db.query(GeneralAgreement)
        .filter(
            GeneralAgreement.asset_type == asset_type,
            GeneralAgreement.asset_id == listing_id,
        )
        .first()
        is not None
    )


def _has_inspections(db: Session, asset_type: str, listing_id) -> bool:
    return (
        db.query(GeneralInspection)
        .filter(
            GeneralInspection.asset_type == asset_type,
            GeneralInspection.asset_id == listing_id,
        )
        .first()
        is not None
    )


def _remove_guard(db: Session, asset_type: str, listing_id) -> None:
    if _has_agreements(db, asset_type, listing_id) or _has_inspections(
        db, asset_type, listing_id
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This listing has agreements or inspections and cannot be "
                "removed. Disable it instead."
            ),
        )


def _apply_moderation(asset_type: str, asset, action: str, reason: str) -> None:
    """Apply the moderation action to the listing lifecycle and legacy status."""
    if action == "approve":
        apply_lifecycle(asset_type, asset, "published")
    elif action == "reject":
        apply_lifecycle(asset_type, asset, "rejected", reason)
    elif action == "disable":
        apply_lifecycle(asset_type, asset, "paused", reason)
    elif action == "enable":
        apply_lifecycle(asset_type, asset, "published")


@router.post("/{asset_type}/{listing_id}/moderate")
async def moderate_listing(
    asset_type: str,
    listing_id: UUID,
    body: ListingModerationRequest,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    asset_type = asset_type.lower()
    if asset_type not in ASSET_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="asset_type must be product, car or property",
        )

    reason = _require_reason(body.action, body.reason)
    new_status: str
    new_lifecycle: str

    if asset_type == "product":
        product = db.query(Product).filter(Product.id == listing_id).first()
        if not product:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Product not found"
            )
        seller_id = product.seller_id
        if body.action == "remove":
            pending = (
                db.query(Order)
                .join(OrderItem)
                .filter(
                    OrderItem.product_id == product.id,
                    Order.status.in_(["pending", "processing"]),
                )
                .first()
            )
            if pending:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="This product has pending orders and cannot be removed",
                )
            product_service.delete_product(db=db, product_id=product.id)
            new_status = "removed"
            new_lifecycle = "removed"
            await invalidate_product(str(product.id))
        else:
            _apply_moderation(asset_type, product, body.action, reason)
            db.commit()
            db.refresh(product)
            new_status = product.status
            new_lifecycle = product.lifecycle_status
            await invalidate_product(str(product.id))

    elif asset_type == "car":
        car = db.query(Car).filter(Car.id == listing_id).first()
        if not car:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Car not found"
            )
        seller_id = car.seller_id
        if body.action == "remove":
            _remove_guard(db, "automotive", car.id)
            db.delete(car)
            db.commit()
            new_status = "removed"
            new_lifecycle = "removed"
        else:
            _apply_moderation(asset_type, car, body.action, reason)
            db.commit()
            db.refresh(car)
            new_status = car.status
            new_lifecycle = car.lifecycle_status

    else:
        prop = db.query(Property).filter(Property.id == listing_id).first()
        if not prop:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Property not found"
            )
        seller_id = prop.seller_id
        if body.action == "remove":
            _remove_guard(db, "property", prop.id)
            db.query(AssetImage).filter(AssetImage.property_id == prop.id).delete()
            db.delete(prop)
            db.commit()
            new_status = "removed"
            new_lifecycle = "removed"
        else:
            _apply_moderation(asset_type, prop, body.action, reason)
            db.commit()
            db.refresh(prop)
            new_status = prop.status
            new_lifecycle = prop.lifecycle_status

    _audit(db, admin["id"], listing_id, asset_type, body.action, reason)
    _notify(db, seller_id, asset_type, body.action, reason)

    return {
        "success": True,
        "message": f"{asset_type.capitalize()} listing {body.action}d successfully",
        "data": {
            "asset_type": asset_type,
            "listing_id": str(listing_id),
            "status": new_status,
            "lifecycle_status": new_lifecycle,
            "reason": reason or None,
        },
    }
