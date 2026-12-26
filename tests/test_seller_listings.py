"""Phase 4: seller listing management and admin moderation."""

from uuid import uuid4

from core.auth import create_access_token
from core.model import (
    AuditLog,
    Car,
    CarUnit,
    Category,
    DeliveryState,
    GeneralAgreement,
    Notification,
    Product,
    Property,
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


def _category(db):
    category = Category(name=f"Phones {uuid4().hex[:6]}")
    db.add(category)
    db.commit()
    db.refresh(category)
    return category


def _product_payload(category_id, name="Smartphone"):
    return {
        "name": name,
        "description": "A test phone",
        "price": 150000,
        "stock_quantity": 4,
        "category_id": str(category_id),
    }


def _car_payload(vin="VIN123456789"):
    return {
        "brand": "Toyota",
        "model": "Corolla",
        "year": 2022,
        "price": 9000000,
        "units": [{"vin": vin, "mileage": 12000, "color": "Black"}],
    }


def _property_payload(title="Lekki Duplex"):
    return {
        "title": title,
        "description": "4 bedroom duplex",
        "price": 85000000,
        "location": "Lekki, Lagos",
        "listing_type": "sale",
        "buildings_count": 1,
        "bedrooms": 4,
    }


# ---------------- Products ----------------


def test_retailer_manages_own_products(client, db):
    token, seller_id = _register(client, db, "retailer")
    _activate(db, seller_id)
    category = _category(db)

    created = client.post(
        "/seller/products",
        headers=_auth(token),
        json=_product_payload(category.id),
    )
    assert created.status_code == 201, created.text
    product = created.json()["data"]
    assert product["name"] == "Smartphone"

    listed = client.get("/seller/products", headers=_auth(token))
    assert listed.status_code == 200, listed.text
    assert [p["id"] for p in listed.json()["data"]] == [product["id"]]

    updated = client.put(
        f"/seller/products/{product['id']}",
        headers=_auth(token),
        json={"price": 145000},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["price"] == 145000

    stock = client.patch(
        f"/seller/products/{product['id']}/stock?stock_quantity=9",
        headers=_auth(token),
    )
    assert stock.status_code == 200, stock.text
    assert stock.json()["data"]["new_stock_quantity"] == 9

    deleted = client.delete(
        f"/seller/products/{product['id']}", headers=_auth(token)
    )
    assert deleted.status_code == 200, deleted.text
    assert client.get("/seller/products", headers=_auth(token)).json()["data"] == []


def test_retailer_cannot_use_car_or_property_endpoints(client, db):
    token, seller_id = _register(client, db, "retailer")
    _activate(db, seller_id)

    assert (
        client.post("/seller/cars", headers=_auth(token), json=_car_payload()).status_code
        == 403
    )
    assert (
        client.post(
            "/seller/properties", headers=_auth(token), json=_property_payload()
        ).status_code
        == 403
    )


def test_other_seller_types_cannot_create_products(client, db):
    dealer_token, dealer_id = _register(client, db, "car_dealer")
    agent_token, agent_id = _register(client, db, "real_agent")
    _activate(db, dealer_id)
    _activate(db, agent_id)
    category = _category(db)

    for token in (dealer_token, agent_token):
        response = client.post(
            "/seller/products",
            headers=_auth(token),
            json=_product_payload(category.id),
        )
        assert response.status_code == 403


def test_pending_seller_cannot_publish(client, db):
    token, _ = _register(client, db, "retailer")
    category = _category(db)

    response = client.post(
        "/seller/products",
        headers=_auth(token),
        json=_product_payload(category.id),
    )
    assert response.status_code == 403


def test_seller_cannot_access_another_sellers_product(client, db):
    first_token, first_id = _register(client, db, "retailer")
    second_token, second_id = _register(client, db, "retailer", business_name="Bola Phones")
    _activate(db, first_id)
    _activate(db, second_id)
    category = _category(db)

    product = client.post(
        "/seller/products",
        headers=_auth(first_token),
        json=_product_payload(category.id),
    ).json()["data"]

    assert client.get("/seller/products", headers=_auth(second_token)).json()["data"] == []
    assert (
        client.put(
            f"/seller/products/{product['id']}",
            headers=_auth(second_token),
            json={"price": 1},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/seller/products/{product['id']}", headers=_auth(second_token)
        ).status_code
        == 404
    )


# ---------------- Cars ----------------


def test_car_dealer_manages_own_car_listings(client, db):
    token, seller_id = _register(client, db, "car_dealer", business_name="Bola Motors")
    _activate(db, seller_id)

    created = client.post(
        "/seller/cars", headers=_auth(token), json=_car_payload()
    )
    assert created.status_code == 201, created.text
    car = created.json()["data"]
    assert len(car["units"]) == 1

    listed = client.get("/seller/cars", headers=_auth(token)).json()["data"]
    assert [c["id"] for c in listed] == [car["id"]]

    added = client.post(
        f"/seller/cars/{car['id']}/units",
        headers=_auth(token),
        json=[{"vin": "VIN999999999", "mileage": 5000}],
    )
    assert added.status_code == 200, added.text
    assert len(added.json()["data"]) == 1

    assert (
        client.put(
            f"/seller/cars/{car['id']}",
            headers=_auth(token),
            json={"status": "sold"},
        ).status_code
        == 400
    )

    updated = client.put(
        f"/seller/cars/{car['id']}",
        headers=_auth(token),
        json={"price": 8800000, "status": "out_of_stock"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["status"] == "out_of_stock"

    assert (
        client.delete(f"/seller/cars/{car['id']}", headers=_auth(token)).status_code
        == 200
    )
    assert db.query(Car).count() == 0
    assert db.query(CarUnit).count() == 0


def test_car_dealer_cannot_touch_another_dealers_car(client, db):
    first_token, first_id = _register(client, db, "car_dealer")
    second_token, second_id = _register(
        client, db, "car_dealer", business_name="Second Motors"
    )
    _activate(db, first_id)
    _activate(db, second_id)

    car = client.post(
        "/seller/cars", headers=_auth(first_token), json=_car_payload()
    ).json()["data"]

    assert (
        client.put(
            f"/seller/cars/{car['id']}",
            headers=_auth(second_token),
            json={"price": 1},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/seller/cars/{car['id']}", headers=_auth(second_token)
        ).status_code
        == 404
    )


# ---------------- Properties ----------------


def test_real_agent_manages_own_properties(client, db):
    token, seller_id = _register(client, db, "real_agent", business_name="Ada Homes")
    _activate(db, seller_id)

    created = client.post(
        "/seller/properties", headers=_auth(token), json=_property_payload()
    )
    assert created.status_code == 201, created.text
    prop = created.json()["data"]
    assert prop["title"] == "Lekki Duplex"

    listed = client.get("/seller/properties", headers=_auth(token)).json()["data"]
    assert [p["id"] for p in listed] == [prop["id"]]

    updated = client.put(
        f"/seller/properties/{prop['id']}",
        headers=_auth(token),
        json={"title": "Lekki Penthouse"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["title"] == "Lekki Penthouse"

    assert (
        client.put(
            f"/seller/properties/{prop['id']}",
            headers=_auth(token),
            json={"status": "sold"},
        ).status_code
        == 400
    )

    assert (
        client.delete(
            f"/seller/properties/{prop['id']}", headers=_auth(token)
        ).status_code
        == 200
    )
    assert db.query(Property).count() == 0


def test_real_agent_cannot_touch_another_agents_property(client, db):
    first_token, first_id = _register(client, db, "real_agent")
    second_token, second_id = _register(
        client, db, "real_agent", business_name="Second Homes"
    )
    _activate(db, first_id)
    _activate(db, second_id)

    prop = client.post(
        "/seller/properties", headers=_auth(first_token), json=_property_payload()
    ).json()["data"]

    assert (
        client.put(
            f"/seller/properties/{prop['id']}",
            headers=_auth(second_token),
            json={"title": "Hijacked"},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/seller/properties/{prop['id']}", headers=_auth(second_token)
        ).status_code
        == 404
    )


# ---------------- Admin moderation ----------------


def test_admin_moderation_hides_and_removes_product(client, db):
    admin = _admin_token(db)
    token, seller_id = _register(client, db, "retailer")
    _activate(db, seller_id)
    category = _category(db)
    product = client.post(
        "/seller/products",
        headers=_auth(token),
        json=_product_payload(category.id),
    ).json()["data"]

    missing_reason = client.post(
        f"/admin/listings/product/{product['id']}/moderate",
        headers=_auth(admin),
        json={"action": "disable"},
    )
    assert missing_reason.status_code == 400

    disabled = client.post(
        f"/admin/listings/product/{product['id']}/moderate",
        headers=_auth(admin),
        json={"action": "disable", "reason": "Counterfeit report"},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["data"]["status"] == "inactive"
    assert client.get("/products/").json()["data"] == []

    audit = (
        db.query(AuditLog)
        .filter(AuditLog.action == "product_listing_disable")
        .one()
    )
    assert audit.details == "Counterfeit report"
    seller = db.query(StoreProfile).filter(StoreProfile.id == seller_id).one()
    assert (
        db.query(Notification)
        .filter(Notification.user_id == seller.user_id)
        .filter(Notification.title == "Listing hidden")
        .count()
        == 1
    )

    enabled = client.post(
        f"/admin/listings/product/{product['id']}/moderate",
        headers=_auth(admin),
        json={"action": "enable"},
    )
    assert enabled.status_code == 200
    assert enabled.json()["data"]["status"] == "active"

    removed = client.post(
        f"/admin/listings/product/{product['id']}/moderate",
        headers=_auth(admin),
        json={"action": "remove", "reason": "Policy violation"},
    )
    assert removed.status_code == 200, removed.text
    assert db.query(Product).count() == 0


def test_admin_can_disable_property_without_deleting_history(client, db):
    admin = _admin_token(db)
    token, seller_id = _register(client, db, "real_agent")
    _activate(db, seller_id)
    prop = client.post(
        "/seller/properties", headers=_auth(token), json=_property_payload()
    ).json()["data"]

    admin_user = db.query(User).filter(User.role == "admin").first()
    db.add(
        GeneralAgreement(
            seller_id=seller_id,
            user_id=admin_user.id,
            asset_type="property",
            asset_id=prop["id"],
            total_price=85000000,
            plan_type="structured",
            payment_plan="full_payment",
        )
    )
    db.commit()

    disabled = client.post(
        f"/admin/listings/property/{prop['id']}/moderate",
        headers=_auth(admin),
        json={"action": "disable", "reason": "Under investigation"},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["data"]["status"] == "disabled"
    assert db.query(Property).count() == 1

    refused = client.post(
        f"/admin/listings/property/{prop['id']}/moderate",
        headers=_auth(admin),
        json={"action": "remove", "reason": "Delete it"},
    )
    assert refused.status_code == 400
    assert db.query(Property).count() == 1


def test_admin_lists_all_listing_types_across_lifecycle_states(client, db):
    admin = _admin_token(db)
    token, seller_id = _register(client, db, "retailer")
    _activate(db, seller_id)
    category = _category(db)

    product = client.post(
        "/seller/products",
        headers=_auth(token),
        json=_product_payload(category.id, name="Admin List Phone"),
    ).json()["data"]
    disabled = _moderate(client, admin, "product", product["id"], "disable", "Check")
    assert disabled.status_code == 200

    car_token, car_seller_id = _register(client, db, "car_dealer", business_name="Ada Cars")
    _activate(db, car_seller_id)
    car = client.post(
        "/seller/cars", headers=_auth(car_token), json=_car_payload(vin="VIN-LIST-1")
    ).json()["data"]

    prop_token, prop_seller_id = _register(client, db, "real_agent", business_name="Ada Homes")
    _activate(db, prop_seller_id)
    prop = client.post(
        "/seller/properties", headers=_auth(prop_token), json=_property_payload("List Duplex")
    ).json()["data"]

    products = client.get("/admin/listings/products", headers=_auth(admin))
    assert products.status_code == 200, products.text
    listed_product = next(p for p in products.json()["data"] if p["id"] == product["id"])
    assert listed_product["lifecycle_status"] == "paused"

    cars = client.get("/admin/listings/cars", headers=_auth(admin))
    assert cars.status_code == 200, cars.text
    assert any(c["id"] == car["id"] for c in cars.json()["data"])

    properties = client.get("/admin/listings/properties", headers=_auth(admin))
    assert properties.status_code == 200, properties.text
    assert any(p["id"] == prop["id"] for p in properties.json()["data"])

    for path in ("products", "cars", "properties"):
        assert client.get(f"/admin/listings/{path}", headers=_auth(token)).status_code == 403


def test_non_admin_cannot_moderate_listings(client, db):
    token, seller_id = _register(client, db, "retailer")
    _activate(db, seller_id)
    category = _category(db)
    product = client.post(
        "/seller/products",
        headers=_auth(token),
        json=_product_payload(category.id),
    ).json()["data"]

    response = client.post(
        f"/admin/listings/product/{product['id']}/moderate",
        headers=_auth(token),
        json={"action": "disable", "reason": "self"},
    )
    assert response.status_code == 403


# ---------------- Step 6: lifecycle, attributes and views ----------------


def _moderate(client, admin, asset_type, listing_id, action, reason=None):
    payload = {"action": action}
    if reason:
        payload["reason"] = reason
    return client.post(
        f"/admin/listings/{asset_type}/{listing_id}/moderate",
        headers=_auth(admin),
        json=payload,
    )


def test_seller_listing_lifecycle_and_attributes(client, db):
    admin = _admin_token(db)
    token, seller_id = _register(client, db, "retailer")
    _activate(db, seller_id)
    category = _category(db)

    payload = {
        **_product_payload(category.id, name="Attribute Phone"),
        "brand": "Samsung",
        "condition": "New",
        "colour": "Black",
        "size_variant": "256GB",
        "warranty": "1 year",
        "key_attributes": ["5G", "Dual SIM"],
    }
    created = client.post("/seller/products", headers=_auth(token), json=payload)
    assert created.status_code == 201, created.text
    product = created.json()["data"]
    assert product["lifecycle_status"] == "published"
    assert product["status"] == "active"
    assert product["brand"] == "Samsung"
    assert product["condition"] == "New"
    assert product["colour"] == "Black"
    assert product["size_variant"] == "256GB"
    assert product["warranty"] == "1 year"
    assert product["key_attributes"] == ["5G", "Dual SIM"]

    # Active sellers publish instantly, so the listing is live on the storefront.
    listed_ids = [p["id"] for p in client.get("/products/").json()["data"]]
    assert product["id"] in listed_ids

    # Seller can edit while live and the attributes persist.
    updated = client.put(
        f"/seller/products/{product['id']}",
        headers=_auth(token),
        json={"colour": "Blue", "key_attributes": ["Wi-Fi 6", "USB-C"]},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["colour"] == "Blue"
    assert updated.json()["data"]["key_attributes"] == ["Wi-Fi 6", "USB-C"]

    paused = client.patch(
        f"/seller/products/{product['id']}/lifecycle",
        headers=_auth(token),
        json={"action": "pause"},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["data"]["lifecycle_status"] == "paused"
    assert paused.json()["data"]["status"] == "inactive"
    assert product["id"] not in [p["id"] for p in client.get("/products/").json()["data"]]

    resumed = client.patch(
        f"/seller/products/{product['id']}/lifecycle",
        headers=_auth(token),
        json={"action": "resume"},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["data"]["lifecycle_status"] == "published"
    assert resumed.json()["data"]["status"] == "active"

    # Admin can reject with a reason; the seller can edit and resubmit.
    rejected = _moderate(
        client, admin, "product", product["id"], "reject", "Image is unclear"
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["data"]["lifecycle_status"] == "rejected"
    assert rejected.json()["data"]["status"] == "inactive"
    assert client.get(f"/products/{product['id']}").json()["data"]["lifecycle_status"] == "rejected"

    assert _moderate(
        client, admin, "product", product["id"], "reject"
    ).status_code == 400

    # A rejected listing can be edited and resubmitted, which publishes it.
    edited = client.put(
        f"/seller/products/{product['id']}",
        headers=_auth(token),
        json={"description": "Better photos added"},
    )
    assert edited.status_code == 200, edited.text
    resubmitted = client.patch(
        f"/seller/products/{product['id']}/lifecycle",
        headers=_auth(token),
        json={"action": "submit"},
    )
    assert resubmitted.status_code == 200, resubmitted.text
    assert resubmitted.json()["data"]["lifecycle_status"] == "published"
    assert resubmitted.json()["data"]["lifecycle_reason"] is None
    assert product["id"] in [p["id"] for p in client.get("/products/").json()["data"]]


def test_draft_listing_save_submit_and_views(client, db):
    admin = _admin_token(db)
    token, seller_id = _register(client, db, "retailer")
    _activate(db, seller_id)
    category = _category(db)

    created = client.post(
        "/seller/products",
        headers=_auth(token),
        json={**_product_payload(category.id, name="Draft Phone"), "save_as_draft": True},
    )
    assert created.status_code == 201, created.text
    product = created.json()["data"]
    assert product["lifecycle_status"] == "draft"
    assert product["status"] == "inactive"

    draft_list = client.get(
        "/seller/products?lifecycle_status=draft", headers=_auth(token)
    ).json()["data"]
    assert [p["id"] for p in draft_list] == [product["id"]]

    submitted = client.patch(
        f"/seller/products/{product['id']}/lifecycle",
        headers=_auth(token),
        json={"action": "submit"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["data"]["lifecycle_status"] == "published"
    assert client.patch(
        f"/seller/products/{product['id']}/lifecycle",
        headers=_auth(token),
        json={"action": "submit"},
    ).status_code == 400

    # Public product detail opens increment the seller-visible views counter.
    first = client.get(f"/products/{product['id']}")
    assert first.status_code == 200, first.text
    assert first.json()["data"]["views_count"] == 1
    second = client.get(f"/products/{product['id']}")
    assert second.json()["data"]["views_count"] == 2
    seller_view = client.get("/seller/products", headers=_auth(token)).json()["data"][0]
    assert seller_view["views_count"] == 2


def test_car_and_property_publish_instantly(client, db):
    admin = _admin_token(db)
    dealer_token, dealer_id = _register(client, db, "car_dealer")
    agent_token, agent_id = _register(client, db, "real_agent", business_name="Ada Homes")
    _activate(db, dealer_id)
    _activate(db, agent_id)

    car = client.post(
        "/seller/cars", headers=_auth(dealer_token), json=_car_payload("VINSTEP6001")
    ).json()["data"]
    assert car["lifecycle_status"] == "published"
    assert car["status"] == "available"
    paused = client.patch(
        f"/seller/cars/{car['id']}/lifecycle",
        headers=_auth(dealer_token),
        json={"action": "pause"},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["data"]["status"] == "out_of_stock"

    prop = client.post(
        "/seller/properties", headers=_auth(agent_token), json=_property_payload("Step 6 Villa")
    ).json()["data"]
    assert prop["lifecycle_status"] == "published"
    assert prop["status"] == "available"
    rejected = _moderate(
        client, admin, "property", prop["id"], "reject", "Wrong documents"
    )
    assert rejected.json()["data"]["lifecycle_status"] == "rejected"
    assert rejected.json()["data"]["status"] == "disabled"
    resubmitted = client.patch(
        f"/seller/properties/{prop['id']}/lifecycle",
        headers=_auth(agent_token),
        json={"action": "submit"},
    )
    assert resubmitted.status_code == 200, resubmitted.text
    assert resubmitted.json()["data"]["lifecycle_status"] == "published"
    assert resubmitted.json()["data"]["status"] == "available"
