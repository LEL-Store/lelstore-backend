"""Seller listing management (phase 4).

Each seller type manages exactly one listing family:

* retailer   -> products (including phones)
* car_dealer -> car listings and their physical units
* real_agent -> property listings

Ownership always comes from the authenticated seller profile. A listing that
belongs to another seller is reported as 404 so ids cannot be probed. Only an
active (approved) seller can publish; pending, rejected, suspended and banned
accounts are blocked by `require_active_seller`.

The existing admin listing endpoints are untouched; admin moderation with a
recorded reason lives in `routers/admin_listings.py`.
"""

from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from core.automotive_service import automotive_service
from core.categories import category_service
from core.listing_lifecycle import apply_lifecycle, transition_seller_lifecycle
from core.model import AssetImage, Car, GeneralAgreement, Order, OrderItem, Product, Property
from core.product_cache import invalidate_product
from core.products import product_service
from core.property_service import property_service
from core.store_service import require_seller_type
from db.session import get_db
from schemas.automotive import (
    CarCreate,
    CarResponse,
    CarUnitCreate,
    CarUnitResponse,
    CarUnitUpdate,
    CarUpdate,
)
from schemas.products import ProductCreate, ProductResponse, ProductUpdate
from schemas.property import PropertyCreate, PropertyResponse, PropertyUpdate
from schemas.seller import ListingLifecycleUpdate

router = APIRouter(tags=["Seller Listings"])

_retailer = require_seller_type("retailer")
_car_dealer = require_seller_type("car_dealer")
_real_agent = require_seller_type("real_agent")

_retailer_write = require_seller_type("retailer", require_onboarding=True)
_car_dealer_write = require_seller_type("car_dealer", require_onboarding=True)
_real_agent_write = require_seller_type("real_agent", require_onboarding=True)


# ---------------- Products (retailer) ----------------


def _own_product(db: Session, seller_id: UUID, product_id: str) -> Product:
    product = product_service.get_product_by_id(db, product_id)
    if not product or product.seller_id != seller_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Product not found"
        )
    return product


def _assert_no_pending_orders(db: Session, product_id) -> None:
    pending = (
        db.query(Order)
        .join(OrderItem)
        .filter(
            OrderItem.product_id == product_id,
            Order.status.in_(["pending", "processing"]),
        )
        .first()
    )
    if pending:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This product has pending orders and cannot be changed right now",
        )


@router.get("/products")
def list_my_products(
    product_status: Optional[str] = Query(None, alias="status"),
    lifecycle_status: Optional[str] = Query(None),
    seller=Depends(_retailer),
    db: Session = Depends(get_db),
):
    query = db.query(Product).filter(Product.seller_id == seller.id)
    if product_status:
        query = query.filter(Product.status == product_status)
    if lifecycle_status:
        query = query.filter(Product.lifecycle_status == lifecycle_status)
    products = query.order_by(Product.created_at.desc()).all()
    return {
        "success": True,
        "message": "Products fetched successfully",
        "data": [ProductResponse.with_discount(p) for p in products],
    }


@router.post("/products", status_code=status.HTTP_201_CREATED)
async def create_my_product(
    payload: ProductCreate,
    seller=Depends(_retailer_write),
    db: Session = Depends(get_db),
):
    if not category_service.get_category_by_id(db, payload.category_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Category not found"
        )

    duplicate = (
        db.query(Product)
        .filter(Product.seller_id == seller.id, Product.name == payload.name)
        .first()
    )
    if duplicate:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You already have a product with this name",
        )

    lifecycle = "draft" if payload.save_as_draft else "pending_review"
    try:
        product = product_service.add_product(
            db=db,
            name=payload.name,
            price=payload.price,
            user_id=seller.id,
            category_id=payload.category_id,
            description=payload.description,
            stock_quantity=payload.stock_quantity,
            amenities=payload.amenities,
            images=payload.images,
            discount_percent=payload.discount_percent,
            sale_price=payload.sale_price,
            discount_starts_at=payload.discount_starts_at,
            discount_ends_at=payload.discount_ends_at,
            brand=payload.brand,
            condition=payload.condition,
            colour=payload.colour,
            size_variant=payload.size_variant,
            warranty=payload.warranty,
            key_attributes=payload.key_attributes,
            lifecycle_status=lifecycle,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        )

    await invalidate_product(str(product.id))
    return {
        "success": True,
        "message": "Product created successfully",
        "data": ProductResponse.with_discount(product),
    }


