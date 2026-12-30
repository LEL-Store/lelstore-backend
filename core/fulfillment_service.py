"""Mixed-cart fulfilment grouping and per-seller delivery (phase 6).

A customer cart can contain products from the main LEL Store and from several
independent sellers. Checkout must charge delivery once for the main store
(main-store rules) and once per seller (that seller's own coverage/price),
then persist the split so later price changes never rewrite a placed order.

This module owns that split. It intentionally does **not** inherit seller
delivery from the main store and does not let sellers use main-store free
delivery. Main-store lines keep using `core.delivery_service`.
"""

from datetime import datetime
from decimal import Decimal
from typing import Dict, Iterable, List, Optional
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from core.delivery_service import resolve_delivery_fee
from core.model import (
    Address,
    Order,
    OrderFulfillmentEvent,
    OrderFulfillmentGroup,
    OrderItem,
    StoreProfile,
)
from core.nigeria_states import normalize_state_name
from core.seller_delivery_service import seller_delivery_service
from core.store_service import get_main_store


def _money(value) -> Decimal:
    return Decimal(str(value or 0))


class FulfillmentService:
    # ---------------- helpers ----------------
    def destination_state(self, address: Optional[Address]) -> Optional[str]:
        """Canonical Nigerian state for an address, or None if unknown."""
        if address is None:
            return None
        delivery_state = getattr(address, "delivery_state", None)
        if delivery_state is not None and delivery_state.state_name:
            return normalize_state_name(delivery_state.state_name)
        return normalize_state_name(getattr(address, "state_province", None))

    def _seller_is_sellable(self, seller: Optional[StoreProfile]) -> bool:
        if seller is None:
            return False
        if seller.is_main_store:
            return True
        return (
            seller.account_status == "active"
            and seller.kyc_status == "approved"
        )

    def product_has_open_orders(self, db: Session, product_id) -> bool:
        """True when an order line for this product is still owed to a buyer.

        The legacy guards only checked ``Order.status in (pending, processing)``,
        which let paid/partially fulfilled orders slip through and allowed a
        listing to be removed while its items were still unfulfilled. Item
        status is kept in sync with each fulfilment group, so checking the item
        (and ignoring a fully cancelled parent order) covers both legacy orders
        and multi-seller orders with partial fulfilment.
        """
        return (
            db.query(OrderItem.id)
            .join(Order, Order.id == OrderItem.order_id)
            .filter(
                OrderItem.product_id == product_id,
                Order.status != "cancelled",
                OrderItem.status.in_(
                    ("pending", "processing", "paid", "shipped")
                ),
            )
            .first()
            is not None
        )

    def assert_product_sellable(self, product) -> None:
        seller = getattr(product, "seller", None)
        if not self._seller_is_sellable(seller):
            name = getattr(seller, "business_name", "This seller")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{name} is not currently accepting orders.",
            )

    # ---------------- grouping ----------------
    def group_items_by_seller(
        self, order: Order
    ) -> Dict[UUID, List[OrderItem]]:
        groups: Dict[UUID, List[OrderItem]] = {}
        for item in order.order_items or []:
            product = item.product
            if product is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="An item in your cart is no longer available.",
                )
            self.assert_product_sellable(product)
            groups.setdefault(product.seller_id, []).append(item)
        return groups

    def _subtotal(self, items: Iterable[OrderItem]) -> Decimal:
        return sum(
            (
                _money(item.price) * int(item.quantity or 0)
                for item in items
            ),
            Decimal("0.00"),
        )

    # ---------------- checkout rebuild ----------------
    def rebuild_for_checkout(
        self,
        db: Session,
        order: Order,
        address: Optional[Address],
        delivery_type: str,
    ) -> List[OrderFulfillmentGroup]:
        """Replace any previous grouping with the authoritative one.

        Called by checkout after the buyer has chosen delivery vs pickup. The
        whole order total is recalculated here; nothing is trusted from the
        client.
        """
        main_store = get_main_store(db)
        grouped = self.group_items_by_seller(order)
        destination = self.destination_state(address)

        if delivery_type == "pickup" and any(
            seller_id != main_store.id for seller_id in grouped
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Pickup is only available for LEL Store items. "
                    "Remove seller items or choose delivery."
                ),
            )

        if delivery_type == "delivery" and any(
            seller_id != main_store.id for seller_id in grouped
        ) and not destination:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "We couldn't determine your delivery state. "
                    "Choose a delivery address in a supported state."
                ),
            )

        main_store_fee = (
            resolve_delivery_fee(db, address)
            if delivery_type == "delivery"
            else Decimal("0.00")
        )

        # Price every group *before* touching the previous split, so a seller
        # who does not serve the destination rejects the whole checkout without
        # leaving the order half-rebuilt.
        planned = []
        for seller_id, items in grouped.items():
            subtotal = self._subtotal(items)
            is_main = seller_id == main_store.id

            if is_main:
                policy = "pickup" if delivery_type == "pickup" else "main_store"
                fee = Decimal("0.00") if delivery_type == "pickup" else main_store_fee
            else:
                seller = items[0].product.seller
                fee = seller_delivery_service.resolve_fee(
                    db, seller_id, destination
                )
                if fee is None:
                    name = getattr(seller, "business_name", "This seller")
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"{name} does not deliver to {destination}. "
                            "Remove their items or choose a different address."
                        ),
                    )
                policy = "seller"

            planned.append(
                {
                    "seller_id": seller_id,
                    "items": items,
                    "subtotal": subtotal,
                    "delivery_fee": _money(fee),
                    "delivery_policy": policy,
                }
            )

        # Clear the previous split. ON DELETE SET NULL detaches items, so a
        # failed rebuild never leaves dangling item references.
        for old_group in list(order.fulfillment_groups or []):
            db.delete(old_group)
        db.flush()
        db.expire(order, ["fulfillment_groups"])

        new_groups: List[OrderFulfillmentGroup] = []
        for entry in planned:
            group = OrderFulfillmentGroup(
                order_id=order.id,
                seller_id=entry["seller_id"],
                subtotal=entry["subtotal"],
                delivery_fee=entry["delivery_fee"],
                delivery_policy=entry["delivery_policy"],
                delivery_state=(
                    None
                    if entry["delivery_policy"] == "pickup"
                    else destination
                ),
                status="pending",
            )
            db.add(group)
            db.flush()
            for item in entry["items"]:
                item.fulfillment_group_id = group.id
            db.add(
                OrderFulfillmentEvent(
                    group_id=group.id,
                    status="pending",
                    actor_role="system",
                    note="Fulfilment group created at checkout",
                    created_at=datetime.utcnow(),
                )
            )
            new_groups.append(group)

        total_delivery = sum(
            (group.delivery_fee for group in new_groups), Decimal("0.00")
        )
        order.delivery_fee = total_delivery
        order.total_amount = self._subtotal(
            [item for items in grouped.values() for item in items]
        ) + total_delivery
        db.flush()
        return new_groups

    # ---------------- cart mutations ----------------
    def reconcile_after_item_change(self, db: Session, order: Order) -> None:
        """Keep group subtotals and the order fee honest after cart edits.

        New items join their seller's existing group when there is one. Items
        from a seller without a group stay ungrouped until the next checkout,
        where their delivery is priced. Empty groups are removed and their
        delivery fee drops out of the order total immediately.
        """
        # Cart mutations may leave a deleted item attached to the in-memory
        # collection; flush first, then reload items and groups from the DB so
        # the recalculation sees what actually persists.
        db.flush()
        db.expire(order, ["order_items", "fulfillment_groups"])
        groups = list(order.fulfillment_groups or [])
        if not groups:
            # Not checked out yet: no split to maintain, but the cart total
            # must still follow its items (plus any fee already set).
            order.total_amount = self._subtotal(order.order_items) + _money(
                order.delivery_fee
            )
            db.flush()
            return

        by_seller = {
            group.seller_id: group for group in groups
        }
        items_by_group: Dict[UUID, List[OrderItem]] = {g.id: [] for g in groups}

        for item in order.order_items or []:
            group = item.fulfillment_group
            if group is None and item.product is not None:
                group = by_seller.get(item.product.seller_id)
                if group is not None:
                    item.fulfillment_group_id = group.id
                    item.fulfillment_group = group
            if group is not None and group.id in items_by_group:
                items_by_group[group.id].append(item)

        for group in groups:
            items = items_by_group.get(group.id, [])
            if not items:
                db.delete(group)
                continue
            group.subtotal = self._subtotal(items)

        db.flush()
        remaining = (
            db.query(OrderFulfillmentGroup)
            .filter(OrderFulfillmentGroup.order_id == order.id)
            .all()
        )
        order.delivery_fee = sum(
            (_money(group.delivery_fee) for group in remaining),
            Decimal("0.00"),
        )
        order.total_amount = self._subtotal(order.order_items) + _money(
            order.delivery_fee
        )
        db.flush()

    # ---------------- status sync ----------------
    _STATUS_RANK = {
        "pending": 0,
        "processing": 1,
        "paid": 2,
        "shipped": 3,
        "delivered": 4,
        "cancelled": 5,
    }

    def sync_group_status(
        self, db: Session, order_id: UUID, new_status: str
    ) -> int:
        """Apply an order-level status to fulfilment groups.

        Only concrete group statuses are accepted. Order-level partial states
        (`partially_*`) are derived across sellers and must not be copied onto
        a single group; phase 7 will set group statuses directly.
        """
        target_rank = self._STATUS_RANK.get(new_status)
        if target_rank is None:
            return 0

        groups = (
            db.query(OrderFulfillmentGroup)
            .filter(OrderFulfillmentGroup.order_id == order_id)
            .all()
        )
        updated = 0
        for group in groups:
            current_rank = self._STATUS_RANK.get(group.status, -1)
            if new_status == "cancelled" or current_rank <= target_rank:
                if group.status != new_status:
                    group.status = new_status
                    db.add(
                        OrderFulfillmentEvent(
                            group_id=group.id,
                            status=new_status,
                            actor_role="system",
                            note="Status synchronized with the order/payment",
                            created_at=datetime.utcnow(),
                        )
                    )
                    updated += 1
        db.flush()
        return updated

    def overall_status_from_groups(self, groups: List[OrderFulfillmentGroup]) -> str:
        """Reduce group statuses to the legacy order-level status.

        Phase 7 will own richer per-seller transitions; this keeps the
        customer-facing order status coherent until then.
        """
        if not groups:
            return "pending"
        statuses = [group.status for group in groups]
        if all(s == "delivered" for s in statuses):
            return "delivered"
        if all(s == "cancelled" for s in statuses):
            return "cancelled"
        if any(s == "cancelled" for s in statuses):
            return "partially_cancelled"
        if any(s == "delivered" for s in statuses):
            return "partially_delivered"
        if all(s == "shipped" for s in statuses):
            return "shipped"
        if any(s == "shipped" for s in statuses):
            return "partially_shipped"
        if all(s == "paid" for s in statuses):
            return "paid"
        if any(s == "processing" for s in statuses):
            return "processing"
        return "pending"


fulfillment_service = FulfillmentService()
