"""Phase 5: seller delivery configuration."""

from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from core.auth import create_access_token
from core.delivery_service import resolve_delivery_fee
from core.model import (
    DeliveryState,
    SellerDeliveryState,
    StoreProfile,
    SystemSettings,
    User,
)
from core.seller_delivery_service import seller_delivery_service

PASSWORD = "SellerPass1!"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _register(client, db, seller_type="retailer", business_name="Ada Gadgets"):
    email = f"seller-{uuid4().hex[:8]}@example.com"
    response = client.post(
        "/auth/register/seller",
        json={
            "email": email,
            "password": PASSWORD,
            "full_name": "Ada Seller",
            "phone": "08012345678",
            "business_name": business_name,
            "seller_type": seller_type,
        },
    )
    assert response.status_code == 201, response.text
    token = response.json()["access_token"]
    seller_id = client.get("/seller/profile", headers=_auth(token)).json()["id"]
    _complete_onboarding(client, db, token)
    return token, seller_id


def _complete_onboarding(client, db, token):
    state = db.query(DeliveryState).filter(DeliveryState.state_name == "Lagos").first()
    if not state:
        state = DeliveryState(state_name="Lagos", delivery_price=1500, is_active=True)
        db.add(state)
        db.commit()
        db.refresh(state)
    response = client.put(
        "/seller/onboarding",
        headers=_auth(token),
        json={
            "contact_email": "store@example.com",
            "contact_phone": "08012345678",
            "store_state_id": str(state.id),
            "store_city": "Ikeja",
            "store_address": "1 Test Road",
        },
    )
    assert response.status_code == 200, response.text


def _activate(db, seller_id):
    seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).one()
    seller.account_status = "active"
    seller.kyc_status = "approved"
    db.commit()
    return seller


def _money(value):
    return Decimal(str(value))


def _overview(client, token):
    response = client.get("/seller/delivery", headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


def _by_state(overview):
    return {item["state_name"]: item for item in overview["states"]}


# ---------------- Coverage CRUD ----------------


def test_seller_configures_coverage_and_sees_all_states(client, db):
    token, seller_id = _register(client, db)
    _activate(db, seller_id)

    initial = _overview(client, token)
    assert len(initial["states"]) == 37  # 36 states + FCT
    assert initial["configured_count"] == 0
    assert initial["active_count"] == 0

    lagos = client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={"delivery_price": 3000, "is_active": True},
    )
    assert lagos.status_code == 200, lagos.text
    assert lagos.json()["state_name"] == "Lagos"
    assert _money(lagos.json()["delivery_price"]) == Decimal("3000.00")

    # "abuja" and surrounding whitespace are normalised to the canonical FCT.
    fct = client.put(
        "/seller/delivery/states/ abuja ",
        headers=_auth(token),
        json={"delivery_price": 3500},
    )
    assert fct.status_code == 200, fct.text
    assert fct.json()["state_name"] == "FCT"

    overview = _overview(client, token)
    states = _by_state(overview)
    assert overview["configured_count"] == 2
    assert overview["active_count"] == 2
    assert states["Lagos"]["configured"] is True
    assert states["Lagos"]["is_active"] is True
    assert states["FCT"]["delivery_price"] is not None
    assert states["Kano"] == {
        "state_name": "Kano",
        "delivery_price": None,
        "is_active": False,
        "estimated_days_min": None,
        "estimated_days_max": None,
        "configured": False,
    }

    # Deactivating without a price clears the price and stops coverage.
    paused = client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={"is_active": False},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["is_active"] is False
    assert paused.json()["delivery_price"] is None

    overview = _overview(client, token)
    assert overview["configured_count"] == 2
    assert overview["active_count"] == 1
    assert _by_state(overview)["Lagos"]["is_active"] is False

    # Re-activating requires a price again.
    missing_price = client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={"is_active": True},
    )
    assert missing_price.status_code == 400

    resumed = client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={"delivery_price": 3200, "is_active": True},
    )
    assert resumed.status_code == 200, resumed.text
    assert _money(resumed.json()["delivery_price"]) == Decimal("3200.00")


