"""Phase 10 schemas: seller-group disputes and customer reports."""

from datetime import datetime
from decimal import Decimal
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class DisputeItemIn(BaseModel):
    order_item_id: UUID
    quantity: int = Field(..., ge=1)


class DisputeOpenRequest(BaseModel):
    reason_code: str = Field(..., description="not_received, damaged, wrong_item, missing_items, not_as_described, other")
    details: str = Field(..., min_length=1, max_length=5000)
    requested_outcome: str = Field(..., description="full_refund or partial_refund")
    items: Optional[List[DisputeItemIn]] = Field(None, description="Omit to dispute everything from this seller")


class MessageRequest(BaseModel):
    body: str = Field(..., min_length=1, max_length=5000)


class AdminMessageRequest(MessageRequest):
    internal: bool = Field(False, description="Admins only: hidden from the customer and seller")


class AcceptRefundRequest(BaseModel):
    full: bool = True
    items: Optional[List[DisputeItemIn]] = None
    include_delivery: bool = True


class ResolveRequest(BaseModel):
    outcome: str = Field(..., description="rejected, full_refund, partial_refund or seller_offer")
    reason: str = Field(..., min_length=1, max_length=5000)
    items: Optional[List[DisputeItemIn]] = None
    amount: Optional[Decimal] = Field(None, description="Partial refund of a set amount of the items")
    include_delivery: bool = False


class DisputeItemOut(BaseModel):
    order_item_id: UUID
    product_name: Optional[str] = None
    quantity: int


class DisputeMessageOut(BaseModel):
    id: UUID
    author_role: str
    kind: str
    body: str
    internal: bool
    created_at: datetime


class EvidenceOut(BaseModel):
    id: UUID
    uploader_role: str
    content_type: str
    size_bytes: int
    original_filename: str
    created_at: datetime


class DisputeRefundOut(BaseModel):
    id: UUID
    amount: Decimal
    delivery_fee_amount: Decimal
    status: str
    requested_by_role: str


class DisputeSummary(BaseModel):
    id: UUID
    reference: str
    order_id: Optional[UUID] = None
    order_number: Optional[str] = None
    group_id: Optional[UUID] = None
    seller_id: Optional[UUID] = None
    seller_name: Optional[str] = None
    customer_name: Optional[str] = None
    reason_code: Optional[str] = None
    reason_label: Optional[str] = None
    requested_outcome: Optional[str] = None
    disputed_amount: Decimal
    status: str
    seller_response_due_at: Optional[datetime] = None
    outcome: Optional[str] = None
    created_at: Optional[datetime] = None


class DisputeDetail(DisputeSummary):
    title: str
    details: str
    items: List[DisputeItemOut]
    seller_responded_at: Optional[datetime] = None
    escalated_at: Optional[datetime] = None
    resolution_reason: Optional[str] = None
    resolved_at: Optional[datetime] = None
    money_held: bool
    refund: Optional[DisputeRefundOut] = None
    messages: List[DisputeMessageOut]
    evidence: List[EvidenceOut]


class DisputePage(BaseModel):
    items: List[DisputeSummary]
    total: int
    page: int
    limit: int


class SellerDisputeStats(BaseModel):
    seller_id: UUID
    paid_orders: int
    disputes: int
    open: int
    refunded: int
    rejected: int
    withdrawn: int
    dispute_rate_percent: float


class ReportCreate(BaseModel):
    target_type: str = Field(..., description="product or seller")
    product_id: Optional[UUID] = None
    seller_id: Optional[UUID] = None
    reason_code: str = Field(..., description="counterfeit, prohibited, misleading, scam, offensive, other")
    details: str = Field(..., min_length=1, max_length=5000)


class ReportOut(BaseModel):
    """The reporter's view: only whether it was reviewed."""

    id: UUID
    target_type: str
    product_id: Optional[UUID] = None
    seller_id: UUID
    reason_code: str
    details: str
    status: str = Field(..., description="open or reviewed")
    created_at: datetime


class AdminReportOut(BaseModel):
    id: UUID
    reporter_user_id: Optional[UUID] = None
    target_type: str
    product_id: Optional[UUID] = None
    product_name: Optional[str] = None
    seller_id: UUID
    seller_name: Optional[str] = None
    reason_code: str
    details: str
    status: str
    admin_note: Optional[str] = None
    resolved_at: Optional[datetime] = None
    created_at: datetime
    evidence: List[EvidenceOut] = []


class ReportResolveRequest(BaseModel):
    outcome: str = Field(..., description="dismissed or action_taken")
    note: str = Field(..., min_length=1, max_length=5000)
