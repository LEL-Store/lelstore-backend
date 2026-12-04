"""Seller self-service endpoints.

Phase 1 covers identity. Phase 2 adds the admin-configured KYC checklist,
private document uploads, and application submission. Listing, order,
delivery and financial endpoints arrive in later phases.

Ownership always comes from the authenticated user via `get_current_seller`;
no endpoint accepts a client-supplied seller id.
"""

from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from core.kyc_storage import resolve_path
from core.logging_config import get_logger
from core.seller_service import seller_service
from core.store_service import get_current_seller
from db.session import get_db
from schemas.seller import (
    SellerKycDocumentResponse,
    SellerKycOverviewResponse,
    SellerProfileResponse,
    SellerProfileUpdate,
    SellerStatusResponse,
)

router = APIRouter()
seller_logger = get_logger("routers.seller")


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

    for field, value in updates.items():
        setattr(seller, field, value)

    db.commit()
    db.refresh(seller)
    seller_logger.info(f"Seller profile updated: {seller.id}")
    return seller


@router.get("/status", response_model=SellerStatusResponse)
def get_seller_status(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    """Return onboarding/approval state and whether the seller can sell."""
    return SellerStatusResponse(
        seller_type=seller.seller_type,
        account_status=seller.account_status,
        kyc_status=seller.kyc_status,
        can_sell=seller.account_status == "active",
        status_reason=seller.status_reason,
        approved_at=seller.approved_at,
        application_submitted_at=seller.application_submitted_at,
        missing_documents=seller_service.missing_required(db, seller),
    )


# ---------------- KYC ----------------


@router.get("/kyc", response_model=SellerKycOverviewResponse)
def get_kyc_overview(
    seller=Depends(get_current_seller), db: Session = Depends(get_db)
):
    """The seller's checklist: active requirements, uploaded docs, gaps."""
    return seller_service.overview(db, seller)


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
    return SellerStatusResponse(
        seller_type=seller.seller_type,
        account_status=seller.account_status,
        kyc_status=seller.kyc_status,
        can_sell=seller.account_status == "active",
        status_reason=seller.status_reason,
        approved_at=seller.approved_at,
        application_submitted_at=seller.application_submitted_at,
        missing_documents=seller_service.missing_required(db, seller),
    )
