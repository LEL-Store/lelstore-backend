from pydantic import BaseModel, Field, field_serializer
from typing import Literal, Optional, List
from uuid import UUID
from datetime import datetime
from decimal import Decimal
from schemas.media import AssetImageResponse, AssetImageCreate

ListingType = Literal["sale", "rental", "professional"]


class PropertyUnitResponse(BaseModel):
    id: UUID
    property_id: UUID
    unit_name: Optional[str] = None
    unit_number: Optional[str] = None
    status: str
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class PropertyBase(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=5000)
    price: Decimal = Field(..., gt=0)
    monthly_allowed: Optional[bool] = True
    location: str = Field(..., min_length=1, max_length=255)
    listing_type: ListingType = "sale"
    buildings_count: Optional[int] = Field(default=1, ge=1)
    bedrooms: Optional[int] = Field(default=None, ge=0)
    bathrooms: Optional[Decimal] = Field(default=None, ge=0, le=99.9, decimal_places=1)
    square_feet: Optional[int] = Field(default=None, ge=0)
    amenities: Optional[List[str]] = None
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None

    @field_serializer('latitude', 'longitude')
    def serialize_decimal_to_float(self, value: Optional[Decimal]) -> Optional[float]:
        return float(value) if value is not None else None


class PropertyResponse(PropertyBase):
    id: UUID
    seller_id: UUID
    status: str
    lifecycle_status: str = "published"
    lifecycle_reason: Optional[str] = None
    images: List[AssetImageResponse] = []
    units: List[PropertyUnitResponse] = []
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class PropertyUnitCreate(BaseModel):
    unit_name: Optional[str] = None
    unit_number: Optional[str] = None


class PropertyCreate(PropertyBase):
    images: Optional[List[AssetImageCreate]] = None
    units: Optional[List[PropertyUnitCreate]] = None
    save_as_draft: Optional[bool] = None


class PropertyUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=5000)
    price: Optional[Decimal] = Field(default=None, gt=0)
    monthly_allowed: Optional[bool] = None
    location: Optional[str] = Field(default=None, min_length=1, max_length=255)
    listing_type: Optional[ListingType] = None
    status: Optional[str] = None
    bedrooms: Optional[int] = Field(default=None, ge=0)
    bathrooms: Optional[Decimal] = Field(default=None, ge=0, le=99.9, decimal_places=1)
    square_feet: Optional[int] = Field(default=None, ge=0)
    amenities: Optional[List[str]] = None
    latitude: Optional[Decimal] = None
    longitude: Optional[Decimal] = None
    images: Optional[List[AssetImageCreate]] = None


class PropertyAgreementResponse(BaseModel):
    id: UUID
    user_id: UUID
    property_id: UUID
    
    total_price: Decimal
    deposit_paid: Decimal
    remaining_balance: Decimal
    
    plan_type: str
    duration_months: Optional[int] = None
    monthly_installment: Optional[Decimal] = None
    next_due_date: Optional[datetime] = None
    status: str
    
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class PropertyPublish(BaseModel):
    new_price: Decimal
