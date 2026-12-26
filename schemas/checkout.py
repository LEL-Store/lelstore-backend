from pydantic import BaseModel, Field
from typing import List, Optional
from uuid import UUID
from decimal import Decimal

from schemas.order import FulfillmentGroupResponse


class CheckoutRequest(BaseModel):
    delivery_address_id: Optional[UUID] = None  # Optional for pickup
    delivery_type: str = Field("delivery", pattern="^(pickup|delivery)$")


class CheckoutSummary(BaseModel):
    subtotal: Decimal
    shipping_fee: Decimal
    delivery_fee: Decimal
    tax: Decimal
    total: Decimal
    items_count: int
    # True when the cart contains any independent-seller line. Pickup is only
    # offered for main LEL Store items, so the client uses this to disable it
    # before the backend has to reject the order.
    has_seller_items: bool = False


class CheckoutResponse(BaseModel):
    success: bool
    message: str
    data: dict  # Will contain order details and checkout summary


class OrderConfirmation(BaseModel):
    order_id: UUID
    total_amount: Decimal
    # Server-computed parts of the total (after re-pricing), so clients
    # never have to derive them.
    subtotal: Optional[Decimal] = None
    delivery_fee: Optional[Decimal] = None
    status: str
    estimated_delivery: Optional[str]
    tracking_number: Optional[str]
    delivery_type: Optional[str] = None
    pickup_location: Optional[str] = None
    pickup_address: Optional[str] = None
    fulfillment_groups: List[FulfillmentGroupResponse] = []


class OrderConfirmationResponse(BaseModel):
    success: bool
    message: str
    data: OrderConfirmation
