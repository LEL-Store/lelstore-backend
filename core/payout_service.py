"""Phase 9: seller payout accounts and payouts.

Decided 2026-12-15:
- Sellers request a payout; an admin approves it before any money moves.
- Minimum payout is an admin setting (default ₦1,000).
- Flutterwave's transfer fee is deducted from the payout and shown up front;
  LEL adds no fee of its own.
- No withdrawal while the available balance is not positive.
- A new or changed bank account must be confirmed with the bank and the
  seller's password; after a *change*, payouts pause for 48 hours.
- If the bank's account name does not match the seller, an admin reviews it.

Ledger: requesting moves the amount available -> payout_processing;
success moves it payout_processing -> paid_out; failure/rejection moves it
back to available. Transfers are mocked unless PAYOUT_TRANSFERS_ENABLED.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from core.auth import verify_password
from core.flutterwave_service import flutterwave_service
from core.logging_config import get_logger
from core.model import Profile, SellerPayout, SellerPayoutAccount, StoreProfile, User
from core.payment_validation import money
from core.seller_ledger import finance_settings, ledger_service

logger = get_logger(__name__)

ACCOUNT_CHANGE_PAUSE = timedelta(hours=48)
ACTIVE_ACCOUNT_STATUSES = ("verified", "needs_review")
NAME_STOPWORDS = {"ltd", "limited", "enterprise", "enterprises", "ventures", "nig", "nigeria", "and", "the", "co", "company", "store", "stores"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _tokens(name: Optional[str]) -> set:
    words = re.findall(r"[a-z]+", (name or "").lower())
    return {w for w in words if len(w) > 1 and w not in NAME_STOPWORDS}


def names_match(account_name: str, *candidates: Optional[str]) -> bool:
    """True when the bank's account name shares at least two meaningful words
    with the seller's business or personal name (or all of a one-word name)."""
    account = _tokens(account_name)
    for candidate in candidates:
        words = _tokens(candidate)
        if not words or not account:
            continue
        common = account & words
        if len(common) >= 2 or (len(common) == 1 and (len(words) == 1 or len(account) == 1)):
            return True
    return False


