"""Phase 8: admin commission settings, history, preview and order snapshots.

Admin only. Every amount comes from core.commission_service; clients never
compute commission themselves.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from core.auth import role_required
from core.commission_service import (
    LineInput,
    calculate,
    commission_service,
    validate_amount,
    validate_rate,
)
from core.model import CommissionRule
from core.payment_validation import money
from db.session import get_db
from schemas.commission import (
    CommissionHistoryResponse,
    CommissionPreviewRequest,
    CommissionPreviewResponse,
    CommissionRuleResponse,
    CommissionRuleUpdate,
    CommissionSettingsResponse,
    CommissionSnapshotResponse,
    PreviewLineResult,
)

router = APIRouter()
orders_router = APIRouter()

admin_only = role_required(["admin"])


def _rule_out(rule: CommissionRule) -> CommissionRuleResponse:
    out = CommissionRuleResponse.model_validate(rule)
    out.created_by_email = rule.created_by.email if rule.created_by else None
    return out


@router.get("", response_model=CommissionSettingsResponse)
def get_commission_settings(db: Session = Depends(get_db), _=Depends(admin_only)):
    current = commission_service.current_rule(db)
    db.commit()  # persists the default rule if it had to be created
    return CommissionSettingsResponse(
        current=_rule_out(current),
        scheduled=[_rule_out(r) for r in commission_service.scheduled_rules(db)],
    )


@router.put("", response_model=CommissionRuleResponse)
def update_commission_settings(
    body: CommissionRuleUpdate,
    db: Session = Depends(get_db),
    user=Depends(admin_only),
):
    rule = commission_service.set_rule(
        db,
        admin_user_id=user["id"],
        rate_percent=body.rate_percent,
        calculation_method=body.calculation_method,
        reason=body.reason,
        effective_from=body.effective_from,
    )
    return _rule_out(rule)


@router.get("/history", response_model=CommissionHistoryResponse)
def commission_history(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _=Depends(admin_only),
):
    rules, total = commission_service.history(db, page=page, limit=limit)
    return CommissionHistoryResponse(
        items=[_rule_out(r) for r in rules], total=total, page=page, limit=limit
    )


@router.post("/preview", response_model=CommissionPreviewResponse)
def preview_commission(
    body: CommissionPreviewRequest,
    db: Session = Depends(get_db),
    _=Depends(admin_only),
):
    rate, method = body.rate_percent, body.calculation_method
    if rate is None or method is None:
        current = commission_service.current_rule(db)
        db.commit()
        rate = current.rate_percent if rate is None else rate
        method = current.calculation_method if method is None else method
    rate = validate_rate(rate)
    result = calculate(
        [
            LineInput(unit_price=validate_amount(l.unit_price, "Unit price"), quantity=l.quantity)
            for l in body.lines
        ],
        rate,
        method,
    )
    fee = validate_amount(body.delivery_fee, "Delivery fee")
    return CommissionPreviewResponse(
        rate_percent=money(rate),
        calculation_method=method,
        base_amount=result.base_amount,
        commission_amount=result.commission_amount,
        delivery_fee=fee,
        seller_net_amount=money(result.base_amount - result.commission_amount + fee),
        lines=[
            PreviewLineResult(
                unit_price=money(r.line.unit_price),
                quantity=r.line.quantity,
                line_base=r.line_base,
                line_commission=r.line_commission,
            )
            for r in result.lines
        ],
    )


@orders_router.get("/{order_id}/commission", response_model=list[CommissionSnapshotResponse])
def order_commission(order_id: UUID, db: Session = Depends(get_db), _=Depends(admin_only)):
    out = []
    for snap in commission_service.snapshots_for_order(db, order_id):
        item = CommissionSnapshotResponse.model_validate(snap)
        item.seller_name = snap.seller.business_name if snap.seller else None
        out.append(item)
    return out
