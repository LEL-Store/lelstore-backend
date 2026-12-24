"""Compulsory seller onboarding: contact details and store location."""

from datetime import datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from core.auth import create_access_token
from core.model import (
    Category,
    DeliveryState,
    SellerKycRequirement,
    StoreProfile,
    User,
)

PASSWORD = "SellerPass1!"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _admin_token(db):
    user = User(
        email=f"admin-{uuid4().hex[:8]}@example.com",
        role="admin",
        hashed_password="x",
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return create_access_token({"sub": str(user.id), "role": "admin"})


def _register(client, **overrides):
    email = overrides.pop("email", f"seller-{uuid4().hex[:8]}@example.com")
    payload = {
        "email": email,
        "password": PASSWORD,
        "full_name": "Ada Seller",
        "phone": "08012345678",
        "business_name": "Ada Gadgets",
        "seller_type": "retailer",
    }
    payload.update(overrides)
    response = client.post("/auth/register/seller", json=payload)
    assert response.status_code == 201, response.text
    token = response.json()["access_token"]
    seller_id = client.get("/seller/profile", headers=_auth(token)).json()["id"]
    return token, seller_id, email


def _state(db, name="Lagos", active=True):
    state = db.query(DeliveryState).filter(DeliveryState.state_name == name).first()
    if not state:
        state = DeliveryState(
            state_name=name, delivery_price=1500, is_active=active
        )
        db.add(state)
        db.commit()
        db.refresh(state)
    return state


def _complete_onboarding(client, token, state_id):
    response = client.put(
        "/seller/onboarding",
        headers=_auth(token),
        json={
            "contact_email": "store@example.com",
            "contact_phone": "08012345678",
            "store_state_id": str(state_id),
            "store_city": "Ikeja",
            "store_address": "1 Test Road",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _activate(db, seller_id):
    seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).one()
    seller.account_status = "active"
    seller.kyc_status = "approved"
    db.commit()
    return seller


def _requirement(db, name="Government ID"):
    requirement = SellerKycRequirement(
        name=name,
        is_required=True,
        is_active=True,
        display_order=1,
    )
    db.add(requirement)
    db.commit()
    db.refresh(requirement)
    return requirement


def _identity(client, token):
    return client.put(
        "/seller/kyc/identity",
        headers=_auth(token),
        data={
            "full_legal_name": "Ada Chidinma Seller",
            "date_of_birth": "1990-05-14",
            "id_type": "nin",
            "id_number": "12345678901",
        },
        files={"file": ("identity.png", b"\x89PNG\r\n\x1a\nfake-png", "image/png")},
    )


def _upload(client, token, requirement_id):
    return client.post(
        "/seller/kyc/documents",
        headers=_auth(token),
        data={"requirement_id": str(requirement_id)},
        files={"file": ("id.pdf", b"%PDF-1.4", "application/pdf")},
    )


# ---------------- Registration and onboarding ----------------


def test_signup_does_not_collect_contact_or_location(client):
    token, _, email = _register(
        client,
        contact_email="ignored@example.com",
        contact_phone="08099999999",
    )

    profile = client.get("/seller/profile", headers=_auth(token)).json()
    assert profile["contact_email"] is None
    assert profile["contact_phone"] is None
    assert profile["store_state_id"] is None
    assert profile["onboarding_complete"] is False
    assert profile["onboarding_completed_at"] is None

    status = client.get("/seller/status", headers=_auth(token)).json()
    assert status["onboarding_complete"] is False
    assert set(status["missing_onboarding_fields"]) == {
        "contact_email",
        "contact_phone",
        "store_state_id",
        "store_city",
        "store_address",
    }


def test_onboarding_lists_existing_states_including_inactive(client, db):
    _state(db, "Lagos", active=True)
    _state(db, "Kano", active=False)
    token, _, _ = _register(client)

    onboarding = client.get("/seller/onboarding", headers=_auth(token))
    assert onboarding.status_code == 200, onboarding.text
    states = {item["state_name"]: item for item in onboarding.json()["states"]}
    assert states["Lagos"]["is_active"] is True
    assert states["Kano"]["is_active"] is False


def test_completing_onboarding_sets_timestamp_and_reports_complete(client, db):
    state = _state(db)
    token, _, _ = _register(client)

    body = _complete_onboarding(client, token, state.id)
    assert body["onboarding_complete"] is True
    assert body["onboarding_completed_at"] is not None
    assert body["store_state_name"] == "Lagos"

    status = client.get("/seller/status", headers=_auth(token)).json()
    assert status["onboarding_complete"] is True
    assert status["missing_onboarding_fields"] == []
    assert status["contact_email"] == "store@example.com"
    assert status["store_city"] == "Ikeja"
    assert status["store_address"] == "1 Test Road"


def test_onboarding_rejects_invalid_email_phone_and_state(client, db):
    state = _state(db)
    token, _, _ = _register(client)

    bad_email = client.put(
        "/seller/onboarding",
        headers=_auth(token),
        json={
            "contact_email": "not-an-email",
            "contact_phone": "08012345678",
            "store_state_id": str(state.id),
            "store_city": "Ikeja",
            "store_address": "1 Test Road",
        },
    )
    assert bad_email.status_code == 400
    assert "email" in bad_email.json()["message"].lower()

    bad_phone = client.put(
        "/seller/onboarding",
        headers=_auth(token),
        json={
            "contact_email": "store@example.com",
            "contact_phone": "123",
            "store_state_id": str(state.id),
            "store_city": "Ikeja",
            "store_address": "1 Test Road",
        },
    )
    assert bad_phone.status_code == 422

    bad_state = client.put(
        "/seller/onboarding",
        headers=_auth(token),
        json={
            "contact_email": "store@example.com",
            "contact_phone": "08012345678",
            "store_state_id": str(uuid4()),
            "store_city": "Ikeja",
            "store_address": "1 Test Road",
        },
    )
    assert bad_state.status_code == 400
    assert "state" in bad_state.json()["message"].lower()


def test_clearing_a_required_field_resets_completion(client, db):
    state = _state(db)
    token, _, _ = _register(client)
    _complete_onboarding(client, token, state.id)

    response = client.put(
        "/seller/profile",
        headers=_auth(token),
        json={"contact_email": ""},
    )
    assert response.status_code == 200, response.text
    assert response.json()["contact_email"] is None
    assert response.json()["onboarding_complete"] is False
    assert response.json()["onboarding_completed_at"] is None


def test_completion_timestamp_requires_all_fields(client, db):
    state = _state(db)
    token, seller_id, _ = _register(client)
    seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).one()
    seller.contact_email = "store@example.com"
    seller.contact_phone = "08012345678"
    seller.store_state_id = state.id
    seller.store_city = "Ikeja"
    seller.onboarding_completed_at = datetime.utcnow()

    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ---------------- Gating ----------------


def test_kyc_submission_requires_onboarding(client, db):
    state = _state(db)
    requirement = _requirement(db)
    token, _, email = _register(client)
    user = db.query(User).filter(User.email == email).one()
    user.email_verified = True
    db.commit()

    blocked = client.post("/seller/kyc/submit", headers=_auth(token))
    assert blocked.status_code == 400
    assert "onboarding" in blocked.json()["message"].lower()

    _complete_onboarding(client, token, state.id)
    assert _identity(client, token).status_code == 200
    assert _upload(client, token, requirement.id).status_code == 201
    submitted = client.post("/seller/kyc/submit", headers=_auth(token))
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["onboarding_complete"] is True


def test_admin_cannot_approve_legacy_incomplete_application(client, db):
    admin = _admin_token(db)
    _, seller_id, _ = _register(client)
    seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).one()
    seller.application_submitted_at = datetime.utcnow()
    db.commit()

    response = client.post(
        f"/admin/sellers/{seller_id}/approve",
        headers=_auth(admin),
        json={},
    )
    assert response.status_code == 409
    assert "onboarding" in response.json()["message"].lower()


