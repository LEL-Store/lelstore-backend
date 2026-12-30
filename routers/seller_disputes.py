"""Phase 10: seller-group disputes and customer reports.

Identity always comes from the authenticated user: the customer must own the
order, the seller must own the disputed group. Customers and sellers never
see admin-only notes; sellers never see customer reports.
"""

from decimal import Decimal
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from core import case_storage
from core.auth import role_required
from core.customer_report_service import customer_report_service
from core.model import (
    CaseEvidence,
    CustomerReport,
    Dispute,
    DisputeMessage,
    OrderGroupRefund,
    OrderItem,
    Product,
    SellerSettlement,
    StoreProfile,
    User,
)
from core.payment_validation import money
from core.seller_dispute_service import OPEN_STATUSES, REASON_LABELS, seller_dispute_service
from core.store_service import get_current_seller
from db.session import get_db
from schemas.seller_dispute import (
    AcceptRefundRequest,
    AdminMessageRequest,
    AdminReportOut,
    DisputeDetail,
    DisputeItemOut,
    DisputeMessageOut,
    DisputeOpenRequest,
    DisputePage,
    DisputeRefundOut,
    DisputeSummary,
    EvidenceOut,
    MessageRequest,
    ReportCreate,
    ReportOut,
    ReportResolveRequest,
    ResolveRequest,
    SellerDisputeStats,
)

customer_orders_router = APIRouter()  # mounted at /orders
customer_router = APIRouter()  # mounted at /disputes
seller_router = APIRouter()  # mounted at /seller
admin_router = APIRouter()  # mounted at /admin
reports_router = APIRouter()  # mounted at /reports

customer_only = role_required(["customer"])
admin_only = role_required(["admin"])


# ------------------------------------------------------------------ helpers
def _lines(items) -> Optional[List]:
    return [(str(i.order_item_id), i.quantity) for i in items] if items else None


def _customer_name(db: Session, user_id, *, first_only: bool) -> Optional[str]:
    user = db.query(User).filter(User.id == user_id).first() if user_id else None
    name = getattr(getattr(user, "profile", None), "name", None) if user else None
    if not name:
        return None
    return name.split()[0] if first_only else name


def _disputed_amount(db: Session, dispute: Dispute) -> Decimal:
    ids = [i["order_item_id"] for i in dispute.items or []]
    prices = {str(i.id): i.price for i in db.query(OrderItem).filter(OrderItem.id.in_(ids)).all()} if ids else {}
    return money(sum((money(prices.get(i["order_item_id"], 0)) * int(i["quantity"]) for i in dispute.items or []),
                     Decimal("0")))


def _summary(db: Session, d: Dispute, *, viewer: str) -> dict:
    seller = db.query(StoreProfile).filter(StoreProfile.id == d.seller_id).first()
    return dict(
        id=d.id,
        reference=str(d.id)[:8].upper(),
        order_id=d.order_id,
        order_number=str(d.order_id)[:8].upper() if d.order_id else None,
        group_id=d.group_id,
        seller_id=d.seller_id,
        seller_name=seller.business_name if seller else None,
        customer_name=_customer_name(db, d.user_id, first_only=viewer == "seller"),
        reason_code=d.reason_code,
        reason_label=REASON_LABELS.get(d.reason_code or ""),
        requested_outcome=d.requested_outcome,
        disputed_amount=_disputed_amount(db, d),
        status=d.status,
        seller_response_due_at=d.seller_response_due_at,
        outcome=d.outcome,
        created_at=d.created_at,
    )


