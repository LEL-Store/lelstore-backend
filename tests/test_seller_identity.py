"""Phase 1: seller identity, role and ownership.

Covers public seller registration, the seller role, the `store_profiles`
seller row, seller self-service access, and the two invariants that matter
most: sellers cannot buy, and sellers cannot promote themselves.
"""

from uuid import uuid4

from core import tasks
from core.auth import create_access_token, decode_token
from core.config import settings
from core.model import Notification, StoreProfile, User
from core.store_service import get_main_store, get_main_store_id

PASSWORD = "SellerPass1!"


def _payload(**overrides):
    data = {
        "email": f"seller-{uuid4().hex[:8]}@example.com",
        "password": PASSWORD,
        "full_name": "Ada Seller",
        "phone": "08012345678",
        "business_name": "Ada's Gadgets",
        "seller_type": "retailer",
    }
    data.update(overrides)
    return data


def _register(client, **overrides):
    return client.post("/auth/register/seller", json=_payload(**overrides))


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _seller_for(db, email):
    user = db.query(User).filter(User.email == email).one()
    store = (
        db.query(StoreProfile)
        .filter(StoreProfile.user_id == user.id, StoreProfile.is_main_store.is_(False))
        .one()
    )
    return user, store


def test_seller_registration_creates_pending_account(client, db):
    email = f"seller-{uuid4().hex[:8]}@example.com"
    response = _register(client, email=email)

    assert response.status_code == 201, response.text
    tokens = response.json()
    claims = decode_token(tokens["access_token"], settings.SECRET_KEY)
    assert claims["role"] == "seller"

    user, store = _seller_for(db, email)
    assert user.role == "seller"
    assert user.email_verified is False
    assert store.business_name == "Ada's Gadgets"
    assert store.seller_type == "retailer"
    assert store.account_status == "pending"
    assert store.kyc_status == "pending"
    assert store.application_submitted_at is None
    assert store.is_main_store is False


def test_seller_registration_rejects_duplicate_email(client):
    email = f"seller-{uuid4().hex[:8]}@example.com"
    assert _register(client, email=email).status_code == 201

    duplicate = _register(client, email=email)
    assert duplicate.status_code == 400
    assert "already registered" in duplicate.text.lower()


def test_seller_registration_sends_distinct_admin_email(client, db, monkeypatch):
    admin = User(
        email=f"admin-{uuid4().hex[:8]}@example.com",
        role="admin",
        hashed_password="x",
        email_verified=True,
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)

    emails = []
    monkeypatch.setattr(
        tasks.send_notification_email,
        "delay",
        lambda **kwargs: emails.append(kwargs),
    )

    email = f"seller-{uuid4().hex[:8]}@example.com"
    response = _register(
        client,
        email=email,
        business_name="Ada's Gadgets",
        seller_type="retailer",
    )
    assert response.status_code == 201, response.text

    admin_emails = [item for item in emails if item.get("to_email") == admin.email]
    assert len(admin_emails) == 1
    sent = admin_emails[0]
    assert sent["subject"] == "New Seller Registration"
    assert "Ada&#x27;s Gadgets" in sent["html_body"]
    assert "Retailer" in sent["html_body"]
    assert email in sent["html_body"]
    assert "08012345678" in sent["html_body"]
    assert "/admin/sellers" in sent["html_body"]
    assert "New User Registration" not in sent["subject"]

    db.expire_all()
    admin_notes = db.query(Notification).filter(Notification.user_id == admin.id).all()
    assert len(admin_notes) == 1
    assert admin_notes[0].title == "New Seller Registration"
    assert "registered as a new retailer seller" in admin_notes[0].message


def test_customer_registration_admin_email_unchanged(client, db, monkeypatch):
    admin = User(
        email=f"admin-{uuid4().hex[:8]}@example.com",
        role="admin",
        hashed_password="x",
        email_verified=True,
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)

    emails = []
    monkeypatch.setattr(
        tasks.send_notification_email,
        "delay",
        lambda **kwargs: emails.append(kwargs),
    )

    email = f"customer-{uuid4().hex[:8]}@example.com"
    response = client.post(
        "/auth/register/customer",
        json={
            "email": email,
            "password": PASSWORD,
            "full_name": "Ada Customer",
            "phone": "08012345678",
        },
    )
    assert response.status_code == 201, response.text

    admin_emails = [item for item in emails if item.get("to_email") == admin.email]
    assert len(admin_emails) == 1
    assert admin_emails[0]["subject"] == "New User Registration"
    assert "New Seller Registration" not in admin_emails[0]["html_body"]


def test_seller_registration_honeypot_blocks(client, db):
    email = f"seller-{uuid4().hex[:8]}@example.com"
    response = _register(client, email=email, website="http://spam.example")

    assert response.status_code == 400
    assert db.query(User).filter(User.email == email).first() is None