def test_bulk_upsert_is_atomic(client, db):
    token, seller_id = _register(client, db)
    _activate(db, seller_id)

    created = client.post(
        "/seller/delivery/states/bulk",
        headers=_auth(token),
        json={
            "states": [
                {"state_name": "Lagos", "delivery_price": 3000},
                {"state_name": "Oyo", "delivery_price": 4000},
                {"state_name": "Kano", "is_active": False},
            ]
        },
    )
    assert created.status_code == 200, created.text
    assert {row["state_name"] for row in created.json()} == {"Lagos", "Oyo", "Kano"}

    overview = _overview(client, token)
    assert overview["configured_count"] == 3
    assert overview["active_count"] == 2
    assert _by_state(overview)["Kano"]["delivery_price"] is None

    duplicate = client.post(
        "/seller/delivery/states/bulk",
        headers=_auth(token),
        json={
            "states": [
                {"state_name": "Lagos", "delivery_price": 1000},
                {"state_name": "lagos", "delivery_price": 2000},
            ]
        },
    )
    assert duplicate.status_code == 400

    unknown = client.post(
        "/seller/delivery/states/bulk",
        headers=_auth(token),
        json={
            "states": [
                {"state_name": "Abuja", "delivery_price": 2500},
                {"state_name": "Atlantis", "delivery_price": 9000},
            ]
        },
    )
    assert unknown.status_code == 400
    # Atomic: the valid "Abuja" item in the rejected request was not written.
    assert _overview(client, token)["configured_count"] == 3

    active_without_price = client.post(
        "/seller/delivery/states/bulk",
        headers=_auth(token),
        json={"states": [{"state_name": "Enugu", "is_active": True}]},
    )
    assert active_without_price.status_code == 400
    assert _overview(client, token)["configured_count"] == 3


def test_seller_delivery_is_isolated_per_seller(client, db):
    first_token, first_id = _register(client, db)
    second_token, second_id = _register(client, db, business_name="Bola Motors")
    _activate(db, first_id)
    _activate(db, second_id)

    client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(first_token),
        json={"delivery_price": 3000},
    )

    first = _by_state(_overview(client, first_token))
    second = _by_state(_overview(client, second_token))
    assert first["Lagos"]["delivery_price"] is not None
    assert second["Lagos"]["configured"] is False

    client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(second_token),
        json={"delivery_price": 9000},
    )

    assert _money(_by_state(_overview(client, first_token))["Lagos"]["delivery_price"]) == Decimal("3000.00")
    assert _money(_by_state(_overview(client, second_token))["Lagos"]["delivery_price"]) == Decimal("9000.00")

    assert seller_delivery_service.resolve_fee(db, first_id, "Lagos") == Decimal("3000.00")
    assert seller_delivery_service.resolve_fee(db, second_id, "Lagos") == Decimal("9000.00")


def test_pending_seller_can_read_but_not_write(client, db):
    token, _ = _register(client, db)  # still pending, not activated

    assert _overview(client, token)["configured_count"] == 0

    assert (
        client.put(
            "/seller/delivery/states/Lagos",
            headers=_auth(token),
            json={"delivery_price": 3000},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/seller/delivery/states/bulk",
            headers=_auth(token),
            json={"states": [{"state_name": "Lagos", "delivery_price": 3000}]},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            "/seller/delivery/states/Lagos", headers=_auth(token)
        ).status_code
        == 403
    )


