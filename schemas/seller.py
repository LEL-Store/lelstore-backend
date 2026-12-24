"""Seller identity, KYC and approval schemas.

KYC requirements are an admin-managed catalog (mirroring the financing
application flow): admins define which documents are required, and sellers
upload against those requirements. Nothing about required documents is
hardcoded per seller type.
"""

from datetime import date, datetime
from enum import Enum
from typing import List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class SellerType(str, Enum):
    RETAILER = "retailer"
    CAR_DEALER = "car_dealer"
    REAL_AGENT = "real_agent"


class KycDocumentStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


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
    store_state_id: Optional[UUID] = None
    store_city: Optional[str] = Field(
        None, max_length=100, strip_whitespace=True
    )
    store_address: Optional[str] = Field(
        None, max_length=500, strip_whitespace=True
    )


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
    store_state_id: Optional[UUID] = None
    store_state_name: Optional[str] = None
    store_city: Optional[str] = None
    store_address: Optional[str] = None
    onboarding_complete: bool = False
    onboarding_completed_at: Optional[datetime] = None
    status_reason: Optional[str] = None
    approved_at: Optional[datetime] = None
    application_submitted_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class SellerOnboardingStateOption(BaseModel):
    id: UUID
    state_name: str
    is_active: bool


class SellerOnboardingUpdate(BaseModel):
    """Compulsory contact and store location collected after signup."""

    contact_email: str = Field(
        ..., min_length=3, max_length=255, strip_whitespace=True
    )
    contact_phone: str = Field(
        ..., min_length=10, max_length=20, strip_whitespace=True
    )
    store_state_id: UUID
    store_city: str = Field(
        ..., min_length=1, max_length=100, strip_whitespace=True
    )
    store_address: str = Field(
        ..., min_length=1, max_length=500, strip_whitespace=True
    )


class SellerOnboardingResponse(BaseModel):
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    store_state_id: Optional[UUID] = None
    store_state_name: Optional[str] = None
    store_city: Optional[str] = None
    store_address: Optional[str] = None
    onboarding_complete: bool = False
    onboarding_completed_at: Optional[datetime] = None
    missing_fields: List[str] = []
    states: List[SellerOnboardingStateOption] = []


# ---------------- KYC REQUIREMENTS (admin-configured) ----------------


class SellerKycRequirementResponse(BaseModel):
    id: UUID
    name: str
    description: Optional[str] = None
    # None = applies to every seller type.
    seller_type: Optional[str] = None
    is_required: bool
    is_active: bool
    display_order: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


class SellerKycRequirementCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=2000)
    seller_type: Optional[SellerType] = None
    is_required: bool = True
    display_order: int = 0


class SellerKycRequirementUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = Field(None, max_length=2000)
    seller_type: Optional[SellerType] = None
    is_required: Optional[bool] = None
    display_order: Optional[int] = None


class SellerKycRequirementStatus(BaseModel):
    is_active: bool


# ---------------- KYC DOCUMENTS ----------------


class SellerKycDocumentResponse(BaseModel):
    id: UUID
    seller_id: UUID
    requirement_id: UUID
    original_filename: str
    content_type: str
    size_bytes: int
    status: str
    review_notes: Optional[str] = None
    uploaded_at: Optional[datetime] = None
    reviewed_at: Optional[datetime] = None
    requirement: Optional[SellerKycRequirementResponse] = None

    class Config:
        from_attributes = True


class SellerKycChecklistItem(BaseModel):
    requirement: SellerKycRequirementResponse
    documents: List[SellerKycDocumentResponse] = []
    satisfied: bool


class SellerIdentityDocumentResponse(BaseModel):
    original_filename: str
    content_type: str
    size_bytes: int
    uploaded_at: Optional[datetime] = None


class SellerIdentityResponse(BaseModel):
    full_legal_name: Optional[str] = None
    date_of_birth: Optional[date] = None
    id_type: Optional[str] = None
    id_number: Optional[str] = None
    document: Optional[SellerIdentityDocumentResponse] = None
    complete: bool = False


class ListingLifecycleUpdate(BaseModel):
    action: Literal["submit", "pause", "resume", "draft"]


class SellerKycOverviewResponse(BaseModel):
    account_status: str
    kyc_status: str
    application_submitted_at: Optional[datetime] = None
    onboarding_complete: bool = False
    missing_onboarding_fields: List[str] = []
    requirements: List[SellerKycChecklistItem] = []
    missing_required: List[str] = []
    can_submit: bool
    identity: SellerIdentityResponse = Field(default_factory=SellerIdentityResponse)


class SellerStatusResponse(BaseModel):
    seller_type: str
    account_status: str
    kyc_status: str
    can_sell: bool
    onboarding_complete: bool = False
    onboarding_completed_at: Optional[datetime] = None
    missing_onboarding_fields: List[str] = []
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    store_state_id: Optional[UUID] = None
    store_state_name: Optional[str] = None
    store_city: Optional[str] = None
    store_address: Optional[str] = None
    status_reason: Optional[str] = None
    approved_at: Optional[datetime] = None
    application_submitted_at: Optional[datetime] = None
    missing_documents: List[str] = []


# ---------------- ADMIN REVIEW ----------------


class SellerStatusHistoryResponse(BaseModel):
    id: UUID
    actor_id: Optional[UUID] = None
    action: str
    from_account_status: Optional[str] = None
    to_account_status: Optional[str] = None
    from_kyc_status: Optional[str] = None
    to_kyc_status: Optional[str] = None
    reason: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class AdminSellerListItem(BaseModel):
    id: UUID
    user_id: Optional[UUID] = None
    email: str
    full_name: Optional[str] = None
    business_name: str
    seller_type: str
    account_status: str
    kyc_status: str
    email_verified: bool = False
    onboarding_complete: bool = False
    store_city: Optional[str] = None
    store_state_name: Optional[str] = None
    application_submitted_at: Optional[datetime] = None
    approved_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class AdminSellerDetailResponse(AdminSellerListItem):
    description: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    website_url: Optional[str] = None
    store_state_id: Optional[UUID] = None
    store_state_name: Optional[str] = None
    store_city: Optional[str] = None
    store_address: Optional[str] = None
    onboarding_complete: bool = False
    onboarding_completed_at: Optional[datetime] = None
    status_reason: Optional[str] = None
    identity: SellerIdentityResponse = Field(default_factory=SellerIdentityResponse)
    documents: List[SellerKycDocumentResponse] = []
    history: List[SellerStatusHistoryResponse] = []


class AdminSellerListResponse(BaseModel):
    items: List[AdminSellerListItem]
    total: int
    page: int
    limit: int


class AdminSellerActionRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=2000)