def _detail(db: Session, d: Dispute, *, viewer: str) -> DisputeDetail:
    query = db.query(DisputeMessage).filter(DisputeMessage.dispute_id == d.id)
    if viewer != "admin":
        query = query.filter(DisputeMessage.internal.is_(False))
    messages = query.order_by(DisputeMessage.created_at, DisputeMessage.id).all()
    evidence = (
        db.query(CaseEvidence).filter(CaseEvidence.dispute_id == d.id).order_by(CaseEvidence.created_at).all()
    )
    ids = [i["order_item_id"] for i in d.items or []]
    names = {
        str(item.id): (item.product.name if item.product else None)
        for item in db.query(OrderItem).filter(OrderItem.id.in_(ids)).all()
    } if ids else {}
    refund = db.query(OrderGroupRefund).filter(OrderGroupRefund.id == d.refund_id).first() if d.refund_id else None
    settlement = (
        db.query(SellerSettlement).filter(SellerSettlement.group_id == d.group_id).first() if d.group_id else None
    )
    return DisputeDetail(
        **_summary(db, d, viewer=viewer),
        title=d.title,
        details=d.reason,
        items=[
            DisputeItemOut(order_item_id=i["order_item_id"], product_name=names.get(i["order_item_id"]),
                           quantity=i["quantity"])
            for i in d.items or []
        ],
        seller_responded_at=d.seller_responded_at,
        escalated_at=d.escalated_at,
        resolution_reason=d.resolution_reason,
        resolved_at=d.resolved_at,
        money_held=bool(settlement is not None and settlement.status == "held" and d.status in OPEN_STATUSES),
        refund=DisputeRefundOut(
            id=refund.id, amount=refund.amount, delivery_fee_amount=refund.delivery_fee_amount,
            status=refund.status, requested_by_role=refund.requested_by_role,
        ) if refund else None,
        messages=[
            DisputeMessageOut(id=m.id, author_role=m.author_role, kind=m.kind, body=m.body,
                              internal=m.internal, created_at=m.created_at)
            for m in messages
        ],
        evidence=[_evidence_out(e) for e in evidence],
    )


def _evidence_out(e: CaseEvidence) -> EvidenceOut:
    return EvidenceOut(id=e.id, uploader_role=e.uploader_role, content_type=e.content_type,
                       size_bytes=e.size_bytes, original_filename=e.original_filename, created_at=e.created_at)


def _download(e: CaseEvidence) -> FileResponse:
    return FileResponse(case_storage.resolve_path(e.storage_key), media_type=e.content_type,
                        filename=e.original_filename)


def _page(db: Session, query, page: int, limit: int, viewer: str) -> DisputePage:
    total = query.count()
    rows = query.order_by(Dispute.created_at.desc()).offset((page - 1) * limit).limit(limit).all()
    return DisputePage(items=[DisputeSummary(**_summary(db, d, viewer=viewer)) for d in rows],
                       total=total, page=page, limit=limit)


# ------------------------------------------------------------------ customer
@customer_orders_router.post("/{order_id}/groups/{group_id}/disputes", response_model=DisputeDetail,
                             status_code=status.HTTP_201_CREATED)
def open_dispute(order_id: UUID, group_id: UUID, body: DisputeOpenRequest,
                 db: Session = Depends(get_db), user=Depends(customer_only)):
    """Open a dispute about one seller's items in the customer's order."""
    from core.system_settings_service import system_settings_service

    system_settings_service.require_verified_email_for_user(db, user["id"], "create a dispute")
    dispute = seller_dispute_service.open(
        db, user_id=user["id"], order_id=order_id, group_id=group_id,
        reason_code=body.reason_code, details=body.details,
        requested_outcome=body.requested_outcome, items=_lines(body.items),
    )
    return _detail(db, dispute, viewer="customer")


@customer_router.get("/{dispute_id}", response_model=DisputeDetail)
def customer_dispute(dispute_id: UUID, db: Session = Depends(get_db), user=Depends(customer_only)):
    return _detail(db, seller_dispute_service.for_customer(db, user["id"], dispute_id), viewer="customer")


@customer_router.post("/{dispute_id}/messages", response_model=DisputeMessageOut, status_code=201)
def customer_message(dispute_id: UUID, body: MessageRequest, db: Session = Depends(get_db),
                     user=Depends(customer_only)):
    dispute = seller_dispute_service.for_customer(db, user["id"], dispute_id, lock=True)
    m = seller_dispute_service.add_message(db, dispute, role="customer", user_id=user["id"], body=body.body)
    return DisputeMessageOut(id=m.id, author_role=m.author_role, kind=m.kind, body=m.body,
                             internal=m.internal, created_at=m.created_at)