def test_customer_cannot_access_seller_delivery(client, db):
    user = User(
        email=f"customer-{uuid4().hex[:8]}@example.com",
        role="customer",
        hashed_password="x",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    token = create_access_token({"sub": str(user.id), "role": "customer"})

    assert client.get("/seller/delivery", headers=_auth(token)).status_code == 403


def test_delete_removes_coverage(client, db):
    token, seller_id = _register(client, db)
    _activate(db, seller_id)

    client.put(
        "/seller/delivery/states/Oyo",
        headers=_auth(token),
        json={"delivery_price": 4000},
    )
    assert _overview(client, token)["configured_count"] == 1

    deleted = client.delete("/seller/delivery/states/Oyo", headers=_auth(token))
    assert deleted.status_code == 204
    assert _overview(client, token)["configured_count"] == 0
    assert (
        db.query(SellerDeliveryState)
        .filter(SellerDeliveryState.seller_id == seller_id)
        .count()
        == 0
    )

    assert (
        client.delete("/seller/delivery/states/Oyo", headers=_auth(token)).status_code
        == 404
    )


def test_invalid_state_and_price_are_rejected(client, db):
    token, seller_id = _register(client, db)
    _activate(db, seller_id)

    assert (
        client.put(
            "/seller/delivery/states/Atlantis",
            headers=_auth(token),
            json={"delivery_price": 1000},
        ).status_code
        == 400
    )
    assert (
        client.put(
            "/seller/delivery/states/Lagos",
            headers=_auth(token),
            json={"delivery_price": -1},
        ).status_code
        == 400
    )


def test_resolver_only_returns_active_coverage(client, db):
    token, seller_id = _register(client, db)
    _activate(db, seller_id)

    assert seller_delivery_service.resolve_fee(db, seller_id, "Lagos") is None
    assert seller_delivery_service.serves(db, seller_id, "Lagos") is False

    client.put(
        "/seller/delivery/states/FCT",
        headers=_auth(token),
        json={"delivery_price": 3500, "is_active": True},
    )
    client.put(
        "/seller/delivery/states/Kano",
        headers=_auth(token),
        json={"delivery_price": 5000, "is_active": False},
    )

    # Aliases resolve to the stored canonical name.
    assert seller_delivery_service.resolve_fee(db, seller_id, "abuja") == Decimal("3500.00")
    assert seller_delivery_service.resolve_fee(db, seller_id, " lagos ") is None
    assert seller_delivery_service.resolve_fee(db, seller_id, "Kano") is None
    assert seller_delivery_service.resolve_fee(db, seller_id, "Atlantis") is None
    assert seller_delivery_service.serves(db, seller_id, "FCT") is True


def test_main_store_delivery_is_unaffected(client, db):
    settings = (
        db.query(SystemSettings).filter(SystemSettings.scope == "default").first()
    )
    if not settings:
        settings = SystemSettings(scope="default", base_delivery_price=1000)
        db.add(settings)
    else:
        settings.base_delivery_price = 1000
    db.commit()

    lagos = DeliveryState(state_name="Lagos", delivery_price=1500, is_active=True)
    db.add(lagos)
    db.commit()
    db.refresh(lagos)

    no_override = SimpleNamespace(delivery_state=None)
    address = SimpleNamespace(delivery_state=lagos)

    assert resolve_delivery_fee(db, address) == Decimal("1500.00")
    assert resolve_delivery_fee(db, no_override) == Decimal("1000.00")

    token, seller_id = _register(client, db)
    _activate(db, seller_id)
    client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={"delivery_price": 3000},
    )

    # Seller coverage lives in its own table and never changes main-store fees.
    assert resolve_delivery_fee(db, address) == Decimal("1500.00")
    assert resolve_delivery_fee(db, no_override) == Decimal("1000.00")
    assert db.query(DeliveryState).count() == 1
    assert db.query(SellerDeliveryState).count() == 1


# ---------------- Step 6: estimated delivery days ----------------


def test_estimated_delivery_days_round_trip_and_validation(client, db):
    token, seller_id = _register(client, db)
    _activate(db, seller_id)

    created = client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={
            "delivery_price": 2500,
            "is_active": True,
            "estimated_days_min": 1,
            "estimated_days_max": 2,
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert (body["estimated_days_min"], body["estimated_days_max"]) == (1, 2)

    lagos = _by_state(_overview(client, token))["Lagos"]
    assert (lagos["estimated_days_min"], lagos["estimated_days_max"]) == (1, 2)

    # One-sided windows and inverted windows are rejected.
    for days in (
        {"estimated_days_min": 2},
        {"estimated_days_max": 3},
        {"estimated_days_min": 4, "estimated_days_max": 2},
    ):
        bad = client.put(
            "/seller/delivery/states/Oyo",
            headers=_auth(token),
            json={"delivery_price": 3000, "is_active": True, **days},
        )
        assert bad.status_code == 400, days
    assert _by_state(_overview(client, token))["Oyo"]["configured"] is False

    # Inactive states clear the price and estimated window.
    cleared = client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={"is_active": False},
    )
    assert cleared.status_code == 200, cleared.text
    assert (
        cleared.json()["estimated_days_min"],
        cleared.json()["estimated_days_max"],
    ) == (None, None)

    bulk = client.post(
        "/seller/delivery/states/bulk",
        headers=_auth(token),
        json={
            "states": [
                {
                    "state_name": "Oyo",
                    "delivery_price": 4000,
                    "estimated_days_min": 2,
                    "estimated_days_max": 4,
                }
            ]
        },
    )
    assert bulk.status_code == 200, bulk.text
    oyo = _by_state(_overview(client, token))["Oyo"]
    assert (oyo["estimated_days_min"], oyo["estimated_days_max"]) == (2, 4)
