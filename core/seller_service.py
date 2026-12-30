"""Seller KYC and approval workflow.

Document requirements are admin-configured (`SellerKycRequirement`), exactly
like financing document requirements. This service owns the state machine:

    pending -> active -> suspended -> active
    pending -> rejected -> pending (after fixes/resubmission)
    any     -> banned

KYC status is `pending` before review, then `approved` or `rejected`. The
`application_submitted_at` timestamp distinguishes a seller who has not
submitted yet (`pending`, no timestamp) from one under review (`pending`, with
a timestamp). A rejected seller can resubmit after correcting documents.
"""

from datetime import date, datetime
from typing import List, Optional, Tuple
from uuid import UUID

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from core.kyc_storage import delete_file, save_upload
from core.model import (
    Profile,
    SellerKycDocument,
    SellerKycRequirement,
    SellerStatusHistory,
    StoreProfile,
    User,
)
from core.notifications_service import create_notification
from core.seller_onboarding_service import seller_onboarding_service
from core.system_settings_service import system_settings_service
from schemas.seller import (
    SellerKycRequirementCreate,
    SellerKycRequirementUpdate,
)

# Account states in which KYC documents are editable.
EDITABLE_ACCOUNT_STATUSES = ("pending", "rejected")
EDITABLE_KYC_STATUSES = ("pending", "rejected")
IDENTITY_MAX_FILE_MB = 5
ID_TYPES = ("nin", "passport", "drivers_license", "voter_id")


def _awaiting_review(seller: StoreProfile) -> bool:
    """True once a pending application has actually been submitted."""
    return seller.kyc_status == "pending" and seller.application_submitted_at is not None


def _identity_complete(seller: StoreProfile) -> bool:
    """True once all required identity fields and the ID document are saved."""
    return bool(
        (seller.full_legal_name or "").strip()
        and seller.date_of_birth is not None
        and (seller.id_type or "").strip()
        and (seller.id_number or "").strip()
        and seller.identity_document_storage_key
    )


