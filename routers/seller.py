"""Seller self-service endpoints.

Phase 1 covers identity. Phase 2 adds the admin-configured KYC checklist,
private document uploads, and application submission. Listing, order,
delivery and financial endpoints arrive in later phases.

Ownership always comes from the authenticated user via `get_current_seller`;
no endpoint accepts a client-supplied seller id.
"""

from datetime import date
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from core.kyc_storage import resolve_path
from core.logging_config import get_logger
from core.seller_onboarding_service import (
    ONBOARDING_FIELDS,
    seller_onboarding_service,
)
from core.seller_service import seller_service
from core.store_service import get_current_seller
from db.session import get_db
from schemas.seller import (
    SellerIdentityResponse,
    SellerKycDocumentResponse,
    SellerKycOverviewResponse,
    SellerOnboardingResponse,
    SellerOnboardingUpdate,
    SellerProfileResponse,
    SellerProfileUpdate,
    SellerStatusResponse,
)

router = APIRouter()
seller_logger = get_logger("routers.seller")


def _status_response(db: Session, seller) -> SellerStatusResponse:
    payload = seller_onboarding_service.payload(seller)
    return SellerStatusResponse(
        seller_type=seller.seller_type,
        account_status=seller.account_status,
        kyc_status=seller.kyc_status,
        can_sell=seller.account_status == "active",
        onboarding_complete=payload["onboarding_complete"],
        onboarding_completed_at=payload["onboarding_completed_at"],
        missing_onboarding_fields=payload["missing_fields"],
        contact_email=payload["contact_email"],
        contact_phone=payload["contact_phone"],
        store_state_id=payload["store_state_id"],
        store_state_name=payload["store_state_name"],
        store_city=payload["store_city"],
        store_address=payload["store_address"],
        status_reason=seller.status_reason,
        approved_at=seller.approved_at,
        application_submitted_at=seller.application_submitted_at,
        missing_documents=seller_service.missing_required(db, seller),
    )


@router.get("/profile", response_model=SellerProfileResponse)
def get_seller_profile(seller=Depends(get_current_seller)):
    """Return the caller's own seller account."""
    return seller


@router.put("/profile", response_model=SellerProfileResponse)
def update_seller_profile(
    body: SellerProfileUpdate,
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """Update the caller's business profile.

    `seller_type`, account status, KYC status and approval metadata are not in
    the schema, so a seller cannot change them here.
    """
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No fields provided for update",
        )

    # Onboarding fields (contact and store location) share validation and
    # completion recalculation. Business fields are applied directly.
    for field, value in updates.items():
        if field not in ONBOARDING_FIELDS:
            setattr(seller, field, value)
    seller_onboarding_service.apply_updates(
        db, seller, updates, commit=False
    )

    db.commit()
    db.refresh(seller)
    seller_logger.info(f"Seller profile updated: {seller.id}")
    return seller


@router.get("/onboarding", response_model=SellerOnboardingResponse)
def get_seller_onboarding(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    """Return the compulsory contact/store-location step and state options."""
    return SellerOnboardingResponse(
        **seller_onboarding_service.payload(seller),
        states=seller_onboarding_service.state_options(db),
    )


@router.put("/onboarding", response_model=SellerOnboardingResponse)
def complete_seller_onboarding(
    body: SellerOnboardingUpdate,
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """Save contact details and store location, completing onboarding."""
    seller = seller_onboarding_service.complete(
        db, seller, body.model_dump()
    )
    seller_logger.info(f"Seller onboarding completed: {seller.id}")
    return SellerOnboardingResponse(
        **seller_onboarding_service.payload(seller),
        states=seller_onboarding_service.state_options(db),
    )


@router.get("/status", response_model=SellerStatusResponse)
def get_seller_status(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    """Return onboarding/approval state and whether the seller can sell."""
    return _status_response(db, seller)


# ---------------- KYC ----------------


@router.get("/kyc", response_model=SellerKycOverviewResponse)
def get_kyc_overview(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    """The seller's checklist: active requirements, uploaded docs, gaps."""
    return seller_service.overview(db, seller)


@router.put("/kyc/identity", response_model=SellerIdentityResponse)
def update_kyc_identity(
    full_legal_name: str = Form(...),
    date_of_birth: date = Form(...),
    id_type: str = Form(...),
    id_number: str = Form(...),
    file: Optional[UploadFile] = File(None),
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """Save the identity details of the business owner/representative.

    The document upload is optional so fields can be corrected without
    replacing an already uploaded file. PDF/JPEG/PNG up to 5 MB.
    """
    seller = seller_service.update_identity(
        db,
        seller,
        full_legal_name=full_legal_name,
        date_of_birth=date_of_birth,
        id_type=id_type,
        id_number=id_number,
        upload=file,
    )
    seller_logger.info(f"Seller identity updated: seller={seller.id}")
    return seller_service.identity_payload(seller)


@router.get("/kyc/identity/document")
def download_kyc_identity_document(
    seller=Depends(get_current_seller),
):
    """Download the caller's own uploaded identity document."""
    meta = seller_service.get_identity_document(seller)
    path = resolve_path(meta["storage_key"])
    return FileResponse(
        path,
        media_type=meta["content_type"],
        filename=meta["filename"],
    )


@router.get("/kyc/documents", response_model=List[SellerKycDocumentResponse])
def list_kyc_documents(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    return seller_service.list_documents(db, seller.id)


@router.post(
    "/kyc/documents",
    response_model=SellerKycDocumentResponse,
    status_code=status.HTTP_201_CREATED,
)
def upload_kyc_document(
    requirement_id: UUID = Form(...),
    file: UploadFile = File(...),
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """Upload one document against an active KYC requirement."""
    document = seller_service.add_document(db, seller, requirement_id, file)
    seller_logger.info(
        f"KYC document uploaded: seller={seller.id} requirement={requirement_id}"
    )
    return document


@router.delete("/kyc/documents/{document_id}", status_code=status.HTTP_200_OK)
def delete_kyc_document(
    document_id: UUID,
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    seller_service.delete_document(db, seller, document_id)
    return {"success": True, "message": "Document deleted"}


@router.get("/kyc/documents/{document_id}/download")
def download_kyc_document(
    document_id: UUID,
    seller=Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    """Stream the caller's own document. Never a public URL."""
    document = seller_service.get_document(db, seller.id, document_id)
    path = resolve_path(document.storage_key)
    return FileResponse(
        path,
        media_type=document.content_type,
        filename=document.original_filename,
    )


@router.post("/kyc/submit", response_model=SellerStatusResponse)
def submit_kyc_application(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    """Submit the KYC application for admin review."""
    seller = seller_service.submit_application(db, seller, seller.user_id)
    return _status_response(db, seller)
