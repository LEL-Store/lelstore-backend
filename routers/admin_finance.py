"""Phase 9 admin: settlement settings, delivery confirmation, refunds,
payout accounts, payouts and seller ledgers. Admin only.
"""

from decimal import Decimal
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from core.auth import role_required
from core.group_refund_service import group_refund_service
from core.model import (
    Order,
    OrderFulfillmentGroup,
    OrderGroupRefund,
    SellerPayout,
    SellerPayoutAccount,
    StoreProfile,
    SystemSettings,
)
from core.payment_validation import money
from core.payout_service import payout_service
from core.seller_ledger import finance_settings, ledger_service, settlement_service
from db.session import get_db
from routers.seller_finance import balance_out, ledger_page, payout_out
from schemas.seller_finance import (
    AdjustmentRequest,
    AdminPayoutAccountResponse,
    AdminPayoutResponse,
    AdminRefundRequest,
    BalanceResponse,
    FinanceSettings,
    FinanceSettingsUpdate,
    LedgerEntryResponse,
    LedgerPage,
    NoteRequest,
    PayoutPage,
    ReasonRequest,
    ReconcileRequest,
    RefundResponse,
)

router = APIRouter()
admin_only = role_required(["admin"])


def _seller(db: Session, seller_id) -> StoreProfile:
    seller = (
        db.query(StoreProfile)
        .filter(StoreProfile.id == seller_id, StoreProfile.is_main_store.is_(False))
        .first()
    )
    if seller is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Seller not found")
    return seller


def _group(db: Session, order_id, group_id) -> OrderFulfillmentGroup:
    group = (
        db.query(OrderFulfillmentGroup)
        .filter(OrderFulfillmentGroup.id == group_id, OrderFulfillmentGroup.order_id == order_id)
        .first()
    )
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order group not found")
    return group


def _admin_payout(p: SellerPayout) -> AdminPayoutResponse:
    base = payout_out(p).model_dump()
    return AdminPayoutResponse(
        **base,
        seller_id=p.seller_id,
        seller_name=p.seller.business_name if p.seller else None,
        provider_transfer_id=p.provider_transfer_id,
    )


def _admin_account(a: SellerPayoutAccount) -> AdminPayoutAccountResponse:
    return AdminPayoutAccountResponse(
        **AdminPayoutAccountResponse.model_validate(a, from_attributes=True).model_dump(
            exclude={"seller_name"}
        ),
        seller_name=a.seller.business_name if a.seller else None,
    )


# ------------------------------------------------------------ settings
@router.get("/settings/payouts", response_model=FinanceSettings)
def get_finance_settings(db: Session = Depends(get_db), _=Depends(admin_only)):
    hold, minimum = finance_settings(db)
    return FinanceSettings(settlement_hold_days=hold, min_payout_amount=minimum)


@router.put("/settings/payouts", response_model=FinanceSettings)
def update_finance_settings(
    body: FinanceSettingsUpdate, db: Session = Depends(get_db), user=Depends(admin_only)
):
    from core.system_settings_service import system_settings_service

    row = system_settings_service.get_or_create_settings(db)
    if body.settlement_hold_days is not None:
        if not 0 <= body.settlement_hold_days <= 90:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Holding period must be 0–90 days")
        row.settlement_hold_days = body.settlement_hold_days
    if body.min_payout_amount is not None:
        amount = Decimal(str(body.min_payout_amount))
        if not amount.is_finite() or amount < 0 or amount != amount.quantize(Decimal("0.01")):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Minimum payout must be zero or more")
        row.min_payout_amount = amount
    row.updated_by_user_id = user["id"]
    db.commit()
    hold, minimum = finance_settings(db)
    return FinanceSettings(settlement_hold_days=hold, min_payout_amount=minimum)


# ------------------------------------------------------------ delivery + refunds
@router.post("/orders/{order_id}/groups/{group_id}/confirm-delivery")
def admin_confirm_delivery(
    order_id: UUID,
    group_id: UUID,
    body: NoteRequest,
    db: Session = Depends(get_db),
    user=Depends(admin_only),
):
    """For a customer who never confirms receipt: starts the holding period."""
    db.query(Order).filter(Order.id == order_id).with_for_update().first()
    group = _group(db, order_id, group_id)
    settlement = settlement_service.confirm_receipt(db, group, by="admin", user_id=user["id"], note=body.note)
    db.commit()
    return {"success": True, "data": {"status": settlement.status, "available_at": settlement.available_at}}


@router.post("/orders/{order_id}/groups/{group_id}/refunds", response_model=RefundResponse, status_code=201)
def admin_refund_group(
    order_id: UUID,
    group_id: UUID,
    body: AdminRefundRequest,
    db: Session = Depends(get_db),
    user=Depends(admin_only),
):
    """Refund all or part of one seller's items (approved by creating it)."""
    db.query(Order).filter(Order.id == order_id).with_for_update().first()
    group = _group(db, order_id, group_id)
    lines = [(str(l.order_item_id), l.quantity) for l in body.lines] if body.lines else None
    refund = group_refund_service.request(
        db, group, reason=body.reason, role="admin", user_id=user["id"],
        lines=lines, include_delivery=body.include_delivery,
    )
    db.commit()
    refund = group_refund_service.approve(db, refund.id, user["id"])
    return RefundResponse.model_validate(refund)


@router.get("/refunds")
def list_refunds(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _=Depends(admin_only),
):
    query = db.query(OrderGroupRefund)
    if status_filter:
        query = query.filter(OrderGroupRefund.status == status_filter)
    total = query.count()
    rows = query.order_by(OrderGroupRefund.created_at.desc()).offset((page - 1) * limit).limit(limit).all()
    return {"items": [RefundResponse.model_validate(r) for r in rows], "total": total, "page": page, "limit": limit}