class SellerService:
    # ---------------- Requirement catalog (admin-configured) ----------------

    def list_all_requirements(self, db: Session) -> List[SellerKycRequirement]:
        return (
            db.query(SellerKycRequirement)
            .order_by(
                SellerKycRequirement.display_order.asc(),
                SellerKycRequirement.created_at.asc(),
            )
            .all()
        )

    def list_active_requirements(
        self, db: Session, seller_type: Optional[str] = None
    ) -> List[SellerKycRequirement]:
        query = db.query(SellerKycRequirement).filter(
            SellerKycRequirement.is_active.is_(True)
        )
        if seller_type:
            query = query.filter(
                or_(
                    SellerKycRequirement.seller_type.is_(None),
                    SellerKycRequirement.seller_type == seller_type,
                )
            )
        else:
            query = query.filter(SellerKycRequirement.seller_type.is_(None))
        return query.order_by(
            SellerKycRequirement.display_order.asc(),
            SellerKycRequirement.created_at.asc(),
        ).all()

    def create_requirement(
        self, db: Session, data: SellerKycRequirementCreate
    ) -> SellerKycRequirement:
        payload = data.model_dump()
        if payload.get("seller_type") is not None:
            payload["seller_type"] = payload["seller_type"].value
        requirement = SellerKycRequirement(**payload)
        db.add(requirement)
        db.commit()
        db.refresh(requirement)
        return requirement

    def update_requirement(
        self,
        db: Session,
        requirement_id: UUID,
        data: SellerKycRequirementUpdate,
    ) -> SellerKycRequirement:
        requirement = (
            db.query(SellerKycRequirement)
            .filter(SellerKycRequirement.id == requirement_id)
            .first()
        )
        if not requirement:
            raise HTTPException(status_code=404, detail="KYC requirement not found")
        updates = data.model_dump(exclude_unset=True)
        if "seller_type" in updates and updates["seller_type"] is not None:
            updates["seller_type"] = updates["seller_type"].value
        for field, value in updates.items():
            setattr(requirement, field, value)
        db.commit()
        db.refresh(requirement)
        return requirement

    def set_requirement_active(
        self, db: Session, requirement_id: UUID, is_active: bool
    ) -> SellerKycRequirement:
        requirement = (
            db.query(SellerKycRequirement)
            .filter(SellerKycRequirement.id == requirement_id)
            .first()
        )
        if not requirement:
            raise HTTPException(status_code=404, detail="KYC requirement not found")
        requirement.is_active = is_active
        db.commit()
        db.refresh(requirement)
        return requirement

    # ---------------- Seller-facing KYC ----------------

    def list_documents(
        self, db: Session, seller_id: UUID
    ) -> List[SellerKycDocument]:
        return (
            db.query(SellerKycDocument)
            .options(joinedload(SellerKycDocument.requirement))
            .filter(SellerKycDocument.seller_id == seller_id)
            .order_by(SellerKycDocument.uploaded_at.asc())
            .all()
        )

    def _documents_by_requirement(
        self, documents: List[SellerKycDocument]
    ) -> dict:
        grouped: dict = {}
        for document in documents:
            grouped.setdefault(document.requirement_id, []).append(document)
        return grouped

    def _satisfied(self, documents: List[SellerKycDocument]) -> bool:
        return any(doc.status != "rejected" for doc in documents)

    def missing_required(
        self, db: Session, seller: StoreProfile
    ) -> List[str]:
        requirements = self.list_active_requirements(db, seller.seller_type)
        documents = self.list_documents(db, seller.id)
        grouped = self._documents_by_requirement(documents)
        return [
            requirement.name
            for requirement in requirements
            if requirement.is_required
            and not self._satisfied(grouped.get(requirement.id, []))
        ]

    def overview(self, db: Session, seller: StoreProfile) -> dict:
        requirements = self.list_active_requirements(db, seller.seller_type)
        documents = self.list_documents(db, seller.id)
        grouped = self._documents_by_requirement(documents)

        items = []
        missing = []
        for requirement in requirements:
            docs = grouped.get(requirement.id, [])
            satisfied = self._satisfied(docs)
            items.append(
                {
                    "requirement": requirement,
                    "documents": docs,
                    "satisfied": satisfied,
                }
            )
            if requirement.is_required and not satisfied:
                missing.append(requirement.name)

        can_submit = (
            seller_onboarding_service.is_complete(seller)
            and _identity_complete(seller)
            and seller.account_status in EDITABLE_ACCOUNT_STATUSES
            and seller.kyc_status in EDITABLE_KYC_STATUSES
            and not _awaiting_review(seller)
            and bool(requirements)
            and not missing
        )

        return {
            "account_status": seller.account_status,
            "kyc_status": seller.kyc_status,
            "application_submitted_at": seller.application_submitted_at,
            "onboarding_complete": seller_onboarding_service.is_complete(seller),
            "missing_onboarding_fields": seller_onboarding_service.missing_fields(
                seller
            ),
            "requirements": items,
            "missing_required": missing,
            "can_submit": can_submit,
            "identity": self.identity_payload(seller),
        }

    # ---------------- Identity details (Step 6) ----------------

    def identity_payload(self, seller: StoreProfile) -> dict:
        document = None
        if seller.identity_document_storage_key:
            document = {
                "original_filename": seller.identity_document_filename or "",
                "content_type": seller.identity_document_content_type or "",
                "size_bytes": int(seller.identity_document_size_bytes or 0),
                "uploaded_at": seller.identity_document_uploaded_at,
            }
        complete = _identity_complete(seller)
        return {
            "full_legal_name": seller.full_legal_name,
            "date_of_birth": seller.date_of_birth,
            "id_type": seller.id_type,
            "id_number": seller.id_number,
            "document": document,
            "complete": complete,
        }

    def update_identity(
        self,
        db: Session,
        seller: StoreProfile,
        *,
        full_legal_name: str,
        date_of_birth: date,
        id_type: str,
        id_number: str,
        upload: Optional[UploadFile] = None,
    ) -> StoreProfile:
        self._assert_documents_editable(seller)
        full_legal_name = (full_legal_name or "").strip()
        if not full_legal_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Full legal name is required",
            )
        id_type = (id_type or "").strip().lower()
        if id_type not in ID_TYPES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Choose a valid ID type",
            )
        id_number = (id_number or "").strip()
        if not id_number:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="ID number is required",
            )
        if date_of_birth and date_of_birth > datetime.utcnow().date():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Date of birth cannot be in the future",
            )

        old_key = seller.identity_document_storage_key
        if upload is None and not old_key:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Identity document is required",
            )
        new_key = None
        if upload is not None:
            metadata = save_upload(
                seller.id, upload, max_mb=IDENTITY_MAX_FILE_MB
            )
            new_key = metadata["storage_key"]
            seller.identity_document_storage_key = metadata["storage_key"]
            seller.identity_document_filename = metadata["original_filename"]
            seller.identity_document_content_type = metadata["content_type"]
            seller.identity_document_size_bytes = metadata["size_bytes"]
            seller.identity_document_uploaded_at = datetime.utcnow()

        seller.full_legal_name = full_legal_name
        seller.date_of_birth = date_of_birth
        seller.id_type = id_type
        seller.id_number = id_number
        try:
            db.commit()
            db.refresh(seller)
        except Exception:
            db.rollback()
            if new_key:
                delete_file(new_key)
            raise
        if new_key and old_key and old_key != new_key:
            delete_file(old_key)
        return seller

    def get_identity_document(self, seller: StoreProfile) -> dict:
        if not seller.identity_document_storage_key:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No identity document uploaded",
            )
        return {
            "storage_key": seller.identity_document_storage_key,
            "filename": seller.identity_document_filename or "identity-document",
            "content_type": seller.identity_document_content_type or "application/octet-stream",
        }

    def _get_requirement_for_seller(
        self, db: Session, seller: StoreProfile, requirement_id: UUID
    ) -> SellerKycRequirement:
        requirement = (
            db.query(SellerKycRequirement)
            .filter(
                SellerKycRequirement.id == requirement_id,
                SellerKycRequirement.is_active.is_(True),
                or_(
                    SellerKycRequirement.seller_type.is_(None),
                    SellerKycRequirement.seller_type == seller.seller_type,
                ),
            )
            .first()
        )
        if not requirement:
            raise HTTPException(
                status_code=404, detail="KYC requirement not found"
            )
        return requirement

    def _assert_documents_editable(self, seller: StoreProfile) -> None:
        if _awaiting_review(seller):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="KYC is under review and cannot be edited",
            )
        if (
            seller.account_status not in EDITABLE_ACCOUNT_STATUSES
            or seller.kyc_status not in EDITABLE_KYC_STATUSES
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="KYC can no longer be edited for this account",
            )

    def add_document(
        self,
        db: Session,
        seller: StoreProfile,
        requirement_id: UUID,
        upload: UploadFile,
    ) -> SellerKycDocument:
        self._assert_documents_editable(seller)
        self._get_requirement_for_seller(db, seller, requirement_id)

        metadata = save_upload(seller.id, upload)
        document = SellerKycDocument(
            seller_id=seller.id,
            requirement_id=requirement_id,
            status="pending",
            **metadata,
        )
        try:
            db.add(document)
            db.commit()
            db.refresh(document)
        except Exception:
            db.rollback()
            delete_file(metadata["storage_key"])
            raise
        return document

    def get_document(
        self, db: Session, seller_id: UUID, document_id: UUID
    ) -> SellerKycDocument:
        document = (
            db.query(SellerKycDocument)
            .options(joinedload(SellerKycDocument.requirement))
            .filter(
                SellerKycDocument.id == document_id,
                SellerKycDocument.seller_id == seller_id,
            )
            .first()
        )
        if not document:
            raise HTTPException(status_code=404, detail="Document not found")
        return document

    def delete_document(
        self, db: Session, seller: StoreProfile, document_id: UUID
    ) -> None:
        self._assert_documents_editable(seller)
        document = self.get_document(db, seller.id, document_id)
        storage_key = document.storage_key
        db.delete(document)
        db.commit()
        delete_file(storage_key)

    # ---------------- Seller submission ----------------

    def submit_application(
        self, db: Session, seller: StoreProfile, user_id
    ) -> StoreProfile:
        system_settings_service.require_verified_email_for_user(
            db, user_id, "submit seller KYC"
        )

        if _awaiting_review(seller):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Your KYC is already under review",
            )
        if seller.kyc_status == "approved" or seller.account_status == "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Your seller account is already approved",
            )
        if seller.account_status not in EDITABLE_ACCOUNT_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This seller account cannot submit KYC",
            )

        seller_onboarding_service.require_complete(
            seller,
            status_code=status.HTTP_400_BAD_REQUEST,
            action="submit KYC",
        )

        if not _identity_complete(seller):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Complete your identity details before submitting KYC",
            )

        requirements = self.list_active_requirements(db, seller.seller_type)
        if not requirements:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="KYC requirements are not configured yet. Please contact support.",
            )

        missing = self.missing_required(db, seller)
        if missing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing required documents: " + ", ".join(missing),
            )

        from_account = seller.account_status
        from_kyc = seller.kyc_status
        seller.account_status = "pending"
        seller.kyc_status = "pending"
        seller.application_submitted_at = datetime.utcnow()
        seller.status_reason = None
        self._record_history(
            db,
            seller,
            actor_id=seller.user_id,
            action="submitted",
            from_account_status=from_account,
            to_account_status=seller.account_status,
            from_kyc_status=from_kyc,
            to_kyc_status=seller.kyc_status,
        )
        db.commit()
        db.refresh(seller)

        self._notify_seller(
            db,
            seller,
            "KYC Submitted",
            "Your seller verification documents were submitted and are under review.",
        )
        try:
            system_settings_service.notify_admins(
                db=db,
                event_key="system_alert",
                title="New Seller Application",
                message=f"{seller.business_name} submitted seller KYC for review.",
                data={"seller_id": str(seller.id)},
                channels=["in_app"],
            )
        except Exception:
            pass

        return seller

    # ---------------- Admin decisions ----------------

    def _require_reason(self, reason: Optional[str]) -> str:
        reason = (reason or "").strip()
        if not reason:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A reason is required for this action",
            )
        return reason

    def approve(
        self, db: Session, seller: StoreProfile, admin_id, reason: Optional[str] = None
    ) -> StoreProfile:
        if not _awaiting_review(seller) or seller.account_status != "pending":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only a submitted application can be approved",
            )

        seller_onboarding_service.require_complete(
            seller,
            status_code=status.HTTP_409_CONFLICT,
            action="approve this seller",
        )

        from_account, from_kyc = seller.account_status, seller.kyc_status
        now = datetime.utcnow()
        seller.account_status = "active"
        seller.kyc_status = "approved"
        seller.approved_by = UUID(str(admin_id)) if admin_id else None
        seller.approved_at = now
        seller.status_reason = None

        self._review_documents(db, seller, admin_id, "approved", None, now)
        self._record_history(
            db,
            seller,
            actor_id=admin_id,
            action="approved",
            from_account_status=from_account,
            to_account_status=seller.account_status,
            from_kyc_status=from_kyc,
            to_kyc_status=seller.kyc_status,
            reason=reason,
        )
        db.commit()
        db.refresh(seller)
        self._notify_seller(
            db,
            seller,
            "Seller Account Approved",
            "Your seller account has been approved. You can now publish listings.",
        )
        return seller

    def reject(
        self, db: Session, seller: StoreProfile, admin_id, reason: str
    ) -> StoreProfile:
        reason = self._require_reason(reason)
        if not _awaiting_review(seller):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only a submitted application can be rejected",
            )

        from_account, from_kyc = seller.account_status, seller.kyc_status
        now = datetime.utcnow()
        seller.account_status = "rejected"
        seller.kyc_status = "rejected"
        seller.status_reason = reason

        self._review_documents(db, seller, admin_id, "rejected", reason, now)
        self._record_history(
            db,
            seller,
            actor_id=admin_id,
            action="rejected",
            from_account_status=from_account,
            to_account_status=seller.account_status,
            from_kyc_status=from_kyc,
            to_kyc_status=seller.kyc_status,
            reason=reason,
        )
        db.commit()
        db.refresh(seller)
        self._notify_seller(
            db,
            seller,
            "Seller Application Rejected",
            f"Your seller application was rejected. Reason: {reason}",
        )
        return seller

    def suspend(
        self, db: Session, seller: StoreProfile, admin_id, reason: str
    ) -> StoreProfile:
        reason = self._require_reason(reason)
        if seller.account_status != "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only an active seller can be suspended",
            )

        from_account = seller.account_status
        seller.account_status = "suspended"
        seller.status_reason = reason
        self._record_history(
            db,
            seller,
            actor_id=admin_id,
            action="suspended",
            from_account_status=from_account,
            to_account_status=seller.account_status,
            from_kyc_status=seller.kyc_status,
            to_kyc_status=seller.kyc_status,
            reason=reason,
        )
        db.commit()
        db.refresh(seller)
        self._notify_seller(
            db,
            seller,
            "Seller Account Suspended",
            f"Your seller account was suspended. Reason: {reason}",
        )
        return seller

    def ban(
        self, db: Session, seller: StoreProfile, admin_id, reason: str
    ) -> StoreProfile:
        reason = self._require_reason(reason)
        if seller.account_status == "banned":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Seller is already banned",
            )

        from_account = seller.account_status
        seller.account_status = "banned"
        seller.status_reason = reason
        self._record_history(
            db,
            seller,
            actor_id=admin_id,
            action="banned",
            from_account_status=from_account,
            to_account_status=seller.account_status,
            from_kyc_status=seller.kyc_status,
            to_kyc_status=seller.kyc_status,
            reason=reason,
        )
        db.commit()
        db.refresh(seller)
        self._notify_seller(
            db,
            seller,
            "Seller Account Banned",
            f"Your seller account was banned. Reason: {reason}",
        )
        return seller

    def reinstate(
        self, db: Session, seller: StoreProfile, admin_id, reason: Optional[str] = None
    ) -> StoreProfile:
        if seller.account_status != "suspended":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only a suspended seller can be reinstated",
            )
        if seller.kyc_status != "approved":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="KYC must be approved before reinstatement",
            )

        from_account = seller.account_status
        seller.account_status = "active"
        seller.status_reason = None
        self._record_history(
            db,
            seller,
            actor_id=admin_id,
            action="reinstated",
            from_account_status=from_account,
            to_account_status=seller.account_status,
            from_kyc_status=seller.kyc_status,
            to_kyc_status=seller.kyc_status,
            reason=reason,
        )
        db.commit()
        db.refresh(seller)
        self._notify_seller(
            db,
            seller,
            "Seller Account Reinstated",
            "Your seller account has been reinstated.",
        )
        return seller

    # ---------------- Admin listing ----------------

    def list_sellers(
        self,
        db: Session,
        *,
        account_status: Optional[str] = None,
        kyc_status: Optional[str] = None,
        seller_type: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        limit: int = 20,
    ) -> Tuple[List[StoreProfile], int]:
        query = (
            db.query(StoreProfile)
            .options(
                joinedload(StoreProfile.user).joinedload(User.profile),
                joinedload(StoreProfile.store_state),
            )
            .outerjoin(User, StoreProfile.user_id == User.id)
            .outerjoin(Profile, Profile.id == User.id)
            .filter(StoreProfile.is_main_store.is_(False))
        )
        if account_status:
            query = query.filter(StoreProfile.account_status == account_status)
        if kyc_status:
            query = query.filter(StoreProfile.kyc_status == kyc_status)
        if seller_type:
            query = query.filter(StoreProfile.seller_type == seller_type)
        if search:
            term = f"%{search}%"
            query = query.filter(
                or_(
                    StoreProfile.business_name.ilike(term),
                    User.email.ilike(term),
                    Profile.name.ilike(term),
                )
            )

        total = query.count()
        rows = (
            query.order_by(
                StoreProfile.application_submitted_at.desc().nullslast(),
                StoreProfile.created_at.desc(),
            )
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )
        return rows, total

    def get_seller(self, db: Session, seller_id: UUID) -> StoreProfile:
        seller = (
            db.query(StoreProfile)
            .options(
                joinedload(StoreProfile.user).joinedload(User.profile),
                joinedload(StoreProfile.store_state),
                joinedload(StoreProfile.kyc_documents).joinedload(
                    SellerKycDocument.requirement
                ),
                joinedload(StoreProfile.status_history),
            )
            .filter(
                StoreProfile.id == seller_id,
                StoreProfile.is_main_store.is_(False),
            )
            .first()
        )
        if not seller:
            raise HTTPException(status_code=404, detail="Seller not found")
        return seller

    # ---------------- Internals ----------------

    def _review_documents(
        self,
        db: Session,
        seller: StoreProfile,
        admin_id,
        decision: str,
        notes: Optional[str],
        reviewed_at: datetime,
    ) -> None:
        reviewed_by = UUID(str(admin_id)) if admin_id else None
        for document in seller.kyc_documents:
            document.status = decision
            document.review_notes = notes
            document.reviewed_at = reviewed_at
            document.reviewed_by = reviewed_by

    def _record_history(
        self,
        db: Session,
        seller: StoreProfile,
        *,
        actor_id,
        action: str,
        from_account_status: Optional[str],
        to_account_status: Optional[str],
        from_kyc_status: Optional[str],
        to_kyc_status: Optional[str],
        reason: Optional[str] = None,
    ) -> SellerStatusHistory:
        history = SellerStatusHistory(
            seller_id=seller.id,
            actor_id=UUID(str(actor_id)) if actor_id else None,
            action=action,
            from_account_status=from_account_status,
            to_account_status=to_account_status,
            from_kyc_status=from_kyc_status,
            to_kyc_status=to_kyc_status,
            reason=reason,
        )
        db.add(history)
        return history

    def _notify_seller(
        self, db: Session, seller: StoreProfile, title: str, message: str
    ) -> None:
        if not seller.user_id:
            return
        try:
            create_notification(
                db,
                {
                    "user_id": str(seller.user_id),
                    "type": "system_announcement",
                    "title": title,
                    "message": message,
                    "priority": "medium",
                    "channels": ["in_app"],
                    # Phase 12: account / KYC status notices are always on.
                    "preference_group": "account_updates",
                    "critical": True,
                },
            )
        except Exception:
            pass


seller_service = SellerService()
