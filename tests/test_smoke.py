"""Phase 0 smoke tests.

Purpose is a green baseline, not feature coverage: prove the app imports,
auth tokens round-trip, the isolated DB works, and the two delivery-fee rules
that everything else will build on behave as documented.
"""

from decimal import Decimal

from core.auth import create_access_token, decode_token
from core.config import settings
from core.delivery_service import resolve_delivery_fee
from core.model import Address, DeliveryState, SystemSettings


def _settings(db, base="1500.00"):
    row = SystemSettings(scope="default", base_delivery_price=Decimal(base))
    db.add(row)
    db.commit()
    return row


def _address(state=None):
    # Transient on purpose: resolve_delivery_fee only reads .delivery_state.
    return Address(
        title="Home",
        street_address="1 Test Road",
        city="Ikeja",
        state_province="Lagos",
        postal_code="100001",
        country="Nigeria",
        delivery_state=state,
    )


def test_health(client):
    response = client.head("/")
    assert response.status_code == 200


def test_access_token_roundtrip():
    token = create_access_token({"sub": "user-1", "role": "customer"})
    payload = decode_token(token, settings.SECRET_KEY)
    assert payload["sub"] == "user-1"
    assert payload["role"] == "customer"


def test_products_list_empty(client):
    response = client.get("/products/")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["data"] == []


def test_delivery_fee_uses_base_price(db):
    _settings(db)

    assert resolve_delivery_fee(db, _address()) == Decimal("1500.00")


def test_delivery_fee_uses_active_state_price(db):
    _settings(db)
    state = DeliveryState(
        state_name="Lagos", delivery_price=Decimal("3000.00"), is_active=True
    )
    db.add(state)
    db.commit()

    assert resolve_delivery_fee(db, _address(state)) == Decimal("3000.00")


def test_delivery_fee_inactive_state_falls_back_to_base(db):
    _settings(db)
    state = DeliveryState(
        state_name="Lagos", delivery_price=Decimal("3000.00"), is_active=False
    )
    db.add(state)
    db.commit()

    assert resolve_delivery_fee(db, _address(state)) == Decimal("1500.00")


def test_delivery_fee_null_state_price_falls_back_to_base(db):
    _settings(db)
    state = DeliveryState(
        state_name="Lagos", delivery_price=None, is_active=True
    )
    db.add(state)
    db.commit()

    assert resolve_delivery_fee(db, _address(state)) == Decimal("1500.00")