@router.post("/refunds/{refund_id}/approve", response_model=RefundResponse)
def approve_refund(refund_id: UUID, db: Session = Depends(get_db), user=Depends(admin_only)):
    return RefundResponse.model_validate(group_refund_service.approve(db, refund_id, user["id"]))


@router.post("/refunds/{refund_id}/reject", response_model=RefundResponse)
def reject_refund(refund_id: UUID, body: ReasonRequest, db: Session = Depends(get_db), user=Depends(admin_only)):
    return RefundResponse.model_validate(group_refund_service.reject(db, refund_id, user["id"], body.reason))


# ------------------------------------------------------------ payout accounts
@router.get("/payout-accounts")
def list_payout_accounts(
    status_filter: Optional[str] = Query("needs_review", alias="status"),
    db: Session = Depends(get_db),
    _=Depends(admin_only),
):
    query = db.query(SellerPayoutAccount)
    if status_filter:
        query = query.filter(SellerPayoutAccount.status == status_filter)
    rows = query.order_by(SellerPayoutAccount.created_at.desc()).limit(200).all()
    return [_admin_account(a) for a in rows]


@router.post("/payout-accounts/{account_id}/approve", response_model=AdminPayoutAccountResponse)
def approve_payout_account(
    account_id: UUID, body: NoteRequest, db: Session = Depends(get_db), user=Depends(admin_only)
):
    account = payout_service.review_account(db, account_id, user["id"], approve=True, note=body.note)
    return _admin_account(account)


@router.post("/payout-accounts/{account_id}/reject", response_model=AdminPayoutAccountResponse)
def reject_payout_account(
    account_id: UUID, body: ReasonRequest, db: Session = Depends(get_db), user=Depends(admin_only)
):
    account = payout_service.review_account(db, account_id, user["id"], approve=False, note=body.reason)
    return _admin_account(account)


# ------------------------------------------------------------ payouts
@router.get("/payouts", response_model=PayoutPage)
def list_payouts(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _=Depends(admin_only),
):
    query = db.query(SellerPayout)
    if status_filter:
        query = query.filter(SellerPayout.status == status_filter)
    total = query.count()
    rows = query.order_by(SellerPayout.created_at.desc()).offset((page - 1) * limit).limit(limit).all()
    return PayoutPage(items=[_admin_payout(p) for p in rows], total=total, page=page, limit=limit)


@router.get("/payouts/{payout_id}", response_model=AdminPayoutResponse)
def get_payout(payout_id: UUID, db: Session = Depends(get_db), _=Depends(admin_only)):
    payout = db.query(SellerPayout).filter(SellerPayout.id == payout_id).first()
    if payout is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payout not found")
    return _admin_payout(payout)


@router.post("/payouts/{payout_id}/approve", response_model=AdminPayoutResponse)
def approve_payout(payout_id: UUID, db: Session = Depends(get_db), user=Depends(admin_only)):
    return _admin_payout(payout_service.approve(db, payout_id, user["id"]))


@router.post("/payouts/{payout_id}/reject", response_model=AdminPayoutResponse)
def reject_payout(payout_id: UUID, body: ReasonRequest, db: Session = Depends(get_db), user=Depends(admin_only)):
    return _admin_payout(payout_service.reject(db, payout_id, user["id"], body.reason))


@router.post("/payouts/{payout_id}/recheck", response_model=AdminPayoutResponse)
def recheck_payout(payout_id: UUID, db: Session = Depends(get_db), _=Depends(admin_only)):
    return _admin_payout(payout_service.recheck(db, payout_id))


@router.post("/payouts/{payout_id}/reconcile", response_model=AdminPayoutResponse)
def reconcile_payout(
    payout_id: UUID, body: ReconcileRequest, db: Session = Depends(get_db), user=Depends(admin_only)
):
    return _admin_payout(
        payout_service.reconcile(db, payout_id, user["id"], outcome=body.outcome, note=body.note)
    )


# ------------------------------------------------------------ seller ledgers
@router.get("/sellers/{seller_id}/balance", response_model=BalanceResponse)
def seller_balance(seller_id: UUID, db: Session = Depends(get_db), _=Depends(admin_only)):
    return balance_out(db, _seller(db, seller_id))


@router.get("/sellers/{seller_id}/ledger", response_model=LedgerPage)
def seller_ledger(
    seller_id: UUID,
    entry_type: Optional[str] = None,
    bucket: Optional[str] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _=Depends(admin_only),
):
    _seller(db, seller_id)
    return ledger_page(db, seller_id, entry_type=entry_type, bucket=bucket, page=page, limit=limit)


@router.post("/sellers/{seller_id}/adjustments", response_model=LedgerEntryResponse, status_code=201)
def seller_adjustment(
    seller_id: UUID, body: AdjustmentRequest, db: Session = Depends(get_db), user=Depends(admin_only)
):
    """Correct a seller's available balance (e.g. a refund finished by hand)."""
    seller = _seller(db, seller_id)
    amount = Decimal(str(body.amount))
    if not amount.is_finite() or amount == 0 or amount != amount.quantize(Decimal("0.01")):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Enter a non-zero amount with at most two decimals")
    db.query(StoreProfile).filter(StoreProfile.id == seller.id).with_for_update().first()
    key = f"adjustment:{seller.id}:{body.idempotency_key}"
    entry = ledger_service.post(
        db, seller_id=seller.id, entry_type="adjustment", bucket="available", amount=money(amount),
        description=f"Adjustment by LEL: {body.reason.strip()}", idempotency_key=key, event_key=key,
        user_id=user["id"],
    )
    db.commit()
    return LedgerEntryResponse.model_validate(entry)