@router.put("/products/{product_id}")
async def update_my_product(
    product_id: str,
    payload: ProductUpdate,
    seller=Depends(_retailer_write),
    db: Session = Depends(get_db),
):
    product = _own_product(db, seller.id, product_id)
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields provided for update",
        )

    if "category_id" in updates and not category_service.get_category_by_id(
        db, updates["category_id"]
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Category not found"
        )

    if "name" in updates:
        duplicate = (
            db.query(Product)
            .filter(
                Product.seller_id == seller.id,
                Product.name == updates["name"],
                Product.id != product.id,
            )
            .first()
        )
        if duplicate:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You already have a product with this name",
            )

    if updates.get("status") == "inactive":
        _assert_no_pending_orders(db, product.id)

    try:
        updated = product_service.update_product(
            db=db, product_id=product_id, **updates
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        )

    if not updated:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update product",
        )

    await invalidate_product(str(product_id))
    return {
        "success": True,
        "message": "Product updated successfully",
        "data": ProductResponse.with_discount(updated),
    }


@router.patch("/products/{product_id}/lifecycle")
async def update_my_product_lifecycle(
    product_id: str,
    body: ListingLifecycleUpdate,
    seller=Depends(_retailer_write),
    db: Session = Depends(get_db),
):
    product = _own_product(db, seller.id, product_id)
    if body.action == "pause":
        _assert_no_pending_orders(db, product.id)
    new_state = transition_seller_lifecycle("product", product, body.action)
    apply_lifecycle("product", product, new_state)
    db.commit()
    db.refresh(product)
    await invalidate_product(str(product.id))
    return {
        "success": True,
        "message": "Listing status updated",
        "data": ProductResponse.with_discount(product),
    }


@router.patch("/products/{product_id}/stock")
async def update_my_product_stock(
    product_id: str,
    stock_quantity: int = Query(..., ge=0),
    seller=Depends(_retailer_write),
    db: Session = Depends(get_db),
):
    product = _own_product(db, seller.id, product_id)
    previous = product.stock_quantity
    updated = product_service.update_product_stock(
        db=db, product_id=product.id, new_stock=stock_quantity
    )
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update product stock",
        )
    await invalidate_product(str(product.id))
    return {
        "success": True,
        "message": "Product stock updated successfully",
        "data": {
            "product_id": str(product.id),
            "new_stock_quantity": stock_quantity,
            "previous_stock_quantity": previous,
        },
    }


@router.delete("/products/{product_id}")
async def delete_my_product(
    product_id: str,
    seller=Depends(_retailer_write),
    db: Session = Depends(get_db),
):
    product = _own_product(db, seller.id, product_id)
    _assert_no_pending_orders(db, product.id)

    order_history = (
        db.query(OrderItem).filter(OrderItem.product_id == product.id).first()
    )
    if not product_service.delete_product(db=db, product_id=product.id):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete product",
        )
    await invalidate_product(str(product_id))
    return {
        "success": True,
        "message": (
            "Product marked as inactive because it has order history"
            if order_history
            else "Product deleted successfully"
        ),
        "data": None,
    }


# ---------------- Car units (car_dealer) ----------------


@router.post("/cars/{car_id}/units")
def add_my_car_units(
    car_id: UUID,
    units: List[CarUnitCreate],
    seller=Depends(_car_dealer_write),
    db: Session = Depends(get_db),
):
    new_units = automotive_service.add_units_to_listing(
        db, car_id, seller.id, units
    )
    return {
        "success": True,
        "message": "Units added successfully",
        "data": [CarUnitResponse.model_validate(u) for u in new_units],
    }


@router.put("/cars/units/{unit_id}")
def update_my_car_unit(
    unit_id: UUID,
    body: CarUnitUpdate,
    seller=Depends(_car_dealer_write),
    db: Session = Depends(get_db),
):
    if body.status is not None and body.status != "available":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unit status is managed by the platform",
        )
    unit = automotive_service.update_car_unit(db, unit_id, seller.id, body)
    return {
        "success": True,
        "message": "Car unit updated successfully",
        "data": CarUnitResponse.model_validate(unit),
    }


@router.delete("/cars/units/{unit_id}")
def delete_my_car_unit(
    unit_id: UUID,
    seller=Depends(_car_dealer_write),
    db: Session = Depends(get_db),
):
    automotive_service.delete_car_unit(db, unit_id, seller.id)
    return {"success": True, "message": "Car unit deleted successfully"}


# ---------------- Cars (car_dealer) ----------------


@router.get("/cars")
def list_my_cars(
    seller=Depends(_car_dealer), db: Session = Depends(get_db)
):
    cars = automotive_service.list_cars(db, seller_id=seller.id, status=None)
    return {
        "success": True,
        "message": "Car listings fetched successfully",
        "data": [CarResponse.model_validate(c) for c in cars],
    }


@router.post("/cars", status_code=status.HTTP_201_CREATED)
def create_my_car(
    body: CarCreate,
    seller=Depends(_car_dealer_write),
    db: Session = Depends(get_db),
):
    lifecycle = "draft" if body.save_as_draft else "pending_review"
    car = automotive_service.create_car(
        db, seller.id, body, lifecycle_status=lifecycle
    )
    return {
        "success": True,
        "message": "Car listing created successfully",
        "data": CarResponse.model_validate(car),
    }


