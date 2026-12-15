"""Cart pricing, cart lookup and release of stock held by idle carts."""

from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import update

from core.cart_cleanup import release_stale_carts
from core.model import Order, OrderItem, Payment, Product
from core.order import order_service
from schemas.order import OrderItemCreate
from tests.test_payment_integrity import make_customer, make_product


def _cart(db, buyer, product, qty=2):
    order = order_service.create_order(
        db, buyer.id, OrderItemCreate(product_id=product.id, quantity=qty), price=product.price
    )
    db.refresh(product)
    return order


def _age(db, order, days):
    old = datetime.utcnow() - timedelta(days=days)
    db.execute(update(Order).where(Order.id == order.id).values(updated_at=old))
    db.execute(
        update(OrderItem)
        .where(OrderItem.order_id == order.id)
        .values(created_at=old, updated_at=old)
    )
    db.commit()


# ------------------------------------------------------------ pricing
def test_readding_a_product_moves_the_line_to_current_price(db):
    buyer = make_customer(db)
    product = make_product(db, price="10000.00")
    order = _cart(db, buyer, product, qty=1)

    product.discount_percent = Decimal("10")
    db.commit()
    order_service.create_order_item(db, order.id, product.id, 1, price=Decimal("9000.00"))

    db.refresh(order)
    (item,) = order.order_items
    assert item.quantity == 2
    assert Decimal(item.price) == Decimal("9000.00")
    assert Decimal(order.total_amount) == Decimal("18000.00")


def test_checkout_reprice_applies_current_prices(db):
    buyer = make_customer(db)
    product = make_product(db, price="10000.00")
    product.discount_percent = Decimal("20")
    db.commit()
    order = _cart(db, buyer, product, qty=2)
    order.order_items[0].price = Decimal("8000.00")
    db.commit()

    # The sale ends before checkout.
    product.discount_percent = None
    db.commit()
    changed = order_service.reprice_cart(db, order)

    assert changed == [order.order_items[0].id]
    assert Decimal(order.order_items[0].price) == Decimal("10000.00")
    assert Decimal(order.total_amount) == Decimal("20000.00")


def test_cart_lookup_ignores_referral_reward_orders(db):
    buyer = make_customer(db)
    reward = Order(
        buyer_id=buyer.id, total_amount=Decimal("1500.00"),
        status="pending", order_type="referral_reward",
    )
    db.add(reward)
    db.commit()

    assert order_service.get_orders_by_status(db, buyer.id, "pending") is None


# --------------------------------------------------------- stale carts
def test_idle_cart_is_emptied_and_stock_returned(db):
    buyer = make_customer(db)
    product = make_product(db, stock=10)
    order = _cart(db, buyer, product, qty=3)
    assert product.stock_quantity == 7
    _age(db, order, days=8)

    assert release_stale_carts(db, days=7) == 1

    db.expire_all()
    assert db.query(Order).filter(Order.id == order.id).first() is None
    assert db.query(Product).get(product.id).stock_quantity == 10


def test_recent_paying_and_reward_carts_are_kept(db):
    buyer = make_customer(db)
    product = make_product(db, stock=20)

    recent = _cart(db, buyer, product, qty=1)
    _age(db, recent, days=2)

    other = make_customer(db)
    paying = _cart(db, other, product, qty=1)
    _age(db, paying, days=30)
    db.add(Payment(
        order_id=paying.id, buyer_id=other.id, amount=Decimal("10000.00"),
        status="pending", payment_category="order", transaction_id="LEL_PAYING01",
    ))
    db.commit()

    third = make_customer(db)
    reward = Order(
        buyer_id=third.id, total_amount=Decimal("0"),
        status="pending", order_type="referral_reward",
    )
    db.add(reward)
    db.commit()
    _age(db, reward, days=30)

    assert release_stale_carts(db, days=7) == 0
    assert db.query(Order).count() == 3
