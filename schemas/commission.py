from datetime import datetime
from decimal import Decimal
from typing import List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

CalculationMethod = Literal["per_product", "per_order"]


class CommissionRuleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    rate_percent: Decimal
    calculation_method: CalculationMethod
    effective_from: datetime
    reason: str
    created_by_user_id: Optional[UUID] = None
    created_by_email: Optional[str] = None
    created_at: datetime


class CommissionSettingsResponse(BaseModel):
    current: CommissionRuleResponse
    scheduled: List[CommissionRuleResponse]
    notice: str = (
        "Changes apply only to orders paid after the effective date. "
        "Commission already recorded on paid orders never changes."
    )


class CommissionRuleUpdate(BaseModel):
    # Range and precision are checked by the service (400 with a clear message).
    rate_percent: Decimal
    calculation_method: CalculationMethod
    reason: str = Field(..., min_length=3, max_length=1000)
    effective_from: Optional[datetime] = Field(
        None, description="Omit to apply immediately. Cannot be in the past."
    )


class CommissionHistoryResponse(BaseModel):
    items: List[CommissionRuleResponse]
    total: int
    page: int
    limit: int


class PreviewLine(BaseModel):
    unit_price: Decimal
    quantity: int = Field(..., ge=1, le=100000)


class CommissionPreviewRequest(BaseModel):
    """Omit rate/method to preview the rule in force now."""

    rate_percent: Optional[Decimal] = None
    calculation_method: Optional[CalculationMethod] = None
    delivery_fee: Decimal = Decimal("0.00")
    lines: List[PreviewLine] = Field(..., min_length=1, max_length=100)


class PreviewLineResult(BaseModel):
    unit_price: Decimal
    quantity: int
    line_base: Decimal
    line_commission: Decimal


class CommissionPreviewResponse(BaseModel):
    rate_percent: Decimal
    calculation_method: CalculationMethod
    base_amount: Decimal
    commission_amount: Decimal
    delivery_fee: Decimal
    seller_net_amount: Decimal
    lines: List[PreviewLineResult]


class SnapshotLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_item_id: Optional[UUID] = None
    product_id: Optional[UUID] = None
    quantity: int
    unit_price: Decimal
    line_base: Decimal
    line_commission: Decimal


class CommissionSnapshotResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_id: Optional[UUID] = None
    group_id: Optional[UUID] = None
    seller_id: UUID
    seller_name: Optional[str] = None
    rule_id: UUID
    rate_percent: Decimal
    calculation_method: CalculationMethod
    base_amount: Decimal
    commission_amount: Decimal
    delivery_fee: Decimal
    seller_net_amount: Decimal
    currency: str
    created_at: datetime
    lines: List[SnapshotLineResponse]
