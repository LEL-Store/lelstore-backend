"""Sellers finishing their groups at the same moment must not lose the order status.

Each seller update recomputes the order status from all groups. Without the
order lock, two concurrent updates each see the other's group as unfinished
and the order ends at "partially_delivered" even though everything arrived.
"""

import threading
from uuid import UUID

from sqlalchemy.orm import sessionmaker

from core.model import Order, OrderFulfillmentGroup, StoreProfile
from core.seller_order_service import seller_order_service
from tests.test_seller_orders import _mixed_order


def _advance(engine, seller_id, group_id, statuses, barrier, errors):
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    session = Session()
    try:
        seller = session.get(StoreProfile, seller_id)
        for status in statuses[:-1]:
            seller_order_service.update_fulfilment(session, seller, group_id, new_status=status)
        barrier.wait(timeout=10)
        seller_order_service.update_fulfilment(session, seller, group_id, new_status=statuses[-1])
    except Exception as exc:  # surfaced to the test thread
        errors.append(exc)
    finally:
        session.close()


def test_concurrent_seller_deliveries_mark_order_delivered(client, db, engine):
    ctx = _mixed_order(client, db, with_main=False, with_seller_b=True)
    steps = ["processing", "shipped", "delivered"]
    barrier = threading.Barrier(2)
    errors = []
    threads = [
        threading.Thread(
            target=_advance,
            args=(engine, ctx[seller].id, UUID(ctx[group]), steps, barrier, errors),
        )
        for seller, group in (("seller_a", "group_a_id"), ("seller_b", "group_b_id"))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors

    db.expire_all()
    groups = db.query(OrderFulfillmentGroup).filter(
        OrderFulfillmentGroup.order_id == ctx["order_id"]
    ).all()
    assert {g.status for g in groups} == {"delivered"}
    order = db.query(Order).filter(Order.id == ctx["order_id"]).one()
    assert order.status == "delivered"