@customer_router.post("/{dispute_id}/evidence", response_model=EvidenceOut, status_code=201)
def customer_evidence(dispute_id: UUID, file: UploadFile = File(...), db: Session = Depends(get_db),
                      user=Depends(customer_only)):
    dispute = seller_dispute_service.for_customer(db, user["id"], dispute_id, lock=True)
    return _evidence_out(seller_dispute_service.add_evidence(db, dispute, role="customer",
                                                             user_id=user["id"], upload=file))


@customer_router.get("/{dispute_id}/evidence/{evidence_id}")
def customer_download(dispute_id: UUID, evidence_id: UUID, db: Session = Depends(get_db),
                      user=Depends(customer_only)):
    dispute = seller_dispute_service.for_customer(db, user["id"], dispute_id)
    return _download(seller_dispute_service.evidence(db, dispute, evidence_id))


@customer_router.post("/{dispute_id}/withdraw", response_model=DisputeDetail)
def withdraw(dispute_id: UUID, db: Session = Depends(get_db), user=Depends(customer_only)):
    dispute = seller_dispute_service.for_customer(db, user["id"], dispute_id, lock=True)
    seller_dispute_service.withdraw(db, dispute, user["id"])
    return _detail(db, dispute, viewer="customer")


# ------------------------------------------------------------------ seller
@seller_router.get("/disputes", response_model=DisputePage)
def seller_disputes(status_filter: Optional[str] = Query(None, alias="status"),
                    page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100),
                    seller: StoreProfile = Depends(get_current_seller), db: Session = Depends(get_db)):
    query = db.query(Dispute).filter(Dispute.seller_id == seller.id, Dispute.group_id.isnot(None))
    if status_filter:
        query = query.filter(Dispute.status == status_filter)
    return _page(db, query, page, limit, "seller")


@seller_router.get("/disputes/{dispute_id}", response_model=DisputeDetail)
def seller_dispute(dispute_id: UUID, seller: StoreProfile = Depends(get_current_seller),
                   db: Session = Depends(get_db)):
    return _detail(db, seller_dispute_service.for_seller(db, seller, dispute_id), viewer="seller")


@seller_router.post("/disputes/{dispute_id}/respond", response_model=DisputeMessageOut, status_code=201)
def seller_respond(dispute_id: UUID, body: MessageRequest, seller: StoreProfile = Depends(get_current_seller),
                   db: Session = Depends(get_db)):
    dispute = seller_dispute_service.for_seller(db, seller, dispute_id, lock=True)
    m = seller_dispute_service.add_message(db, dispute, role="seller", user_id=seller.user_id, body=body.body)
    return DisputeMessageOut(id=m.id, author_role=m.author_role, kind=m.kind, body=m.body,
                             internal=m.internal, created_at=m.created_at)


@seller_router.post("/disputes/{dispute_id}/evidence", response_model=EvidenceOut, status_code=201)
def seller_evidence(dispute_id: UUID, file: UploadFile = File(...),
                    seller: StoreProfile = Depends(get_current_seller), db: Session = Depends(get_db)):
    dispute = seller_dispute_service.for_seller(db, seller, dispute_id, lock=True)
    return _evidence_out(seller_dispute_service.add_evidence(db, dispute, role="seller",
                                                             user_id=seller.user_id, upload=file))


@seller_router.get("/disputes/{dispute_id}/evidence/{evidence_id}")
def seller_download(dispute_id: UUID, evidence_id: UUID, seller: StoreProfile = Depends(get_current_seller),
                    db: Session = Depends(get_db)):
    dispute = seller_dispute_service.for_seller(db, seller, dispute_id)
    return _download(seller_dispute_service.evidence(db, dispute, evidence_id))