class PayoutService:
    # ---------------- accounts ----------------
    def active_account(self, db: Session, seller_id) -> Optional[SellerPayoutAccount]:
        return (
            db.query(SellerPayoutAccount)
            .filter(
                SellerPayoutAccount.seller_id == seller_id,
                SellerPayoutAccount.status.in_(ACTIVE_ACCOUNT_STATUSES),
            )
            .order_by(SellerPayoutAccount.created_at.desc())
            .first()
        )

    def resolve(self, bank_code: str, account_number: str) -> Dict[str, str]:
        if not re.fullmatch(r"\d{10}", account_number or ""):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Account number must be 10 digits")
        if not re.fullmatch(r"[0-9A-Za-z]{2,10}", bank_code or ""):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose a bank")
        try:
            return flutterwave_service.resolve_account(account_number, bank_code)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))

    def set_account(
        self, db: Session, seller: StoreProfile, *, bank_code: str, account_number: str, password: str
    ) -> SellerPayoutAccount:
        user = db.query(User).filter(User.id == seller.user_id).first()
        if user is None or not user.hashed_password:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Set a password on your account before adding a payout account",
            )
        if not password or not verify_password(password, user.hashed_password):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Password is incorrect")

        resolved = self.resolve(bank_code, account_number)
        bank_name = next(
            (b["name"] for b in self.banks() if str(b["code"]) == str(bank_code)), None
        )
        profile = db.query(Profile).filter(Profile.id == seller.user_id).first()
        match = names_match(resolved["account_name"], seller.business_name, profile.name if profile else None)

        db.query(StoreProfile).filter(StoreProfile.id == seller.id).with_for_update().first()
        previous = (
            db.query(SellerPayoutAccount)
            .filter(
                SellerPayoutAccount.seller_id == seller.id,
                SellerPayoutAccount.status.in_(ACTIVE_ACCOUNT_STATUSES),
            )
            .all()
        )
        for old in previous:
            old.status = "replaced"
        now = _now()
        account = SellerPayoutAccount(
            seller_id=seller.id,
            bank_code=bank_code,
            bank_name=bank_name,
            account_number=account_number,
            account_name=resolved["account_name"],
            name_matches=match,
            status="verified" if match else "needs_review",
            payouts_allowed_from=now + ACCOUNT_CHANGE_PAUSE if previous else now,
        )
        db.add(account)
        db.flush()
        from core.seller_notifications import defer, payout_account_changed

        defer(db, payout_account_changed, account.id)
        db.commit()
        db.refresh(account)
        if not match:
            self._notify_admins(
                db, "Payout account needs review",
                f"{seller.business_name}'s bank account name ({account.account_name}) does not match their store.",
                {"seller_id": str(seller.id), "payout_account_id": str(account.id)},
            )
        return account

    def review_account(self, db: Session, account_id, admin_id, *, approve: bool, note: Optional[str]) -> SellerPayoutAccount:
        account = (
            db.query(SellerPayoutAccount)
            .filter(SellerPayoutAccount.id == account_id)
            .with_for_update()
            .first()
        )
        if account is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Payout account not found")
        if account.status != "needs_review":
            raise HTTPException(status.HTTP_409_CONFLICT, f"Account is {account.status}, not awaiting review")
        if not approve and not (note or "").strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A reason is required")
        account.status = "verified" if approve else "rejected"
        account.review_note = (note or "").strip() or None
        account.reviewed_by_user_id = admin_id
        account.reviewed_at = _now()
        from core.seller_notifications import defer, payout_account_reviewed

        defer(db, payout_account_reviewed, account.id)
        db.commit()
        db.refresh(account)
        return account

    def banks(self) -> List[Dict[str, str]]:
        try:
            return flutterwave_service.list_banks()
        except Exception:
            logger.exception("Could not load bank list")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Bank list is unavailable, try again shortly")

    # ---------------- eligibility ----------------
    def blocked_reason(self, db: Session, seller: StoreProfile, balances=None) -> Optional[str]:
        if seller.account_status != "active":
            return "Your seller account is not active"
        account = self.active_account(db, seller.id)
        if account is None:
            return "Add a payout bank account first"
        if account.status == "needs_review":
            return "Your payout account is being reviewed by LEL"
        if account.payouts_allowed_from > _now():
            return "Payouts are paused for 48 hours after a bank account change"
        balances = balances or ledger_service.balances(db, seller.id)
        _, minimum = finance_settings(db)
        if balances["available"] <= 0:
            return "You have no available balance"
        if balances["available"] < minimum:
            return f"The minimum payout is ₦{minimum:,.2f}"
        return None

    # ---------------- requests ----------------
    def request_payout(self, db: Session, seller: StoreProfile, *, amount, idempotency_key: str) -> SellerPayout:
        key = (idempotency_key or "").strip()
        if not key or len(key) > 100:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A request key is required")
        existing = (
            db.query(SellerPayout)
            .filter(SellerPayout.seller_id == seller.id, SellerPayout.idempotency_key == key)
            .first()
        )
        if existing:
            return existing

        amount = Decimal(str(amount))
        if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")) or amount <= 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Enter a valid amount")

        # One payout request at a time per seller: lock the store row, then
        # re-read the balance inside the lock.
        db.query(StoreProfile).filter(StoreProfile.id == seller.id).with_for_update().populate_existing().first()
        existing = (
            db.query(SellerPayout)
            .filter(SellerPayout.seller_id == seller.id, SellerPayout.idempotency_key == key)
            .first()
        )
        if existing:
            return existing
        balances = ledger_service.balances(db, seller.id)
        reason = self.blocked_reason(db, seller, balances)
        if reason:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, reason)
        _, minimum = finance_settings(db)
        if amount < minimum:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"The minimum payout is ₦{minimum:,.2f}")
        if amount > balances["available"]:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"You can withdraw at most ₦{balances['available']:,.2f}",
            )
        try:
            fee = money(flutterwave_service.transfer_fee(amount))
        except Exception:
            logger.exception("Transfer fee lookup failed")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Could not get the transfer fee, try again shortly")
        if fee >= amount:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The amount does not cover the transfer fee")

        account = self.active_account(db, seller.id)
        payout = SellerPayout(
            seller_id=seller.id,
            payout_account_id=account.id,
            amount=money(amount),
            fee=fee,
            net_amount=money(amount - fee),
            status="requested",
            idempotency_key=key,
            reference=f"LELPO_{uuid.uuid4().hex[:16].upper()}",
        )
        db.add(payout)
        db.flush()
        ledger_service.move(
            db, seller_id=seller.id, amount=payout.amount,
            from_bucket="available", to_bucket="payout_processing", entry_type="payout",
            description=f"Payout {payout.reference} requested",
            event_key=f"payout:{payout.id}:request", payout_id=payout.id,
        )
        db.commit()
        db.refresh(payout)
        self._notify_admins(
            db, "Payout requested",
            f"{seller.business_name} requested a payout of ₦{payout.amount:,.2f}.",
            {"payout_id": str(payout.id), "seller_id": str(seller.id)},
        )
        return payout

    # ---------------- admin decisions ----------------
    def _locked(self, db: Session, payout_id) -> SellerPayout:
        payout = (
            db.query(SellerPayout)
            .filter(SellerPayout.id == payout_id)
            .with_for_update()
            .populate_existing()
            .first()
        )
        if payout is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Payout not found")
        return payout

    def approve(self, db: Session, payout_id, admin_id) -> SellerPayout:
        payout = self._locked(db, payout_id)
        if payout.status != "requested":
            raise HTTPException(status.HTTP_409_CONFLICT, f"Payout is already {payout.status}")
        account = payout.payout_account
        if account.status != "verified":
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The payout account is not verified")

        payout.status = "processing"
        payout.approved_by_user_id = admin_id
        payout.approved_at = _now()
        # Commit "processing" before calling the provider: a crash after the
        # transfer is sent can then never lead to a second transfer.
        db.commit()

        result = flutterwave_service.create_transfer(
            bank_code=account.bank_code, account_number=account.account_number,
            amount=payout.net_amount, reference=payout.reference,
            narration=f"LEL Store payout {payout.reference}",
        )
        payout = self._locked(db, payout_id)
        if result["outcome"] == "accepted":
            payout.provider_transfer_id = result.get("id")
            payout.provider_status = result.get("status")
            if str(result.get("status") or "").upper() not in ("SUCCESSFUL", "FAILED"):
                from core.seller_notifications import defer, payout_approved

                defer(db, payout_approved, payout.id)
            db.commit()
            if str(result.get("status") or "").upper() in ("SUCCESSFUL", "FAILED"):
                return self.apply_provider_status(db, payout.id, result["status"], result.get("message"))
        elif result["outcome"] == "rejected":
            return self._finish(db, payout, "failed", reason=result.get("message") or "Transfer was rejected")
        else:  # unknown: never retry blindly
            payout.provider_status = "unknown"
            payout.failure_reason = (
                "No answer from Flutterwave. Check the transfer in the Flutterwave dashboard "
                "and reconcile this payout; do not approve a new one for the same money."
            )
            db.commit()
            db.refresh(payout)
            self._notify_admins(
                db,
                "Payout transfer needs review",
                (
                    f"Payout {payout.reference} of ₦{payout.net_amount:,.2f} received no "
                    "clear answer from Flutterwave. Check the dashboard and reconcile it; "
                    "do not approve another payout for the same money."
                ),
                {
                    "payout_id": str(payout.id),
                    "seller_id": str(payout.seller_id),
                    "amount": float(payout.amount),
                    "status": "processing",
                    "provider_status": "unknown",
                },
            )
            return payout
        db.refresh(payout)
        return payout

    def reject(self, db: Session, payout_id, admin_id, reason: str) -> SellerPayout:
        if not (reason or "").strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A reason is required")
        payout = self._locked(db, payout_id)
        if payout.status != "requested":
            raise HTTPException(status.HTTP_409_CONFLICT, f"Payout is already {payout.status}")
        payout.approved_by_user_id = admin_id
        return self._finish(db, payout, "rejected", reason=reason.strip())

    def recheck(self, db: Session, payout_id) -> SellerPayout:
        payout = self._locked(db, payout_id)
        if payout.status != "processing":
            return payout
        if not payout.provider_transfer_id:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "This transfer has no Flutterwave id; reconcile it manually from the dashboard",
            )
        db.commit()
        info = flutterwave_service.get_transfer(payout.provider_transfer_id)
        return self.apply_provider_status(db, payout_id, info.get("status"), info.get("complete_message"))

    def reconcile(self, db: Session, payout_id, admin_id, *, outcome: str, note: str) -> SellerPayout:
        """Manual outcome for a processing payout, after checking Flutterwave."""
        if outcome not in ("paid", "failed"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Outcome must be paid or failed")
        if not (note or "").strip():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "A note is required")
        payout = self._locked(db, payout_id)
        if payout.status != "processing":
            raise HTTPException(status.HTTP_409_CONFLICT, f"Payout is already {payout.status}")
        return self._finish(db, payout, outcome, reason=f"Reconciled by admin: {note.strip()}", user_id=admin_id)

    def apply_provider_status(self, db: Session, payout_id, provider_status, message=None) -> SellerPayout:
        payout = self._locked(db, payout_id)
        provider_status = str(provider_status or "").upper()
        if payout.status != "processing":
            db.commit()
            return payout
        payout.provider_status = provider_status or payout.provider_status
        if provider_status == "SUCCESSFUL":
            return self._finish(db, payout, "paid")
        if provider_status == "FAILED":
            return self._finish(db, payout, "failed", reason=message or "Transfer failed")
        db.commit()
        return payout

    def handle_transfer_webhook(self, db: Session, data: Dict) -> Dict[str, str]:
        reference = (data or {}).get("reference")
        payout = db.query(SellerPayout).filter(SellerPayout.reference == reference).first() if reference else None
        if payout is None:
            return {"status": "ignored", "reason": "payout_not_found"}
        # Never trust the webhook body: ask Flutterwave for the status.
        transfer_id = payout.provider_transfer_id or str(data.get("id") or "")
        if not transfer_id:
            return {"status": "ignored", "reason": "no_transfer_id"}
        if not payout.provider_transfer_id:
            payout.provider_transfer_id = transfer_id
            db.commit()
        info = flutterwave_service.get_transfer(transfer_id)
        if info.get("reference") and info["reference"] != payout.reference:
            return {"status": "ignored", "reason": "reference_mismatch"}
        self.apply_provider_status(db, payout.id, info.get("status"), info.get("complete_message"))
        return {"status": "success"}

    def _finish(self, db: Session, payout: SellerPayout, outcome: str, *, reason=None, user_id=None) -> SellerPayout:
        payout.status = outcome
        payout.completed_at = _now()
        if outcome == "paid":
            ledger_service.move(
                db, seller_id=payout.seller_id, amount=payout.amount,
                from_bucket="payout_processing", to_bucket="paid_out", entry_type="payout_paid",
                description=f"Payout {payout.reference} sent (₦{payout.net_amount:,.2f} after ₦{payout.fee:,.2f} transfer fee)",
                event_key=f"payout:{payout.id}:paid", payout_id=payout.id, user_id=user_id,
            )
        else:
            payout.failure_reason = reason
            ledger_service.move(
                db, seller_id=payout.seller_id, amount=payout.amount,
                from_bucket="payout_processing", to_bucket="available", entry_type="payout_reversal",
                description=f"Payout {payout.reference} {outcome}: {reason}",
                event_key=f"payout:{payout.id}:return", payout_id=payout.id, user_id=user_id,
            )
        db.commit()
        db.refresh(payout)
        self._notify_seller(db, payout)
        if outcome in ("failed", "rejected"):
            seller = db.query(StoreProfile).filter(StoreProfile.id == payout.seller_id).first()
            seller_name = seller.business_name if seller else "A seller"
            if outcome == "failed":
                title = "Payout failed"
                message = (
                    f"Payout {payout.reference} of ₦{payout.amount:,.2f} for {seller_name} "
                    f"failed and was returned to their available balance: "
                    f"{payout.failure_reason or 'provider error'}"
                )
            else:
                title = "Payout rejected"
                message = (
                    f"Payout {payout.reference} of ₦{payout.amount:,.2f} for {seller_name} "
                    f"was rejected: {payout.failure_reason}"
                )
            self._notify_admins(
                db,
                title,
                message,
                {
                    "payout_id": str(payout.id),
                    "seller_id": str(payout.seller_id),
                    "amount": float(payout.amount),
                    "status": outcome,
                    "reason": payout.failure_reason,
                },
            )
        return payout

    # ---------------- notifications ----------------
    def _notify_seller(self, db: Session, payout: SellerPayout) -> None:
        from core.notifications_service import create_notification

        seller = db.query(StoreProfile).filter(StoreProfile.id == payout.seller_id).first()
        if seller is None or seller.user_id is None:
            return
        messages = {
            "paid": f"Your payout of ₦{payout.net_amount:,.2f} has been sent to your bank.",
            "failed": (
                f"Your payout of ₦{payout.amount:,.2f} failed "
                f"({payout.failure_reason or 'provider error'}) and is back in your available balance."
            ),
            "rejected": f"Your payout of ₦{payout.amount:,.2f} was declined: {payout.failure_reason}",
        }
        try:
            create_notification(db, {
                "user_id": str(seller.user_id),
                "type": "payment_successful" if payout.status == "paid" else "payment_failed",
                "preference_group": "payment_updates",
                "critical": True,
                "title": "Payout update",
                "message": messages.get(payout.status, "Your payout was updated."),
                "channels": ["in_app", "email"],
                "data": {"payout_id": str(payout.id), "status": payout.status},
            })
        except Exception:
            logger.exception("Non-fatal: payout notification failed")
            db.rollback()

    def _notify_admins(self, db: Session, title: str, message: str, data: Dict) -> None:
        from core.system_settings_service import system_settings_service

        try:
            system_settings_service.notify_admins(
                db, event_key="system_alert", title=title, message=message, data=data, priority="high",
            )
        except Exception:
            logger.exception("Non-fatal: admin notification failed")
            db.rollback()


payout_service = PayoutService()
