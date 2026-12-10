"""Compulsory seller onboarding: contact details and store location.

A seller signs up first, then must provide a contact email, contact phone and
store location (state, city/LGA and street address) before KYC can be
submitted, before an admin can approve the application, and before the seller
can publish or change listings and delivery coverage.

The state list comes from the existing `delivery_states` table. This is a
store location, not delivery coverage, so every configured state is selectable
even when the main store has deactivated it.
"""

import re
from datetime import datetime
from typing import List, Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from core.model import DeliveryState, StoreProfile

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

ONBOARDING_TEXT_FIELDS = (
    "contact_email",
    "contact_phone",
    "store_city",
    "store_address",
)
ONBOARDING_FIELDS = ONBOARDING_TEXT_FIELDS + ("store_state_id",)

FIELD_LABELS = {
    "contact_email": "Contact email",
    "contact_phone": "Contact phone",
    "store_state_id": "Store state",
    "store_city": "Store city/LGA",
    "store_address": "Store address",
}


def _text(value) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned or None


class SellerOnboardingService:
    def missing_fields(self, seller: StoreProfile) -> List[str]:
        missing = []
        if not _text(seller.contact_email):
            missing.append("contact_email")
        if not _text(seller.contact_phone):
            missing.append("contact_phone")
        if not seller.store_state_id:
            missing.append("store_state_id")
        if not _text(seller.store_city):
            missing.append("store_city")
        if not _text(seller.store_address):
            missing.append("store_address")
        return missing

    def is_complete(self, seller: StoreProfile) -> bool:
        return bool(
            seller.onboarding_completed_at and not self.missing_fields(seller)
        )

    def payload(self, seller: StoreProfile) -> dict:
        return {
            "contact_email": seller.contact_email,
            "contact_phone": seller.contact_phone,
            "store_state_id": seller.store_state_id,
            "store_state_name": (
                seller.store_state.state_name if seller.store_state else None
            ),
            "store_city": seller.store_city,
            "store_address": seller.store_address,
            "onboarding_complete": self.is_complete(seller),
            "onboarding_completed_at": seller.onboarding_completed_at,
            "missing_fields": self.missing_fields(seller),
        }

    def state_options(self, db: Session) -> List[dict]:
        rows = db.query(DeliveryState).order_by(DeliveryState.state_name.asc()).all()
        return [
            {
                "id": row.id,
                "state_name": row.state_name,
                "is_active": bool(row.is_active),
            }
            for row in rows
        ]

    def _state(self, db: Session, state_id: UUID) -> DeliveryState:
        state = (
            db.query(DeliveryState)
            .filter(DeliveryState.id == state_id)
            .first()
        )
        if not state:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Store state not found",
            )
        return state

    def _validate(self, updates: dict) -> None:
        email = _text(updates.get("contact_email"))
        if email is not None and not EMAIL_RE.match(email):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Enter a valid contact email address",
            )
        phone = _text(updates.get("contact_phone"))
        if phone is not None and len(phone) < 10:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Contact phone must be at least 10 characters",
            )

    def _recalculate(self, seller: StoreProfile) -> None:
        if self.missing_fields(seller):
            seller.onboarding_completed_at = None
        elif seller.onboarding_completed_at is None:
            seller.onboarding_completed_at = datetime.utcnow()

    def apply_updates(
        self,
        db: Session,
        seller: StoreProfile,
        updates: dict,
        *,
        commit: bool = True,
    ) -> StoreProfile:
        """Apply only the supplied onboarding fields and recalculate completion."""
        relevant = {key: value for key, value in updates.items() if key in ONBOARDING_FIELDS}
        if not relevant:
            return seller

        self._validate(relevant)

        for field in ONBOARDING_TEXT_FIELDS:
            if field in relevant:
                setattr(seller, field, _text(relevant[field]))

        if "store_state_id" in relevant:
            state_id = relevant["store_state_id"]
            if state_id is not None:
                self._state(db, state_id)
            seller.store_state_id = state_id

        self._recalculate(seller)
        if commit:
            db.commit()
            db.refresh(seller)
        return seller

    def complete(
        self, db: Session, seller: StoreProfile, updates: dict
    ) -> StoreProfile:
        self.apply_updates(db, seller, updates, commit=False)
        missing = self.missing_fields(seller)
        if missing:
            # Nothing is persisted until every compulsory field is present.
            db.rollback()
            labels = ", ".join(FIELD_LABELS[field] for field in missing)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Complete all onboarding fields first. Missing: {labels}",
            )
        db.commit()
        db.refresh(seller)
        return seller

    def require_complete(
        self,
        seller: StoreProfile,
        *,
        status_code: int = status.HTTP_403_FORBIDDEN,
        action: str = "do this",
    ) -> None:
        missing = self.missing_fields(seller)
        if missing or seller.onboarding_completed_at is None:
            labels = ", ".join(FIELD_LABELS[field] for field in missing)
            detail = f"Complete seller onboarding before you {action}."
            if labels:
                detail += f" Missing: {labels}."
            raise HTTPException(status_code=status_code, detail=detail)


seller_onboarding_service = SellerOnboardingService()
