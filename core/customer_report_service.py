"""Phase 10: customer reports of a product or seller (decided 2026-12-18).

- Reasons: counterfeit, prohibited, misleading, scam, offensive, other.
- One open report per customer per product / seller.
- Admins dismiss it or record that action was taken; the action itself uses
  the existing moderation tools (hide a listing, suspend a seller).
- The reporter only learns that the report was reviewed; the seller never
  sees reports or who made them.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core import case_storage
from core.config import settings
from core.logging_config import get_logger
from core.model import REPORT_REASONS, CaseEvidence, CustomerReport, Product, StoreProfile

logger = get_logger(__name__)
MAX_TEXT = 5000


class CustomerReportService:
    def create(self, db: Session, user_id, *, target_type: str, product_id=None, seller_id=None,
               reason_code: str, details: str) -> CustomerReport:
        if reason_code not in REPORT_REASONS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose a valid reason")
        details = (details or "").strip()
        if not details:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Details are required")
        if len(details) > MAX_TEXT:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Details are too long (max {MAX_TEXT} characters)")

        if target_type == "product":
            product = db.query(Product).filter(Product.id == product_id).first() if product_id else None
            if product is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Product not found")
            seller_id = product.seller_id
        elif target_type == "seller":
            seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).first() if seller_id else None
            if seller is None or seller.is_main_store:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Seller not found")
            product_id = None
        else:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Report a product or a seller")

        report = CustomerReport(
            reporter_user_id=user_id, target_type=target_type, product_id=product_id,
            seller_id=seller_id, reason_code=reason_code, details=details, status="open",
        )
        db.add(report)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "You already have an open report about this")
        db.refresh(report)
        self._notify_admins(db, report)
        return report

    def for_reporter(self, db: Session, user_id, report_id, *, lock: bool = False) -> CustomerReport:
        query = db.query(CustomerReport).filter(CustomerReport.id == report_id)
        if lock:
            query = query.with_for_update().populate_existing()
        report = query.first()
        if report is None or str(report.reporter_user_id) != str(user_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not found")
        return report

    def get(self, db: Session, report_id, *, lock: bool = False) -> CustomerReport:
        query = db.query(CustomerReport).filter(CustomerReport.id == report_id)
        if lock:
            query = query.with_for_update().populate_existing()
        report = query.first()
        if report is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not found")
        return report

    def add_evidence(self, db: Session, report: CustomerReport, user_id, upload: UploadFile) -> CaseEvidence:
        """``report`` must be locked by the caller."""
        if report.status != "open":
            raise HTTPException(status.HTTP_409_CONFLICT, "This report has already been reviewed")
        limit = int(settings.CASE_MAX_FILES_PER_PARTY)
        count = db.query(func.count(CaseEvidence.id)).filter(CaseEvidence.report_id == report.id).scalar()
        if count >= limit:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"You can attach up to {limit} files")
        meta = case_storage.save_upload(f"reports/{report.id}", upload)
        evidence = CaseEvidence(report_id=report.id, uploaded_by_user_id=user_id, uploader_role="customer", **meta)
        db.add(evidence)
        db.commit()
        db.refresh(evidence)
        return evidence

    def evidence(self, db: Session, report: CustomerReport, evidence_id) -> CaseEvidence:
        row = (
            db.query(CaseEvidence)
            .filter(CaseEvidence.id == evidence_id, CaseEvidence.report_id == report.id)
            .first()
        )
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
        return row

    def resolve(self, db: Session, report: CustomerReport, admin_id, *, outcome: str, note: str) -> CustomerReport:
        """``report`` must be locked by the caller."""
        if outcome not in ("dismissed", "action_taken"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose dismissed or action_taken")
        note = (note or "").strip()
        if not note:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A note is required")
        if report.status != "open":
            raise HTTPException(status.HTTP_409_CONFLICT, "This report has already been reviewed")
        report.status = outcome
        report.admin_note = note
        report.resolved_by_user_id = admin_id
        report.resolved_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(report)
        self._notify_reporter(db, report)
        return report

    def _notify_reporter(self, db: Session, report: CustomerReport) -> None:
        from core.notifications_service import create_notification

        if report.reporter_user_id is None:
            return
        try:
            create_notification(db, {
                "user_id": str(report.reporter_user_id),
                "type": "system_announcement",
                "title": "Report reviewed",
                "message": "Thanks for your report. Our team has reviewed it.",
                "channels": ["in_app", "email"],
                # Never the outcome or the admin's note.
                "data": {"report_id": str(report.id), "report_event": "reviewed"},
            })
        except Exception:
            logger.exception("Non-fatal: report notification failed")
            db.rollback()

    def _notify_admins(self, db: Session, report: CustomerReport) -> None:
        from core.system_settings_service import system_settings_service

        try:
            system_settings_service.notify_admins(
                db=db, event_key="dispute", title="New customer report",
                message=f"A customer reported a {report.target_type} ({report.reason_code}).",
                data={"report_id": str(report.id), "seller_id": str(report.seller_id)},
                priority="medium",
            )
        except Exception:
            logger.exception("Non-fatal: admin report notification failed")
            db.rollback()


customer_report_service = CustomerReportService()
