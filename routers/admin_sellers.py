"""Admin seller review and KYC requirement management.

Requirements are a catalog admins control, mirroring financing document
requirements. Review actions move a seller through the account/KYC state
machine and append to the seller's history.
"""

from datetime import datetime
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from core.auth import role_required
from core.kyc_storage import resolve_path
from core.logging_config import get_logger
from core.model import AuditLog, StoreProfile
from core.seller_service import seller_service
from db.session import get_db
from schemas.seller import (
    AdminSellerActionRequest,
    AdminSellerDetailResponse,
    AdminSellerListItem,
    AdminSellerListResponse,
    SellerKycDocumentResponse,
    SellerKycRequirementCreate,
    SellerKycRequirementResponse,
    SellerKycRequirementStatus,
    SellerKycRequirementUpdate,
    SellerStatusHistoryResponse,
)

router = APIRouter()
requirements_router = APIRouter()
admin_logger = get_logger("routers.admin_sellers")


# ---------------- KYC requirements (admin-configured) ----------------


@requirements_router.get("", response_model=List[SellerKycRequirementResponse])
def list_kyc_requirements(
    admin=Depends(role_required(["admin"])), db: Session = Depends(get_db)
):
    return seller_service.list_all_requirements(db)


@requirements_router.post(
    "",
    response_model=SellerKycRequirementResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_kyc_requirement(
    body: SellerKycRequirementCreate,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    return seller_service.create_requirement(db, body)


@requirements_router.put(
    "/{requirement_id}", response_model=SellerKycRequirementResponse
)
def update_kyc_requirement(
    requirement_id: UUID,
    body: SellerKycRequirementUpdate,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    return seller_service.update_requirement(db, requirement_id, body)


@requirements_router.patch(
    "/{requirement_id}/status", response_model=SellerKycRequirementResponse
)
def set_kyc_requirement_status(
    requirement_id: UUID,
    body: SellerKycRequirementStatus,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    return seller_service.set_requirement_active(db, requirement_id, body.is_active)


# ---------------- Seller review ----------------


def _list_item(seller: StoreProfile) -> AdminSellerListItem:
    user = seller.user
    profile = user.profile if user else None
    return AdminSellerListItem(
        id=seller.id,
        user_id=seller.user_id,
        email=user.email if user else "",
        full_name=profile.name if profile else None,
        business_name=seller.business_name,
        seller_type=seller.seller_type,
        account_status=seller.account_status,
        kyc_status=seller.kyc_status,
        email_verified=bool(user.email_verified) if user else False,
        onboarding_complete=seller.onboarding_complete,
        store_city=seller.store_city,
        store_state_name=seller.store_state_name,
        application_submitted_at=seller.application_submitted_at,
        approved_at=seller.approved_at,
        created_at=seller.created_at,
    )


def _detail(db: Session, seller_id: UUID) -> AdminSellerDetailResponse:
    seller = seller_service.get_seller(db, seller_id)
    item = _list_item(seller)
    documents = sorted(
        seller.kyc_documents, key=lambda doc: doc.uploaded_at or datetime.min
    )
    return AdminSellerDetailResponse(
        **item.model_dump(),
        description=seller.description,
        contact_email=seller.contact_email,
        contact_phone=seller.contact_phone,
        website_url=seller.website_url,
        store_state_id=seller.store_state_id,
        store_address=seller.store_address,
        onboarding_completed_at=seller.onboarding_completed_at,
        status_reason=seller.status_reason,
        identity=seller_service.identity_payload(seller),
        documents=documents,
        history=seller.status_history,
    )


def _audit(db: Session, admin_id, seller: StoreProfile, action: str, reason=None):
    try:
        db.add(
            AuditLog(
                admin_id=UUID(str(admin_id)),
                target_id=seller.id,
                action=f"seller_{action}",
                details=reason or seller.business_name,
            )
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        admin_logger.warning(f"Seller audit log failed: {exc}")


@router.get("", response_model=AdminSellerListResponse)
def list_sellers(
    account_status: Optional[str] = Query(None),
    kyc_status: Optional[str] = Query(None),
    seller_type: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    rows, total = seller_service.list_sellers(
        db,
        account_status=account_status,
        kyc_status=kyc_status,
        seller_type=seller_type,
        search=search,
        page=page,
        limit=limit,
    )
    return AdminSellerListResponse(
        items=[_list_item(seller) for seller in rows],
        total=total,
        page=page,
        limit=limit,
    )


@router.get("/{seller_id}", response_model=AdminSellerDetailResponse)
def get_seller(
    seller_id: UUID,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    return _detail(db, seller_id)


@router.get(
    "/{seller_id}/documents", response_model=List[SellerKycDocumentResponse]
)
def list_seller_documents(
    seller_id: UUID,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller = seller_service.get_seller(db, seller_id)
    return sorted(
        seller.kyc_documents, key=lambda doc: doc.uploaded_at or datetime.min
    )


@router.get("/{seller_id}/documents/{document_id}/download")
def download_seller_document(
    seller_id: UUID,
    document_id: UUID,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller_service.get_seller(db, seller_id)
    document = seller_service.get_document(db, seller_id, document_id)
    path = resolve_path(document.storage_key)
    return FileResponse(
        path,
        media_type=document.content_type,
        filename=document.original_filename,
    )


@router.get("/{seller_id}/identity/document")
def download_seller_identity_document(
    seller_id: UUID,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller = seller_service.get_seller(db, seller_id)
    meta = seller_service.get_identity_document(seller)
    return FileResponse(
        resolve_path(meta["storage_key"]),
        media_type=meta["content_type"],
        filename=meta["filename"],
    )


@router.get(
    "/{seller_id}/history", response_model=List[SellerStatusHistoryResponse]
)
def get_seller_history(
    seller_id: UUID,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller = seller_service.get_seller(db, seller_id)
    return seller.status_history


@router.post("/{seller_id}/approve", response_model=AdminSellerDetailResponse)
def approve_seller(
    seller_id: UUID,
    body: Optional[AdminSellerActionRequest] = None,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller = seller_service.get_seller(db, seller_id)
    seller_service.approve(db, seller, admin["id"], body.reason if body else None)
    _audit(db, admin["id"], seller, "approved", body.reason if body else None)
    return _detail(db, seller_id)


@router.post("/{seller_id}/reject", response_model=AdminSellerDetailResponse)
def reject_seller(
    seller_id: UUID,
    body: AdminSellerActionRequest,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller = seller_service.get_seller(db, seller_id)
    seller_service.reject(db, seller, admin["id"], body.reason)
    _audit(db, admin["id"], seller, "rejected", body.reason)
    return _detail(db, seller_id)


@router.post("/{seller_id}/suspend", response_model=AdminSellerDetailResponse)
def suspend_seller(
    seller_id: UUID,
    body: AdminSellerActionRequest,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller = seller_service.get_seller(db, seller_id)
    seller_service.suspend(db, seller, admin["id"], body.reason)
    _audit(db, admin["id"], seller, "suspended", body.reason)
    return _detail(db, seller_id)


@router.post("/{seller_id}/ban", response_model=AdminSellerDetailResponse)
def ban_seller(
    seller_id: UUID,
    body: AdminSellerActionRequest,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller = seller_service.get_seller(db, seller_id)
    seller_service.ban(db, seller, admin["id"], body.reason)
    _audit(db, admin["id"], seller, "banned", body.reason)
    return _detail(db, seller_id)


@router.post("/{seller_id}/reinstate", response_model=AdminSellerDetailResponse)
def reinstate_seller(
    seller_id: UUID,
    body: Optional[AdminSellerActionRequest] = None,
    admin=Depends(role_required(["admin"])),
    db: Session = Depends(get_db),
):
    seller = seller_service.get_seller(db, seller_id)
    seller_service.reinstate(
        db, seller, admin["id"], body.reason if body else None
    )
    _audit(
        db, admin["id"], seller, "reinstated", body.reason if body else None
    )
    return _detail(db, seller_id)