@seller_router.post("/disputes/{dispute_id}/accept-refund", response_model=DisputeDetail)
def seller_accept_refund(dispute_id: UUID, body: AcceptRefundRequest,
                         seller: StoreProfile = Depends(get_current_seller), db: Session = Depends(get_db)):
    """Agree to refund; LEL approves it before any money is sent."""
    dispute = seller_dispute_service.for_seller(db, seller, dispute_id, lock=True)
    seller_dispute_service.accept_refund(db, dispute, seller, full=body.full, lines=_lines(body.items),
                                         include_delivery=body.include_delivery)
    return _detail(db, dispute, viewer="seller")


# ------------------------------------------------------------------ admin
@admin_router.get("/disputes", response_model=DisputePage)
def admin_disputes(status_filter: Optional[str] = Query(None, alias="status"),
                   seller_id: Optional[UUID] = Query(None), order_id: Optional[UUID] = Query(None),
                   reason_code: Optional[str] = Query(None),
                   page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100),
                   db: Session = Depends(get_db), user=Depends(admin_only)):
    """Seller disputes. Legacy order/agreement disputes stay on GET /disputes."""
    query = db.query(Dispute).filter(Dispute.group_id.isnot(None))
    if status_filter:
        query = query.filter(Dispute.status == status_filter)
    if seller_id:
        query = query.filter(Dispute.seller_id == seller_id)
    if order_id:
        query = query.filter(Dispute.order_id == order_id)
    if reason_code:
        query = query.filter(Dispute.reason_code == reason_code)
    return _page(db, query, page, limit, "admin")


@admin_router.get("/disputes/{dispute_id}", response_model=DisputeDetail)
def admin_dispute(dispute_id: UUID, db: Session = Depends(get_db), user=Depends(admin_only)):
    return _detail(db, seller_dispute_service.for_admin(db, dispute_id), viewer="admin")


@admin_router.post("/disputes/{dispute_id}/messages", response_model=DisputeMessageOut, status_code=201)
def admin_message(dispute_id: UUID, body: AdminMessageRequest, db: Session = Depends(get_db),
                  user=Depends(admin_only)):
    dispute = seller_dispute_service.for_admin(db, dispute_id, lock=True)
    m = seller_dispute_service.add_message(db, dispute, role="admin", user_id=user["id"], body=body.body,
                                           internal=body.internal)
    return DisputeMessageOut(id=m.id, author_role=m.author_role, kind=m.kind, body=m.body,
                             internal=m.internal, created_at=m.created_at)


@admin_router.get("/disputes/{dispute_id}/evidence/{evidence_id}")
def admin_download(dispute_id: UUID, evidence_id: UUID, db: Session = Depends(get_db),
                   user=Depends(admin_only)):
    dispute = seller_dispute_service.for_admin(db, dispute_id)
    return _download(seller_dispute_service.evidence(db, dispute, evidence_id))


@admin_router.post("/disputes/{dispute_id}/resolve", response_model=DisputeDetail)
def admin_resolve(dispute_id: UUID, body: ResolveRequest, db: Session = Depends(get_db),
                  user=Depends(admin_only)):
    dispute = seller_dispute_service.for_admin(db, dispute_id, lock=True)
    seller_dispute_service.resolve(
        db, dispute, user["id"], outcome=body.outcome, reason=body.reason,
        lines=_lines(body.items), amount=body.amount, include_delivery=body.include_delivery,
    )
    db.expire_all()
    return _detail(db, seller_dispute_service.for_admin(db, dispute_id), viewer="admin")


@admin_router.get("/sellers/{seller_id}/dispute-stats", response_model=SellerDisputeStats)
def admin_seller_dispute_stats(seller_id: UUID, db: Session = Depends(get_db), user=Depends(admin_only)):
    return SellerDisputeStats(**seller_dispute_service.seller_stats(db, seller_id))


