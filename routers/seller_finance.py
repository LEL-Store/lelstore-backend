"""Phase 9: seller balance, ledger, settlements, payout account and payouts,
plus the customer's "I received this" confirmation.

Seller identity always comes from the authenticated user; every query is
scoped to that seller.
"""

from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from core.auth import get_current_user
from core.model import (
    Order,
    OrderFulfillmentGroup,
    OrderGroupRefund,
    SellerLedgerEntry,
    SellerPayout,
    SellerSettlement,
    StoreProfile,
)
from core.payment_validation import money
from core.payout_service import payout_service
from core.seller_ledger import finance_settings, ledger_service, settlement_service
from core.store_service import get_current_seller, require_active_seller
from db.session import get_db
from schemas.seller_finance import (
    AccountLookupRequest,
    AccountLookupResponse,
    BalanceResponse,
    BankResponse,
    LedgerEntryResponse,
    LedgerPage,
    PayoutAccountRequest,
    PayoutAccountResponse,
    PayoutPage,
    PayoutRequest,
    PayoutResponse,
    SettlementPage,
    SettlementResponse,
    SnapshotLine,
)

router = APIRouter()
customer_router = APIRouter()


# ---------------------------------------------------------------- helpers
def settlement_out(db: Session, s: SellerSettlement, *, with_lines: bool = False) -> SettlementResponse:
    snap = s.snapshot
    refunded = 0
    if s.group_id:
        refunded = (
            db.query(func.coalesce(func.sum(OrderGroupRefund.amount), 0))
            .filter(OrderGroupRefund.group_id == s.group_id, OrderGroupRefund.status == "completed")
            .scalar()
        )
    return SettlementResponse(
        id=s.id,
        order_id=s.order_id,
        order_number=str(s.order_id)[:8].upper() if s.order_id else None,
        group_id=s.group_id,
        status=s.status,
        gross_sales=snap.base_amount,
        commission=snap.commission_amount,
        commission_rate_percent=snap.rate_percent,
        calculation_method=snap.calculation_method,
        delivery_fee=snap.delivery_fee,
        net_amount=snap.seller_net_amount,
        refunded=money(refunded),
        confirmed_by=s.confirmed_by,
        confirmed_at=s.confirmed_at,
        hold_days=s.hold_days,
        available_at=s.available_at,
        released_at=s.released_at,
        held_reason=s.held_reason,
        created_at=s.created_at,
        lines=[SnapshotLine.model_validate(l) for l in snap.lines] if with_lines else None,
    )


def balance_out(db: Session, seller: StoreProfile) -> BalanceResponse:
    balances = ledger_service.balances(db, seller.id)
    _, minimum = finance_settings(db)
    next_release = (
        db.query(func.min(SellerSettlement.available_at))
        .filter(SellerSettlement.seller_id == seller.id, SellerSettlement.status == "holding")
        .scalar()
    )
    reason = payout_service.blocked_reason(db, seller, balances)
    return BalanceResponse(
        **balances,
        next_release_at=next_release,
        min_payout_amount=minimum,
        can_request_payout=reason is None,
        payout_blocked_reason=reason,
    )


