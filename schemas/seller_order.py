"""Seller order and fulfilment schemas (phase 7).

A seller only ever sees their own `order_fulfillment_groups` row and the items
attached to it. The whole customer order, other sellers' items and the combined
order total are never exposed here.
"""

from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class SellerFulfilmentStatus(str, Enum):
    PROCESSING = "processing"
    SHIPPED = "shipped"
    DELIVERED = "delivered"


class SellerOrderBuyerResponse(BaseModel):
    name: str
    phone: Optional[str] = None
    # Phase 12: full | first_name | masked — how much contact detail is shown.
    contact_visibility: str = "full"


class SellerOrderDeliveryResponse(BaseModel):
    street: Optional[str] = None
    city: str
    state: str
    postal_code: Optional[str] = None
    country: Optional[str] = None
    delivery_state: Optional[str] = None


class SellerOrderItemResponse(BaseModel):
    id: UUID
    product_id: UUID
    name: str
    image_url: Optional[str] = None
    quantity: int
    unit_price: float
    line_total: float
    status: str


class SellerOrderEventResponse(BaseModel):
    status: str
    note: Optional[str] = None
    actor_role: Optional[str] = None
    created_at: datetime


class SellerOrderListItem(BaseModel):
    id: UUID
    order_id: UUID
    order_number: str
    placed_at: datetime
    buyer_name: str
    item_count: int
    subtotal: float
    delivery_fee: float
    delivery_state: Optional[str] = None
    status: str
    order_status: str
    next_action: Optional[str] = None
    can_cancel: bool = False


class SellerOrderListResponse(BaseModel):
    items: List[SellerOrderListItem]
    total: int
    page: int
    limit: int


class SellerOrderDetailResponse(SellerOrderListItem):
    updated_at: datetime
    delivery_policy: str
    buyer: SellerOrderBuyerResponse
    delivery: Optional[SellerOrderDeliveryResponse] = None
    items: List[SellerOrderItemResponse]
    events: List[SellerOrderEventResponse]
    allowed_transitions: List[str] = []
    carrier: Optional[str] = None
    tracking_number: Optional[str] = None
    cancellation_reason: Optional[str] = None


class SellerOrderSummaryResponse(BaseModel):
    counts: Dict[str, int]
    total: int
    needs_action: int


class SellerFulfilmentUpdate(BaseModel):
    status: SellerFulfilmentStatus
    note: Optional[str] = Field(None, max_length=1000)
    carrier: Optional[str] = Field(None, max_length=100)
    tracking_number: Optional[str] = Field(None, max_length=255)


class SellerOrderCancelRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=1000)