def test_customer_registration_still_works(client, db):
    """The shared anti-bot refactor must not regress customer signup."""
    email = f"customer-{uuid4().hex[:8]}@example.com"
    response = client.post(
        "/auth/register/customer",
        json={
            "email": email,
            "password": PASSWORD,
            "full_name": "Ada Customer",
            "phone": "08012345678",
        },
    )

    assert response.status_code == 201, response.text
    user = db.query(User).filter(User.email == email).one()
    assert user.role == "customer"
    assert (
        db.query(StoreProfile).filter(StoreProfile.user_id == user.id).first() is None
    )


def test_seller_profile_returns_only_own_account(client):
    first = _register(client, email=f"seller-{uuid4().hex[:8]}@example.com")
    second = _register(
        client,
        email=f"seller-{uuid4().hex[:8]}@example.com",
        business_name="Second Dealer",
        seller_type="car_dealer",
    )

    first_profile = client.get(
        "/seller/profile", headers=_auth(first.json()["access_token"])
    )
    second_profile = client.get(
        "/seller/profile", headers=_auth(second.json()["access_token"])
    )

    assert first_profile.status_code == 200, first_profile.text
    assert second_profile.status_code == 200, second_profile.text
    assert first_profile.json()["id"] != second_profile.json()["id"]
    assert first_profile.json()["business_name"] == "Ada's Gadgets"
    assert second_profile.json()["business_name"] == "Second Dealer"
    assert second_profile.json()["seller_type"] == "car_dealer"


def test_customer_cannot_use_seller_endpoints(client):
    email = f"customer-{uuid4().hex[:8]}@example.com"
    response = client.post(
        "/auth/register/customer",
        json={
            "email": email,
            "password": PASSWORD,
            "full_name": "Ada Customer",
            "phone": "08012345678",
        },
    )
    token = response.json()["access_token"]

    assert client.get("/seller/profile", headers=_auth(token)).status_code == 403
    assert client.get("/seller/status", headers=_auth(token)).status_code == 403


def test_seller_cannot_buy(client):
    response = _register(client, email=f"seller-{uuid4().hex[:8]}@example.com")
    token = response.json()["access_token"]

    checkout = client.get("/checkout/summary", headers=_auth(token))
    assert checkout.status_code == 403


def test_seller_cannot_change_type_or_approval_status(client, db):
    email = f"seller-{uuid4().hex[:8]}@example.com"
    response = _register(client, email=email)
    token = response.json()["access_token"]

    update = client.put(
        "/seller/profile",
        headers=_auth(token),
        json={
            "business_name": "Renamed Store",
            # Neither of these is in the update schema; they must be ignored.
            "seller_type": "car_dealer",
            "account_status": "active",
            "kyc_status": "approved",
        },
    )

    assert update.status_code == 200, update.text
    assert update.json()["business_name"] == "Renamed Store"
    assert update.json()["seller_type"] == "retailer"
    assert update.json()["account_status"] == "pending"
    assert update.json()["kyc_status"] == "pending"
    assert update.json()["application_submitted_at"] is None

    _, store = _seller_for(db, email)
    assert store.seller_type == "retailer"
    assert store.account_status == "pending"
    assert store.kyc_status == "pending"
    assert store.application_submitted_at is None


def test_seller_status_reports_cannot_sell_until_active(client):
    response = _register(client, email=f"seller-{uuid4().hex[:8]}@example.com")
    token = response.json()["access_token"]

    status_response = client.get("/seller/status", headers=_auth(token))
    assert status_response.status_code == 200, status_response.text
    body = status_response.json()
    assert body["account_status"] == "pending"
    assert body["can_sell"] is False


def test_auth_me_includes_seller_block(client):
    email = f"seller-{uuid4().hex[:8]}@example.com"
    response = _register(client, email=email, seller_type="real_agent")
    token = response.json()["access_token"]

    me = client.get("/auth/me", headers=_auth(token))
    assert me.status_code == 200, me.text
    body = me.json()
    assert body["user"]["role"] == "seller"
    assert body["seller"]["seller_type"] == "real_agent"
    assert body["seller"]["account_status"] == "pending"


def test_main_store_lookup_ignores_seller_rows(client, db):
    main = StoreProfile(
        business_name="LEL Store",
        is_main_store=True,
        account_status=None,
        kyc_status=None,
        seller_type=None,
    )
    db.add(main)
    db.commit()

    _register(client, email=f"seller-{uuid4().hex[:8]}@example.com")

    assert get_main_store_id(db) == main.id
    assert get_main_store(db).business_name == "LEL Store"


def test_admin_token_cannot_use_seller_profile(client, db):
    user = User(
        email=f"admin-{uuid4().hex[:8]}@example.com",
        role="admin",
        hashed_password="x",
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token = create_access_token({"sub": str(user.id), "role": "admin"})
    assert client.get("/seller/profile", headers=_auth(token)).status_code == 403
