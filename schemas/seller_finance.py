from datetime import datetime
from decimal import Decimal
from typing import Any, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class BalanceResponse(BaseModel):
    currency: str = "NGN"
    pending: Decimal
    available: Decimal
    held: Decimal
    payout_processing: Decimal
    paid_out: Decimal
    next_release_at: Optional[datetime] = None
    min_payout_amount: Decimal
    can_request_payout: bool
    payout_blocked_reason: Optional[str] = None
    explanation: str = (
        "Pending: earned, waiting for the customer to confirm receipt and the "
        "holding period to end. Available: you can withdraw it. Held: frozen "
        "while a dispute is open. Payout processing: on its way to your bank."
    )


class LedgerEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    entry_type: str
    bucket: str
    amount: Decimal
    currency: str
    description: str
    order_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    settlement_id: Optional[UUID] = None
    payout_id: Optional[UUID] = None
    refund_id: Optional[UUID] = None
    created_at: datetime


class LedgerPage(BaseModel):
    items: List[LedgerEntryResponse]
    total: int
    page: int
    limit: int


class SnapshotLine(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_item_id: Optional[UUID] = None
    product_id: Optional[UUID] = None
    quantity: int
    unit_price: Decimal
    line_base: Decimal
    line_commission: Decimal


class SettlementResponse(BaseModel):
    id: UUID
    order_id: Optional[UUID] = None
    order_number: Optional[str] = None
    group_id: Optional[UUID] = None
    status: str
    gross_sales: Decimal
    commission: Decimal
    commission_rate_percent: Decimal
    calculation_method: str
    delivery_fee: Decimal
    net_amount: Decimal
    refunded: Decimal
    confirmed_by: Optional[str] = None
    confirmed_at: Optional[datetime] = None
    hold_days: Optional[int] = None
    available_at: Optional[datetime] = None
    released_at: Optional[datetime] = None
    held_reason: Optional[str] = None
    created_at: datetime
    lines: Optional[List[SnapshotLine]] = None


class SettlementPage(BaseModel):
    items: List[SettlementResponse]
    total: int
    page: int
    limit: int


class BankResponse(BaseModel):
    code: str
    name: str


class AccountLookupRequest(BaseModel):
    bank_code: str
    account_number: str


class AccountLookupResponse(BaseModel):
    account_number: str
    account_name: str


class PayoutAccountRequest(AccountLookupRequest):
    password: str = Field(..., min_length=1, description="Your account password, to confirm the change")


class PayoutAccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    bank_code: str
    bank_name: Optional[str] = None
    account_number_masked: str
    account_name: str
    name_matches: bool
    status: str
    payouts_allowed_from: datetime
    review_note: Optional[str] = None
    created_at: datetime


class AdminPayoutAccountResponse(PayoutAccountResponse):
    seller_id: UUID
    seller_name: Optional[str] = None


class PayoutRequest(BaseModel):
    amount: Decimal
    idempotency_key: str = Field(..., min_length=8, max_length=100)


class PayoutResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    amount: Decimal
    fee: Decimal
    net_amount: Decimal
    currency: str
    status: str
    reference: str
    provider_status: Optional[str] = None
    failure_reason: Optional[str] = None
    approved_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime
    account: Optional[PayoutAccountResponse] = None


class AdminPayoutResponse(PayoutResponse):
    seller_id: UUID
    seller_name: Optional[str] = None
    provider_transfer_id: Optional[str] = None


class PayoutPage(BaseModel):
    items: List[Any]
    total: int
    page: int
    limit: int


class ReasonRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=1000)


class NoteRequest(BaseModel):
    note: Optional[str] = Field(None, max_length=1000)


class ReconcileRequest(BaseModel):
    outcome: Literal["paid", "failed"]
    note: str = Field(..., min_length=3, max_length=1000)


class RefundLine(BaseModel):
    order_item_id: UUID
    quantity: int = Field(..., ge=1)


class AdminRefundRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=1000)
    lines: Optional[List[RefundLine]] = Field(
        None, description="Omit to refund everything left for this seller"
    )
    include_delivery: bool = True


class RefundResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    seller_id: UUID
    amount: Decimal
    items_amount: Decimal
    delivery_fee_amount: Decimal
    lines: List[Any]
    reason: str
    status: str
    requested_by_role: str
    failure_reason: Optional[str] = None
    decided_at: Optional[datetime] = None
    created_at: datetime


class FinanceSettings(BaseModel):
    settlement_hold_days: int
    min_payout_amount: Decimal


class FinanceSettingsUpdate(BaseModel):
    settlement_hold_days: Optional[int] = None
    min_payout_amount: Optional[Decimal] = None


class AdjustmentRequest(BaseModel):
    amount: Decimal = Field(..., description="Positive credits the seller, negative debits")
    reason: str = Field(..., min_length=3, max_length=1000)
    idempotency_key: str = Field(..., min_length=8, max_length=100)
