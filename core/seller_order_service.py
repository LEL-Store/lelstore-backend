"""Seller-scoped order management and fulfilment (phase 7).

The unit of work is one `OrderFulfillmentGroup`: a mixed cart creates one group
per seller, and a seller may only read or change their own group. The whole
customer order, other sellers' items and the combined order total are never
returned from these methods.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import String, and_, case, cast, exists, func, or_
from sqlalchemy.orm import Session, joinedload

from core.fulfillment_service import fulfillment_service
from core.model import (
    Address,
    Order,
    OrderFulfillmentEvent,
    OrderFulfillmentGroup,
    OrderGroupRefund,
    OrderItem,
    Product,
    Profile,
    SellerSettlement,
    StoreProfile,
)
from core.notification_utils import send_order_notification
CONTACT_VISIBLE_AFTER_FINISH = timedelta(days=30)

from schemas.seller_order import (
    SellerOrderBuyerResponse,
    SellerOrderDeliveryResponse,
    SellerOrderDetailResponse,
    SellerOrderEventResponse,
    SellerOrderItemResponse,
    SellerOrderListItem,
    SellerOrderSummaryResponse,
)
from schemas.order import (
    SellerOrderEventOut,
    SellerOrderItemOut,
    SellerOrderOut,
    SellerOrderRefundOut,
)

logger = logging.getLogger(__name__)

FULFILMENT_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "paid": ("processing",),
    "processing": ("shipped",),
    "shipped": ("delivered",),
}

CANCELLABLE_STATUSES = ("paid", "processing")

SUMMARY_STATUSES = ("paid", "processing", "shipped", "delivered", "cancelled")

# Transaction timestamps can be identical or even inverted relative to the
# logical sequence (e.g. `paid` before `pending`), so order events by the
# fulfilment lifecycle first and keep timestamps as the secondary key.
_EVENT_STATUS_ORDER = {
    "pending": 0,
    "paid": 1,
    "processing": 2,
    "shipped": 3,
    "delivered": 4,
    "cancelled": 5,
}


def _event_sort_key(event: OrderFulfillmentEvent):
    return (
        _EVENT_STATUS_ORDER.get(str(event.status), 99),
        event.created_at or datetime.min,
    )

NEXT_ACTIONS = {
    "paid": "Accept order",
    "processing": "Mark shipped",
    "shipped": "Mark delivered",
}


class SellerOrderService:
    def _base_query(self, db: Session, seller_id: UUID):
        return (
            db.query(OrderFulfillmentGroup)
            .join(Order, Order.id == OrderFulfillmentGroup.order_id)
            .filter(OrderFulfillmentGroup.seller_id == seller_id)
        )

    def _list_options(self):
        return (
            joinedload(OrderFulfillmentGroup.order).joinedload(Order.buyer),
            joinedload(OrderFulfillmentGroup.items),
        )

    def _detail_options(self):
        return (
            joinedload(OrderFulfillmentGroup.order).joinedload(Order.buyer),
            joinedload(OrderFulfillmentGroup.order)
            .joinedload(Order.delivery_addr)
            .joinedload(Address.delivery_state),
            joinedload(OrderFulfillmentGroup.items)
            .joinedload(OrderItem.product)
            .joinedload(Product.images),
            joinedload(OrderFulfillmentGroup.events),
        )

    # ---------------- serialization ----------------
    def _order_number(self, order: Order) -> str:
        return str(order.id)[:8].upper()

    def _next_action(self, group_status: str) -> Optional[str]:
        return NEXT_ACTIONS.get(group_status)

    def _can_cancel(self, group_status: str) -> bool:
        return group_status in CANCELLABLE_STATUSES

    def _allowed_transitions(self, group_status: str) -> List[str]:
        return list(FULFILMENT_TRANSITIONS.get(group_status, ()))

    # ---------------- contact privacy (phase 12) ----------------
    def _contact_level(self, group: OrderFulfillmentGroup, actor_role: str = "seller") -> str:
        """full | first_name | masked (decided 2026-12-19).

        Full name, phone and address only while the seller has to deliver
        (paid/processing/shipped) and for 30 days after it is delivered or
        cancelled; first name only when LEL delivers or before payment;
        masked after the 30 days. Admins acting for the main store see full
        customer details.
        """
        if actor_role == "admin":
            return "full"
        if group.delivery_policy == "main_store":
            return "first_name"
        if group.status in ("paid", "processing", "shipped"):
            return "full"
        if group.status in ("delivered", "cancelled"):
            finished = [
                e.created_at for e in group.events or [] if e.status == group.status and e.created_at
            ]
            at = max(finished) if finished else (group.updated_at or group.created_at)
            if at is not None:
                at = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at
                if datetime.now(timezone.utc) - at <= CONTACT_VISIBLE_AFTER_FINISH:
                    return "full"
            return "masked"
        return "first_name"

    def _full_contact_clause(self):
        """SQL twin of ``_contact_level(group) == "full"``."""
        cutoff = (datetime.now(timezone.utc) - CONTACT_VISIBLE_AFTER_FINISH).replace(tzinfo=None)
        finished_event = OrderFulfillmentEvent.group_id == OrderFulfillmentGroup.id
        same_status = OrderFulfillmentEvent.status == OrderFulfillmentGroup.status
        recent = exists().where(finished_event, same_status, OrderFulfillmentEvent.created_at >= cutoff)
        no_event = ~exists().where(finished_event, same_status)
        return and_(
            OrderFulfillmentGroup.delivery_policy != "main_store",
            or_(
                OrderFulfillmentGroup.status.in_(("paid", "processing", "shipped")),
                and_(
                    OrderFulfillmentGroup.status.in_(("delivered", "cancelled")),
                    or_(recent, and_(no_event, func.coalesce(
                        OrderFulfillmentGroup.updated_at, OrderFulfillmentGroup.created_at) >= cutoff)),
                ),
            ),
        )

    @staticmethod
    def _first_name(name: Optional[str]) -> str:
        return (name or "Customer").split()[0]

    def _buyer_name(self, group: OrderFulfillmentGroup, actor_role: str = "seller") -> str:
        profile = group.order.buyer
        name = profile.name if profile else None
        level = self._contact_level(group, actor_role)
        if level == "full":
            return name or "Customer"
        if level == "masked":
            parts = (name or "Customer").split()
            return f"{parts[0]} {parts[-1][0]}." if len(parts) > 1 else parts[0]
        return self._first_name(name)

    def _buyer(self, group: OrderFulfillmentGroup, actor_role: str = "seller") -> SellerOrderBuyerResponse:
        profile = group.order.buyer
        level = self._contact_level(group, actor_role)
        phone = profile.phone if profile else None
        if level == "masked" and phone:
            digits = "".join(ch for ch in phone if ch.isdigit())
            phone = f"•••• {digits[-4:]}" if digits else None
        elif level != "full":
            phone = None
        return SellerOrderBuyerResponse(
            name=self._buyer_name(group, actor_role),
            phone=phone,
            contact_visibility=level,
        )

    def _delivery(
        self, group: OrderFulfillmentGroup, actor_role: str = "seller"
    ) -> Optional[SellerOrderDeliveryResponse]:
        level = self._contact_level(group, actor_role)
        if level == "first_name":
            return None
        address = group.order.delivery_addr
        if address is None:
            return None
        state_name = (
            address.delivery_state.state_name
            if address.delivery_state is not None
            else address.state_province
        )
        return SellerOrderDeliveryResponse(
            street=address.street_address if level == "full" else None,
            city=address.city,
            state=address.state_province,
            postal_code=address.postal_code,
            country=address.country,
            delivery_state=state_name,
        )

    def _item(self, item: OrderItem) -> SellerOrderItemResponse:
        product = item.product
        image_url = None
        if product is not None and product.images:
            image_url = product.images[0].image_url
        unit_price = float(item.price or 0)
        quantity = int(item.quantity or 0)
        return SellerOrderItemResponse(
            id=item.id,
            product_id=item.product_id,
            name=product.name if product else "Unavailable item",
            image_url=image_url,
            quantity=quantity,
            unit_price=unit_price,
            line_total=round(unit_price * quantity, 2),
            status=item.status,
        )

    def _events(self, group: OrderFulfillmentGroup) -> List[SellerOrderEventResponse]:
        events = sorted(group.events or [], key=_event_sort_key)
        if not events:
            return [
                SellerOrderEventResponse(
                    status=group.status,
                    note=None,
                    actor_role="system",
                    created_at=group.created_at or datetime.utcnow(),
                )
            ]
        return [
            SellerOrderEventResponse(
                status=event.status,
                note=event.note,
                actor_role=event.actor_role,
                created_at=event.created_at,
            )
            for event in events
        ]

    def _list_item(
        self, group: OrderFulfillmentGroup, actor_role: str = "seller"
    ) -> SellerOrderListItem:
        order = group.order
        item_count = sum(int(item.quantity or 0) for item in group.items or [])
        return SellerOrderListItem(
            id=group.id,
            order_id=group.order_id,
            order_number=self._order_number(order),
            placed_at=order.created_at,
            buyer_name=self._buyer_name(group, actor_role),
            item_count=item_count,
            subtotal=float(group.subtotal or 0),
            delivery_fee=float(group.delivery_fee or 0),
            delivery_state=group.delivery_state,
            status=group.status,
            order_status=order.status,
            next_action=self._next_action(group.status),
            can_cancel=self._can_cancel(group.status),
        )

    def _detail(
        self, group: OrderFulfillmentGroup, actor_role: str = "seller"
    ) -> SellerOrderDetailResponse:
        item = self._list_item(group, actor_role)
        return SellerOrderDetailResponse(
            **item.model_dump(),
            updated_at=group.updated_at or group.created_at,
            delivery_policy=group.delivery_policy,
            buyer=self._buyer(group, actor_role),
            delivery=self._delivery(group, actor_role),
            items=[self._item(item) for item in group.items or []],
            events=self._events(group),
            allowed_transitions=self._allowed_transitions(group.status),
            carrier=group.carrier,
            tracking_number=group.tracking_number,
            cancellation_reason=group.cancellation_reason,
        )

    # ---------------- reads ----------------
    def list_orders(
        self,
        db: Session,
        seller_id: UUID,
        *,
        status_filter: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        limit: int = 20,
        actor_role: str = "seller",
    ) -> Tuple[List[SellerOrderListItem], int]:
        query = self._base_query(db, seller_id)

        if status_filter:
            query = query.filter(OrderFulfillmentGroup.status == status_filter)
        else:
            # Unpaid carts are not seller work yet. They become visible once
            # payment reconciliation moves the group to `paid`.
            query = query.filter(OrderFulfillmentGroup.status != "pending")

        if search and search.strip():
            term = f"%{search.strip()}%"
            full_name_clause = (
                Order.buyer.has(Profile.name.ilike(term))
                if actor_role == "admin"
                # Phase 12 privacy: the full name only matches orders whose
                # contact the seller can currently see; otherwise only the
                # first name (which is all they are shown) matches.
                else and_(
                    self._full_contact_clause(),
                    Order.buyer.has(Profile.name.ilike(term)),
                )
            )
            query = query.filter(
                or_(
                    cast(Order.id, String).ilike(term),
                    full_name_clause,
                    Order.buyer.has(func.split_part(Profile.name, " ", 1).ilike(term)),
                    OrderFulfillmentGroup.items.any(
                        OrderItem.product.has(Product.name.ilike(term))
                    ),
                )
            )

        total = query.count()

        if status_filter:
            # Actionable queues are oldest first; history is newest first.
            if status_filter in ("pending", "paid", "processing"):
                query = query.order_by(Order.created_at.asc())
            else:
                query = query.order_by(Order.created_at.desc())
        else:
            active = OrderFulfillmentGroup.status.in_(("paid", "processing"))
            query = query.order_by(
                case((active, 0), else_=1).asc(),
                case((active, Order.created_at), else_=None).asc().nulls_last(),
                Order.created_at.desc(),
            )

        rows = (
            query.options(*self._list_options())
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )
        return [self._list_item(group, actor_role) for group in rows], total

    def get_order(
        self,
        db: Session,
        seller_id: UUID,
        group_id: UUID,
        *,
        actor_role: str = "seller",
    ) -> SellerOrderDetailResponse:
        group = (
            self._base_query(db, seller_id)
            .options(*self._detail_options())
            .filter(OrderFulfillmentGroup.id == group_id)
            .first()
        )
        if not group:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )
        return self._detail(group, actor_role)

    def customer_seller_orders(
        self, db: Session, order_id: UUID
    ) -> List[SellerOrderOut]:
        """The customer-facing read of every Seller Order in one Order.

        Exposes each seller's slice (items, status, events, carrier/tracking,
        cancellation reason, refund and receipt-confirmation state) and nothing
        about other customers or the seller's private details. Never returns
        the combined order total — that lives on the Order itself.
        """
        groups = (
            db.query(OrderFulfillmentGroup)
            .options(
                joinedload(OrderFulfillmentGroup.seller),
                joinedload(OrderFulfillmentGroup.items)
                .joinedload(OrderItem.product)
                .joinedload(Product.images),
                joinedload(OrderFulfillmentGroup.events),
            )
            .filter(OrderFulfillmentGroup.order_id == order_id)
            .order_by(OrderFulfillmentGroup.created_at.asc())
            .all()
        )
        if not groups:
            return []

        group_ids = [g.id for g in groups]
        settlements = {
            s.group_id: s
            for s in (
                db.query(SellerSettlement)
                .filter(SellerSettlement.group_id.in_(group_ids))
                .all()
            )
        }
        refunds_by_group: Dict[UUID, OrderGroupRefund] = {}
        for refund in (
            db.query(OrderGroupRefund)
            .filter(OrderGroupRefund.group_id.in_(group_ids))
            .order_by(OrderGroupRefund.created_at.desc())
            .all()
        ):
            refunds_by_group.setdefault(refund.group_id, refund)

        result: List[SellerOrderOut] = []
        for group in groups:
            settlement = settlements.get(group.id)
            refund = refunds_by_group.get(group.id)
            result.append(
                self._customer_seller_order(
                    group,
                    receipt_confirmed=bool(
                        settlement and settlement.status != "pending"
                    ),
                    refund=refund,
                )
            )
        return result

    def _customer_seller_order(
        self,
        group: OrderFulfillmentGroup,
        *,
        receipt_confirmed: bool,
        refund: Optional[OrderGroupRefund],
    ) -> SellerOrderOut:
        items = []
        for item in group.items or []:
            product = item.product
            image_url = None
            if product is not None and product.images:
                image_url = product.images[0].image_url
            unit_price = float(item.price or 0)
            quantity = int(item.quantity or 0)
            items.append(
                SellerOrderItemOut(
                    id=item.id,
                    product_id=item.product_id,
                    name=product.name if product else "Unavailable item",
                    image_url=image_url,
                    quantity=quantity,
                    unit_price=unit_price,
                    line_total=round(unit_price * quantity, 2),
                    status=item.status,
                )
            )

        events = sorted(group.events or [], key=_event_sort_key)
        if not events:
            events_out = [
                SellerOrderEventOut(
                    status=group.status,
                    note=None,
                    actor_role="system",
                    created_at=group.created_at or datetime.utcnow(),
                )
            ]
        else:
            events_out = [
                SellerOrderEventOut(
                    status=event.status,
                    note=event.note,
                    actor_role=event.actor_role,
                    created_at=event.created_at,
                )
                for event in events
            ]

        return SellerOrderOut(
            id=group.id,
            order_id=group.order_id,
            seller_id=group.seller_id,
            seller_name=group.seller_name,
            seller_city=group.seller_city,
            is_main_store=group.is_main_store,
            subtotal=float(group.subtotal or 0),
            delivery_fee=float(group.delivery_fee or 0),
            delivery_policy=group.delivery_policy,
            delivery_state=group.delivery_state,
            status=group.status,
            carrier=group.carrier,
            tracking_number=group.tracking_number,
            cancellation_reason=group.cancellation_reason,
            receipt_confirmed=receipt_confirmed,
            created_at=group.created_at or datetime.utcnow(),
            updated_at=group.updated_at or group.created_at or datetime.utcnow(),
            items=items,
            events=events_out,
            refund=(
                SellerOrderRefundOut(
                    status=refund.status, amount=float(refund.amount)
                )
                if refund
                else None
            ),
        )

    def summary(self, db: Session, seller_id: UUID) -> SellerOrderSummaryResponse:
        rows = (
            self._base_query(db, seller_id)
            .filter(OrderFulfillmentGroup.status != "pending")
            .with_entities(
                OrderFulfillmentGroup.status,
                func.count(OrderFulfillmentGroup.id),
            )
            .group_by(OrderFulfillmentGroup.status)
            .all()
        )
        counts = {key: 0 for key in SUMMARY_STATUSES}
        for group_status, count in rows:
            counts[group_status] = int(count)
        return SellerOrderSummaryResponse(
            counts=counts,
            total=sum(counts.values()),
            needs_action=counts["paid"] + counts["processing"],
        )

    # ---------------- writes ----------------
    def _writable_group(
        self, db: Session, seller_id: UUID, group_id: UUID
    ) -> OrderFulfillmentGroup:
        owned = (
            db.query(OrderFulfillmentGroup.order_id)
            .filter(
                OrderFulfillmentGroup.id == group_id,
                OrderFulfillmentGroup.seller_id == seller_id,
            )
            .first()
        )
        if not owned:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )
        # Lock the parent order first, then the group: the same order payment
        # completion and admin changes use, so concurrent updates never
        # deadlock and the order status is recomputed from committed groups.
        db.query(Order).filter(Order.id == owned.order_id).with_for_update().first()
        group = (
            db.query(OrderFulfillmentGroup)
            .filter(
                OrderFulfillmentGroup.id == group_id,
                OrderFulfillmentGroup.seller_id == seller_id,
            )
            .with_for_update()
            .populate_existing()
            .first()
        )
        if not group:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found",
            )
        return group

    def _add_event(
        self,
        db: Session,
        group: OrderFulfillmentGroup,
        event_status: str,
        *,
        note: Optional[str],
        actor_role: str,
        actor_user_id: Optional[UUID],
    ) -> None:
        db.add(
            OrderFulfillmentEvent(
                group_id=group.id,
                status=event_status,
                actor_user_id=actor_user_id,
                actor_role=actor_role,
                note=note,
                created_at=datetime.utcnow(),
            )
        )
        db.flush()

    def _recompute_order_status(
        self, db: Session, order: Order
    ) -> None:
        db.flush()
        groups = (
            db.query(OrderFulfillmentGroup)
            .filter(OrderFulfillmentGroup.order_id == order.id)
            .all()
        )
        order.status = fulfillment_service.overall_status_from_groups(groups)
        db.flush()

    def _release_stock(
        self, db: Session, items: List[OrderItem]
    ) -> None:
        for item in items:
            product = (
                db.query(Product)
                .filter(Product.id == item.product_id)
                .with_for_update()
                .first()
            )
            if product is None:
                continue
            product.stock_quantity = int(product.stock_quantity or 0) + int(
                item.quantity or 0
            )
            if product.status == "out_of_stock" and product.stock_quantity > 0:
                product.status = "active"

    def _notify_buyer(
        self,
        db: Session,
        group: OrderFulfillmentGroup,
        event_status: str,
        *,
        actor_role: str = "seller",
        reason: Optional[str] = None,
    ) -> None:
        try:
            if actor_role == "admin":
                seller_name = "LEL Store"
            else:
                seller_name = (
                    group.seller.business_name if group.seller else "The seller"
                )
            order_number = self._order_number(group.order)
            messages = {
                "processing": (
                    f"{seller_name} is preparing your items for order "
                    f"#{order_number}."
                ),
                "shipped": (
                    f"{seller_name} has shipped your items for order "
                    f"#{order_number}."
                ),
                "delivered": (
                    f"Your items from {seller_name} for order #{order_number} "
                    "have been delivered."
                ),
                "cancelled": (
                    f"{seller_name} cancelled their part of order "
                    f"#{order_number}."
                ),
            }
            message = messages.get(
                event_status,
                f"{seller_name} updated your items for order #{order_number}.",
            )
            if event_status == "cancelled" and reason:
                message += f" Reason: {reason}"
            if event_status == "shipped" and group.tracking_number:
                message += f" Tracking: {group.tracking_number}."
            send_order_notification(
                db=db,
                user_id=str(group.order.buyer_id),
                order_id=str(group.order_id),
                status=event_status,
                message=message,
                is_seller=False,
                order_data={
                    "order_id": str(group.order_id),
                    "fulfillment_group_id": str(group.id),
                    "seller_id": str(group.seller_id),
                    "seller_name": seller_name,
                    "status": event_status,
                    "actor_role": actor_role,
                },
            )
        except Exception as exc:  # notifications must never fail the action
            logger.warning(
                "Failed to notify buyer for fulfilment group %s: %s",
                group.id,
                exc,
            )

    def update_fulfilment(
        self,
        db: Session,
        seller: StoreProfile,
        group_id: UUID,
        *,
        new_status: str,
        note: Optional[str] = None,
        carrier: Optional[str] = None,
        tracking_number: Optional[str] = None,
        actor_role: str = "seller",
        actor_user_id: Optional[UUID] = None,
    ) -> SellerOrderDetailResponse:
        group = self._writable_group(db, seller.id, group_id)
        allowed = self._allowed_transitions(group.status)
        if new_status not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid fulfilment transition from {group.status} to "
                    f"{new_status}. Allowed: {allowed or 'none'}"
                ),
            )

        if new_status == "shipped":
            if carrier:
                group.carrier = carrier
            if tracking_number:
                group.tracking_number = tracking_number

        group.status = new_status
        for item in group.items or []:
            item.status = new_status

        event_actor = "LEL Store" if actor_role == "admin" else "Seller"
        event_note = note or f"{event_actor} marked the group {new_status}"
        if new_status == "shipped":
            tracking_bits = [
                bit
                for bit in (carrier, tracking_number)
                if bit
            ]
            if tracking_bits:
                event_note += f" ({', '.join(tracking_bits)})"

        self._add_event(
            db,
            group,
            new_status,
            note=event_note,
            actor_role=actor_role,
            actor_user_id=(
                actor_user_id if actor_user_id is not None else seller.user_id
            ),
        )
        self._recompute_order_status(db, group.order)
        self._notify_buyer(
            db, group, new_status, actor_role=actor_role, reason=note
        )
        db.commit()
        db.refresh(group)
        db.refresh(group.order)
        return self._detail(group, actor_role)

    def cancel_group(
        self,
        db: Session,
        seller: StoreProfile,
        group_id: UUID,
        reason: str,
        *,
        actor_role: str = "seller",
        actor_user_id: Optional[UUID] = None,
    ) -> SellerOrderDetailResponse:
        group = self._writable_group(db, seller.id, group_id)
        if not self._can_cancel(group.status):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Order group cannot be cancelled from {group.status}"
                ),
            )

        releasable = [
            item
            for item in group.items or []
            if item.status not in ("delivered", "cancelled")
        ]
        for item in group.items or []:
            item.status = "cancelled"

        was_paid = group.status != "pending"
        group.status = "cancelled"
        group.cancellation_reason = reason
        self._release_stock(db, releasable)
        # Phase 9: a paid group's money goes back to the customer only after
        # an admin approves the refund request created here.
        refund_request = None
        # Main-store (admin) cancellation releases stock only: there is no
        # seller settlement to reverse and no seller refund request to raise.
        if was_paid and actor_role == "seller":
            from core.group_refund_service import group_refund_service
            from core.seller_ledger import settlement_service

            if settlement_service.for_group(db, group.id) is not None:
                refund_request = group_refund_service.request(
                    db, group, reason=f"Seller cancelled: {reason}",
                    role="seller", user_id=seller.user_id,
                )
        self._add_event(
            db,
            group,
            "cancelled",
            note=reason,
            actor_role=actor_role,
            actor_user_id=(
                actor_user_id if actor_user_id is not None else seller.user_id
            ),
        )
        self._recompute_order_status(db, group.order)
        self._notify_buyer(
            db, group, "cancelled", actor_role=actor_role, reason=reason
        )
        if refund_request is not None:
            from core.seller_notifications import defer

            defer(db, _notify_admins_refund_requested, refund_request.id)
        db.commit()
        db.refresh(group)
        db.refresh(group.order)
        return self._detail(group, actor_role)


def _notify_admins_refund_requested(
    db: Session, refund_id: UUID
) -> None:
    """Post-commit admin alert for a seller-cancelled paid group awaiting refund."""
    from core.system_settings_service import system_settings_service

    refund = (
        db.query(OrderGroupRefund)
        .filter(OrderGroupRefund.id == refund_id)
        .first()
    )
    if refund is None:
        return
    seller = (
        db.query(StoreProfile)
        .filter(StoreProfile.id == refund.seller_id)
        .first()
    )
    seller_name = seller.business_name if seller else "A seller"
    try:
        system_settings_service.notify_admins(
            db, event_key="system_alert", priority="high",
            title="Refund awaiting approval",
            message=(
                f"{seller_name} cancelled a paid order. Approve the "
                f"₦{refund.amount:,.2f} refund to the customer."
            ),
            data={
                "refund_id": str(refund.id),
                "order_id": str(refund.order_id),
                "group_id": str(refund.group_id) if refund.group_id else None,
                "seller_id": str(refund.seller_id),
            },
        )
    except Exception:
        logger.exception("Non-fatal: refund approval notification failed")


seller_order_service = SellerOrderService()