def ledger_page(db: Session, seller_id, *, entry_type, bucket, page, limit) -> LedgerPage:
    query = db.query(SellerLedgerEntry).filter(SellerLedgerEntry.seller_id == seller_id)
    if entry_type:
        query = query.filter(SellerLedgerEntry.entry_type == entry_type)
    if bucket:
        query = query.filter(SellerLedgerEntry.bucket == bucket)
    total = query.count()
    rows = (
        query.order_by(SellerLedgerEntry.created_at.desc(), SellerLedgerEntry.id)
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    return LedgerPage(
        items=[LedgerEntryResponse.model_validate(r) for r in rows], total=total, page=page, limit=limit
    )


def payout_out(p: SellerPayout) -> PayoutResponse:
    out = PayoutResponse.model_validate(p)
    out.account = PayoutAccountResponse.model_validate(p.payout_account) if p.payout_account else None
    return out


# ---------------------------------------------------------------- seller
@router.get("/balance", response_model=BalanceResponse)
def get_balance(seller: StoreProfile = Depends(get_current_seller), db: Session = Depends(get_db)):
    return balance_out(db, seller)


@router.get("/ledger", response_model=LedgerPage)
def get_ledger(
    entry_type: Optional[str] = None,
    bucket: Optional[str] = None,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    seller: StoreProfile = Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    return ledger_page(db, seller.id, entry_type=entry_type, bucket=bucket, page=page, limit=limit)


@router.get("/settlements", response_model=SettlementPage)
def list_settlements(
    status_filter: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    seller: StoreProfile = Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    query = db.query(SellerSettlement).filter(SellerSettlement.seller_id == seller.id)
    if status_filter:
        query = query.filter(SellerSettlement.status == status_filter)
    total = query.count()
    rows = query.order_by(SellerSettlement.created_at.desc()).offset((page - 1) * limit).limit(limit).all()
    return SettlementPage(items=[settlement_out(db, s) for s in rows], total=total, page=page, limit=limit)


@router.get("/settlements/{settlement_id}", response_model=SettlementResponse)
def get_settlement(
    settlement_id: UUID,
    seller: StoreProfile = Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    s = (
        db.query(SellerSettlement)
        .filter(SellerSettlement.id == settlement_id, SellerSettlement.seller_id == seller.id)
        .first()
    )
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Settlement not found")
    return settlement_out(db, s, with_lines=True)


@router.get("/banks", response_model=List[BankResponse])
def list_banks(seller: StoreProfile = Depends(get_current_seller)):
    return payout_service.banks()


@router.get("/payout-account", response_model=Optional[PayoutAccountResponse])
def get_payout_account(seller: StoreProfile = Depends(get_current_seller), db: Session = Depends(get_db)):
    account = payout_service.active_account(db, seller.id)
    return PayoutAccountResponse.model_validate(account) if account else None


@router.post("/payout-account/verify", response_model=AccountLookupResponse)
def verify_payout_account(body: AccountLookupRequest, seller: StoreProfile = Depends(require_active_seller)):
    """Look the account up with the bank (shows the name) without saving it."""
    return payout_service.resolve(body.bank_code, body.account_number)


@router.post("/payout-account", response_model=PayoutAccountResponse, status_code=201)
def set_payout_account(
    body: PayoutAccountRequest,
    seller: StoreProfile = Depends(require_active_seller),
    db: Session = Depends(get_db),
):
    account = payout_service.set_account(
        db, seller, bank_code=body.bank_code, account_number=body.account_number, password=body.password
    )
    return PayoutAccountResponse.model_validate(account)


@router.get("/payouts", response_model=PayoutPage)
def list_payouts(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    seller: StoreProfile = Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    query = db.query(SellerPayout).filter(SellerPayout.seller_id == seller.id)
    total = query.count()
    rows = query.order_by(SellerPayout.created_at.desc()).offset((page - 1) * limit).limit(limit).all()
    return PayoutPage(items=[payout_out(p) for p in rows], total=total, page=page, limit=limit)


@router.post("/payouts", response_model=PayoutResponse, status_code=201)
def request_payout(
    body: PayoutRequest,
    seller: StoreProfile = Depends(require_active_seller),
    db: Session = Depends(get_db),
):
    payout = payout_service.request_payout(db, seller, amount=body.amount, idempotency_key=body.idempotency_key)
    return payout_out(payout)


@router.get("/payouts/{payout_id}", response_model=PayoutResponse)
def get_payout(
    payout_id: UUID,
    seller: StoreProfile = Depends(get_current_seller),
    db: Session = Depends(get_db),
):
    payout = (
        db.query(SellerPayout)
        .filter(SellerPayout.id == payout_id, SellerPayout.seller_id == seller.id)
        .first()
    )
    if payout is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payout not found")
    return payout_out(payout)


# ---------------------------------------------------------------- customer
@customer_router.post("/{order_id}/groups/{group_id}/confirm-receipt")
def confirm_receipt(
    order_id: UUID,
    group_id: UUID,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The customer confirms one seller's items arrived. This starts the
    seller's holding period; their money is released after it."""
    group = (
        db.query(OrderFulfillmentGroup)
        .filter(OrderFulfillmentGroup.id == group_id, OrderFulfillmentGroup.order_id == order_id)
        .first()
    )
    if group is None or str(group.order.buyer_id) != str(user["id"]):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Order not found")
    db.query(Order).filter(Order.id == order_id).with_for_update().first()
    settlement = settlement_service.confirm_receipt(db, group, by="customer", user_id=user["id"])
    db.commit()
    return {
        "success": True,
        "message": "Thanks for confirming you received your items.",
        "data": {
            "group_id": str(group.id),
            "group_status": group.status,
            "order_status": group.order.status,
            "confirmed_at": settlement.confirmed_at,
        },
    }