def test_listing_writes_require_onboarding_but_reads_work(client, db):
    state = _state(db)
    token, seller_id, _ = _register(client)
    _activate(db, seller_id)
    category = Category(name=f"Phones {uuid4().hex[:6]}")
    db.add(category)
    db.commit()
    payload = {
        "name": "Smartphone",
        "description": "A test phone",
        "price": 150000,
        "stock_quantity": 4,
        "category_id": str(category.id),
    }

    assert client.get("/seller/products", headers=_auth(token)).status_code == 200
    blocked = client.post("/seller/products", headers=_auth(token), json=payload)
    assert blocked.status_code == 403
    assert "onboarding" in blocked.json()["message"].lower()

    _complete_onboarding(client, token, state.id)
    created = client.post("/seller/products", headers=_auth(token), json=payload)
    assert created.status_code == 201, created.text


def test_delivery_writes_require_onboarding_but_reads_work(client, db):
    state = _state(db)
    token, seller_id, _ = _register(client)
    _activate(db, seller_id)

    assert client.get("/seller/delivery", headers=_auth(token)).status_code == 200
    blocked = client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={"delivery_price": 3000},
    )
    assert blocked.status_code == 403
    assert "onboarding" in blocked.json()["message"].lower()

    _complete_onboarding(client, token, state.id)
    allowed = client.put(
        "/seller/delivery/states/Lagos",
        headers=_auth(token),
        json={"delivery_price": 3000},
    )
    assert allowed.status_code == 200, allowed.text