def _admin_report(db: Session, r: CustomerReport) -> AdminReportOut:
    product = db.query(Product).filter(Product.id == r.product_id).first() if r.product_id else None
    seller = db.query(StoreProfile).filter(StoreProfile.id == r.seller_id).first()
    evidence = db.query(CaseEvidence).filter(CaseEvidence.report_id == r.id).order_by(CaseEvidence.created_at).all()
    return AdminReportOut(
        id=r.id, reporter_user_id=r.reporter_user_id, target_type=r.target_type, product_id=r.product_id,
        product_name=product.name if product else None, seller_id=r.seller_id,
        seller_name=seller.business_name if seller else None, reason_code=r.reason_code, details=r.details,
        status=r.status, admin_note=r.admin_note, resolved_at=r.resolved_at, created_at=r.created_at,
        evidence=[_evidence_out(e) for e in evidence],
    )


@admin_router.get("/reports")
def admin_reports(status_filter: Optional[str] = Query(None, alias="status"),
                  target_type: Optional[str] = Query(None), seller_id: Optional[UUID] = Query(None),
                  page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100),
                  db: Session = Depends(get_db), user=Depends(admin_only)):
    query = db.query(CustomerReport)
    if status_filter:
        query = query.filter(CustomerReport.status == status_filter)
    if target_type:
        query = query.filter(CustomerReport.target_type == target_type)
    if seller_id:
        query = query.filter(CustomerReport.seller_id == seller_id)
    total = query.count()
    rows = query.order_by(CustomerReport.created_at.desc()).offset((page - 1) * limit).limit(limit).all()
    return {"items": [_admin_report(db, r) for r in rows], "total": total, "page": page, "limit": limit}


@admin_router.get("/reports/{report_id}", response_model=AdminReportOut)
def admin_report(report_id: UUID, db: Session = Depends(get_db), user=Depends(admin_only)):
    return _admin_report(db, customer_report_service.get(db, report_id))


@admin_router.get("/reports/{report_id}/evidence/{evidence_id}")
def admin_report_download(report_id: UUID, evidence_id: UUID, db: Session = Depends(get_db),
                          user=Depends(admin_only)):
    report = customer_report_service.get(db, report_id)
    return _download(customer_report_service.evidence(db, report, evidence_id))


@admin_router.post("/reports/{report_id}/resolve", response_model=AdminReportOut)
def admin_report_resolve(report_id: UUID, body: ReportResolveRequest, db: Session = Depends(get_db),
                         user=Depends(admin_only)):
    report = customer_report_service.get(db, report_id, lock=True)
    customer_report_service.resolve(db, report, user["id"], outcome=body.outcome, note=body.note)
    return _admin_report(db, report)


# ------------------------------------------------------------------ reports (customer)
def _report_out(r: CustomerReport) -> ReportOut:
    return ReportOut(id=r.id, target_type=r.target_type, product_id=r.product_id, seller_id=r.seller_id,
                     reason_code=r.reason_code, details=r.details,
                     status="open" if r.status == "open" else "reviewed", created_at=r.created_at)


@reports_router.post("", response_model=ReportOut, status_code=201)
def create_report(body: ReportCreate, db: Session = Depends(get_db), user=Depends(customer_only)):
    return _report_out(customer_report_service.create(
        db, user["id"], target_type=body.target_type, product_id=body.product_id,
        seller_id=body.seller_id, reason_code=body.reason_code, details=body.details,
    ))


@reports_router.get("", response_model=List[ReportOut])
def my_reports(db: Session = Depends(get_db), user=Depends(customer_only)):
    rows = (
        db.query(CustomerReport)
        .filter(CustomerReport.reporter_user_id == user["id"])
        .order_by(CustomerReport.created_at.desc())
        .limit(100)
        .all()
    )
    return [_report_out(r) for r in rows]


@reports_router.post("/{report_id}/evidence", response_model=EvidenceOut, status_code=201)
def report_evidence(report_id: UUID, file: UploadFile = File(...), db: Session = Depends(get_db),
                    user=Depends(customer_only)):
    report = customer_report_service.for_reporter(db, user["id"], report_id, lock=True)
    return _evidence_out(customer_report_service.add_evidence(db, report, user["id"], file))
