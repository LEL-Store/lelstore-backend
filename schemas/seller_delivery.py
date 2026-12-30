"""Seller delivery configuration schemas (phase 5)."""

from datetime import datetime
from decimal import Decimal
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class SellerDeliveryStateUpsert(BaseModel):
    """One state's coverage for the authenticated seller.

    A price may be omitted only when `is_active` is false ("not served").
    """

    delivery_price: Optional[Decimal] = None
    is_active: bool = True
    estimated_days_min: Optional[int] = Field(None, ge=0, le=365)
    estimated_days_max: Optional[int] = Field(None, ge=0, le=365)


class SellerDeliveryBulkItem(SellerDeliveryStateUpsert):
    state_name: str = Field(..., min_length=1, max_length=100)


class SellerDeliveryBulkRequest(BaseModel):
    states: List[SellerDeliveryBulkItem] = Field(..., min_length=1, max_length=37)


class SellerDeliveryStateResponse(BaseModel):
    id: UUID
    state_name: str
    delivery_price: Optional[Decimal]
    is_active: bool
    estimated_days_min: Optional[int] = None
    estimated_days_max: Optional[int] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class SellerDeliveryOverviewItem(BaseModel):
    state_name: str
    delivery_price: Optional[Decimal]
    is_active: bool
    estimated_days_min: Optional[int] = None
    estimated_days_max: Optional[int] = None
    configured: bool


class SellerDeliveryOverviewResponse(BaseModel):
    states: List[SellerDeliveryOverviewItem]
    configured_count: int
    active_count: int
