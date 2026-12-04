"""Seller identity schemas (phase 1).

Only identity and onboarding state live here. Listing, delivery, ledger and
payout schemas arrive in later phases.
"""

from datetime import datetime
from enum import Enum
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, Field


class SellerType(str, Enum):
    RETAILER = "retailer"
    CAR_DEALER = "car_dealer"
    REAL_AGENT = "real_agent"


class RegisterSellerRequest(BaseModel):
    """Public seller signup payload.

    `seller_type` is accepted here because it is chosen once at signup and is
    immutable afterwards. Nothing else about the seller account (status, KYC,
    approval) can be set by the client.
    """

    email: str
    password: str = Field(..., min_length=8)
    full_name: str = Field(..., min_length=1, max_length=255)
    phone: str = Field(..., min_length=10, max_length=20)
    business_name: str = Field(..., min_length=1, max_length=255)
    seller_type: SellerType
    description: Optional[str] = Field(None, max_length=2000)
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = Field(None, min_length=10, max_length=20)
    website_url: Optional[str] = None
    bio: Optional[str] = Field(None, max_length=1000)

    # Anti-bot: honeypot (humans leave empty) + Turnstile token (optional until key set).
    website: Optional[str] = None
    turnstile_token: Optional[str] = None
    # Referral attribution from a shared campaign link.
    referral_code: Optional[str] = Field(None, max_length=32)
    device_id: Optional[str] = Field(None, max_length=128)


class SellerProfileUpdate(BaseModel):
    """Fields a seller may change on their own account.

    Deliberately excludes `seller_type`, `account_status`, `kyc_status`,
    `approved_by` and `approved_at`: those are admin-controlled.
    """

    business_name: Optional[str] = Field(
        None, min_length=1, max_length=255, strip_whitespace=True
    )
    description: Optional[str] = Field(None, max_length=2000, strip_whitespace=True)
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = Field(
        None, min_length=10, max_length=20, strip_whitespace=True
    )
    website_url: Optional[str] = None


class SellerProfileResponse(BaseModel):
    id: UUID
    user_id: Optional[UUID] = None
    business_name: str
    seller_type: str
    account_status: str
    kyc_status: str
    description: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    website_url: Optional[str] = None
    status_reason: Optional[str] = None
    approved_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class SellerStatusResponse(BaseModel):
    seller_type: str
    account_status: str
    kyc_status: str
    can_sell: bool
    status_reason: Optional[str] = None
    approved_at: Optional[datetime] = None
