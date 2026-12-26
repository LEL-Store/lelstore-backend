from pydantic import BaseModel, Field, field_validator
from typing import Optional, List
from uuid import UUID
from datetime import datetime, date
from decimal import Decimal
from schemas.media import AssetImageResponse, AssetImageCreate


def _validate_car_year(value: int) -> int:
    if value is not None and value > date.today().year + 1:
        raise ValueError("year cannot be more than one year in the future")
    return value


class CarBase(BaseModel):
    brand: str = Field(..., min_length=1, max_length=100)
    model: str = Field(..., min_length=1, max_length=100)
    year: int = Field(..., ge=1900)
    price: Decimal = Field(..., gt=0)
    min_deposit_percentage: Optional[Decimal] = Field(default=Decimal("10.0"), ge=0, le=100)
    monthly_allowed: Optional[bool] = True

    @field_validator("year")
    @classmethod
    def validate_year(cls, value: int) -> int:
        return _validate_car_year(value)


class CarUnitBase(BaseModel):
    vin: str = Field(..., min_length=1, max_length=100)
    mileage: int = Field(..., ge=0)
    color: Optional[str] = Field(default=None, max_length=50)
    status: str = "available"

    class Config:
        from_attributes = True


class CarUnitCreate(CarUnitBase):
    pass


class CarUnitUpdate(BaseModel):
    vin: Optional[str] = Field(default=None, min_length=1, max_length=100)
    mileage: Optional[int] = Field(default=None, ge=0)
    color: Optional[str] = Field(default=None, max_length=50)
    status: Optional[str] = None


class CarUnitResponse(CarUnitBase):
    id: UUID
    car_id: UUID
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class CarCreate(CarBase):
    units: List[CarUnitCreate]  # Initial stock units
    images: Optional[List[AssetImageCreate]] = None
    save_as_draft: Optional[bool] = None


class CarUpdate(BaseModel):
    brand: Optional[str] = Field(default=None, min_length=1, max_length=100)
    model: Optional[str] = Field(default=None, min_length=1, max_length=100)
    year: Optional[int] = Field(default=None, ge=1900)
    price: Optional[Decimal] = Field(default=None, gt=0)
    min_deposit_percentage: Optional[Decimal] = Field(default=None, ge=0, le=100)
    monthly_allowed: Optional[bool] = None
    status: Optional[str] = None
    images: Optional[List[AssetImageCreate]] = None

    @field_validator("year")
    @classmethod
    def validate_year(cls, value: Optional[int]) -> Optional[int]:
        return _validate_car_year(value) if value is not None else value


class CarResponse(CarBase):
    id: UUID
    seller_id: UUID
    status: str
    lifecycle_status: str = "published"
    lifecycle_reason: Optional[str] = None
    units: List[CarUnitResponse] = []
    images: List[AssetImageResponse] = []
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True