@router.put("/cars/{car_id}")
def update_my_car(
    car_id: UUID,
    body: CarUpdate,
    seller=Depends(_car_dealer_write),
    db: Session = Depends(get_db),
):
    if body.status is not None and body.status not in ("available", "out_of_stock"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Sellers may only mark a car available or out of stock",
        )
    car = automotive_service.update_car(db, car_id, seller.id, body)
    return {
        "success": True,
        "message": "Car listing updated successfully",
        "data": CarResponse.model_validate(car),
    }


@router.patch("/cars/{car_id}/lifecycle")
def update_my_car_lifecycle(
    car_id: UUID,
    body: ListingLifecycleUpdate,
    seller=Depends(_car_dealer_write),
    db: Session = Depends(get_db),
):
    car = (
        db.query(Car)
        .filter(Car.id == car_id, Car.seller_id == seller.id)
        .first()
    )
    if not car:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Car not found"
        )
    new_state = transition_seller_lifecycle("car", car, body.action)
    apply_lifecycle("car", car, new_state)
    db.commit()
    db.refresh(car)
    return {
        "success": True,
        "message": "Listing status updated",
        "data": CarResponse.model_validate(car),
    }


@router.delete("/cars/{car_id}")
def delete_my_car(
    car_id: UUID,
    seller=Depends(_car_dealer_write),
    db: Session = Depends(get_db),
):
    agreement = (
        db.query(GeneralAgreement)
        .filter(
            GeneralAgreement.asset_type == "automotive",
            GeneralAgreement.asset_id == car_id,
        )
        .first()
    )
    if agreement:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This car has agreements and cannot be deleted. Mark it out of stock instead.",
        )
    automotive_service.delete_car(db, car_id, seller.id)
    return {"success": True, "message": "Car listing deleted successfully"}


# ---------------- Properties (real_agent) ----------------


@router.get("/properties")
def list_my_properties(
    seller=Depends(_real_agent), db: Session = Depends(get_db)
):
    properties = property_service.list_properties(
        db, seller_id=seller.id, status=None
    )
    return {
        "success": True,
        "message": "Property listings fetched successfully",
        "data": [PropertyResponse.model_validate(p) for p in properties],
    }


@router.post("/properties", status_code=status.HTTP_201_CREATED)
def create_my_property(
    body: PropertyCreate,
    seller=Depends(_real_agent_write),
    db: Session = Depends(get_db),
):
    lifecycle = "draft" if body.save_as_draft else "pending_review"
    prop = property_service.create_property(
        db, seller.id, body, lifecycle_status=lifecycle
    )
    return {
        "success": True,
        "message": "Property created successfully",
        "data": PropertyResponse.model_validate(prop),
    }


@router.put("/properties/{property_id}")
def update_my_property(
    property_id: UUID,
    body: PropertyUpdate,
    seller=Depends(_real_agent_write),
    db: Session = Depends(get_db),
):
    updates = body.model_dump(exclude_unset=True)
    if "status" in updates and updates["status"] not in (None, "available"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Listing status is managed by the platform",
        )
    updates.pop("status", None)
    prop = property_service.update_property(
        db, property_id, seller.id, PropertyUpdate(**updates)
    )
    return {
        "success": True,
        "message": "Property updated successfully",
        "data": PropertyResponse.model_validate(prop),
    }


@router.patch("/properties/{property_id}/lifecycle")
def update_my_property_lifecycle(
    property_id: UUID,
    body: ListingLifecycleUpdate,
    seller=Depends(_real_agent_write),
    db: Session = Depends(get_db),
):
    prop = (
        db.query(Property)
        .filter(Property.id == property_id, Property.seller_id == seller.id)
        .first()
    )
    if not prop:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Property not found"
        )
    new_state = transition_seller_lifecycle("property", prop, body.action)
    apply_lifecycle("property", prop, new_state)
    db.commit()
    db.refresh(prop)
    return {
        "success": True,
        "message": "Listing status updated",
        "data": PropertyResponse.model_validate(prop),
    }


@router.delete("/properties/{property_id}")
def delete_my_property(
    property_id: UUID,
    seller=Depends(_real_agent_write),
    db: Session = Depends(get_db),
):
    prop = (
        db.query(Property)
        .filter(Property.id == property_id, Property.seller_id == seller.id)
        .first()
    )
    if not prop:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Property not found"
        )

    agreement = (
        db.query(GeneralAgreement)
        .filter(
            GeneralAgreement.asset_type == "property",
            GeneralAgreement.asset_id == property_id,
        )
        .first()
    )
    if agreement:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This property has agreements and cannot be deleted. Contact support.",
        )

    db.query(AssetImage).filter(AssetImage.property_id == property_id).delete()
    db.delete(prop)
    db.commit()
    return {"success": True, "message": "Property deleted successfully"}
