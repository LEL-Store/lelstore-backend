"""Phase 2: admin-configured KYC requirements, private uploads and review."""

from pathlib import Path
from uuid import uuid4

from sqlalchemy import text

from core.auth import create_access_token
from core.config import settings
from core.model import DeliveryState, SellerKycDocument, User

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
    return token, seller_id, email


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


def _verify_email(db, email):
    user = db.query(User).filter(User.email == email).one()
    user.email_verified = True
    db.commit()


def _requirement(
    client,
    admin_token,
    name="Government ID",
    *,
    required=True,
    seller_type=None,
    order=0,
):
    payload = {
        "name": name,
        "is_required": required,
        "display_order": order,
    }
    if seller_type:
        payload["seller_type"] = seller_type
    response = client.post(
        "/admin/seller-kyc-requirements",
        headers=_auth(admin_token),
        json=payload,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _upload(
    client,
    token,
    requirement_id,
    *,
    filename="id.pdf",
    content=b"%PDF-1.4\nseller kyc",
    content_type="application/pdf",
):
    return client.post(
        "/seller/kyc/documents",
        headers=_auth(token),
        data={"requirement_id": str(requirement_id)},
        files={"file": (filename, content, content_type)},
    )


def _submit(client, token):
    return client.post("/seller/kyc/submit", headers=_auth(token))


# ---------------- Requirements ----------------


def test_admin_manages_kyc_requirements(client, db):
    admin = _admin_token(db)

    created = client.post(
        "/admin/seller-kyc-requirements",
        headers=_auth(admin),
        json={
            "name": "Government ID",
            "description": "Passport, NIN or driver's licence",
            "is_required": True,
            "display_order": 1,
        },
    )
    assert created.status_code == 201, created.text
    requirement = created.json()
    assert requirement["is_active"] is True
    assert requirement["seller_type"] is None

    listed = client.get("/admin/seller-kyc-requirements", headers=_auth(admin))
    assert listed.status_code == 200
    assert [r["name"] for r in listed.json()] == ["Government ID"]

    updated = client.put(
        f"/admin/seller-kyc-requirements/{requirement['id']}",
        headers=_auth(admin),
        json={"name": "Government-issued ID", "display_order": 2},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "Government-issued ID"

    deactivated = client.patch(
        f"/admin/seller-kyc-requirements/{requirement['id']}/status",
        headers=_auth(admin),
        json={"is_active": False},
    )
    assert deactivated.status_code == 200
    assert deactivated.json()["is_active"] is False


def test_requirements_are_scoped_by_seller_type(client, db):
    admin = _admin_token(db)
    _requirement(client, admin, "Government ID", order=1)
    _requirement(
        client, admin, "Car dealer licence", seller_type="car_dealer", order=2
    )

    retailer_token, _, _ = _register(client, db, "retailer")
    dealer_token, _, _ = _register(client, db, "car_dealer")

    retailer = client.get("/seller/kyc", headers=_auth(retailer_token)).json()
    dealer = client.get("/seller/kyc", headers=_auth(dealer_token)).json()

    assert [i["requirement"]["name"] for i in retailer["requirements"]] == [
        "Government ID"
    ]
    assert [i["requirement"]["name"] for i in dealer["requirements"]] == [
        "Government ID",
        "Car dealer licence",
    ]


def test_submit_requires_configured_requirements(client, db):
    token, _, email = _register(client, db)
    _verify_email(db, email)
    _complete_identity(client, token)

    response = _submit(client, token)
    assert response.status_code == 409
    assert "not configured" in response.text.lower()


def test_submit_requires_required_documents(client, db):
    admin = _admin_token(db)
    _requirement(client, admin, "Government ID")
    token, _, email = _register(client, db)
    _verify_email(db, email)
    _complete_identity(client, token)

    response = _submit(client, token)
    assert response.status_code == 400
    assert "Government ID" in response.text


def test_upload_then_submit_application(client, db):
    admin = _admin_token(db)
    required_id = _requirement(client, admin, "Government ID")
    optional_id = _requirement(
        client, admin, "Tax certificate", required=False, order=2
    )

    token, seller_id, email = _register(client, db)
    _verify_email(db, email)

    upload = _upload(client, token, required_id)
    assert upload.status_code == 201, upload.text
    document = upload.json()
    assert document["requirement_id"] == required_id
    assert document["status"] == "pending"

    # The file is stored under the private KYC root, not in a static folder.
    stored = Path(settings.KYC_STORAGE_DIR) / document["id"]
    assert stored.exists() or list(
        (Path(settings.KYC_STORAGE_DIR) / seller_id).glob("*")
    )

    overview = client.get("/seller/kyc", headers=_auth(token)).json()
    assert overview["can_submit"] is False
    assert overview["missing_required"] == []
    assert overview["identity"]["complete"] is False

    _complete_identity(client, token)
    overview = client.get("/seller/kyc", headers=_auth(token)).json()
    assert overview["can_submit"] is True
    assert overview["identity"]["complete"] is True
    optional = next(
        i for i in overview["requirements"] if i["requirement"]["id"] == optional_id
    )
    assert optional["satisfied"] is False

    submitted = _submit(client, token)
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["kyc_status"] == "pending"
    assert submitted.json()["account_status"] == "pending"
    assert submitted.json()["application_submitted_at"] is not None
    assert submitted.json()["can_sell"] is False


def test_submit_requires_identity_details(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin, "Government ID")
    token, _, email = _register(client, db)
    _verify_email(db, email)
    assert _upload(client, token, requirement_id).status_code == 201

    overview = client.get("/seller/kyc", headers=_auth(token)).json()
    assert overview["can_submit"] is False
    assert overview["identity"]["complete"] is False

    response = _submit(client, token)
    assert response.status_code == 400
    assert "identity" in response.text.lower()

    _complete_identity(client, token)
    assert client.get("/seller/kyc", headers=_auth(token)).json()["can_submit"] is True


def test_upload_rejects_disallowed_file_type(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, _, _ = _register(client, db)

    response = _upload(
        client,
        token,
        requirement_id,
        filename="payload.exe",
        content=b"MZ",
        content_type="application/octet-stream",
    )
    assert response.status_code == 400


def test_upload_rejects_oversized_file(client, db, monkeypatch):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, _, _ = _register(client, db)

    monkeypatch.setattr(settings, "KYC_MAX_FILE_MB", 1)
    response = _upload(
        client,
        token,
        requirement_id,
        content=b"x" * (1024 * 1024 + 1),
    )
    assert response.status_code == 413


def test_seller_cannot_download_another_sellers_document(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)

    first_token, _, _ = _register(client, db)
    second_token, _, _ = _register(client, db)
    document = _upload(client, first_token, requirement_id).json()

    assert (
        client.get(
            f"/seller/kyc/documents/{document['id']}/download",
            headers=_auth(first_token),
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/seller/kyc/documents/{document['id']}/download",
            headers=_auth(second_token),
        ).status_code
        == 404
    )


def test_unverified_seller_cannot_submit(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, _, _ = _register(client, db)

    assert _upload(client, token, requirement_id).status_code == 201

    response = _submit(client, token)
    assert response.status_code == 403
    assert "verification" in response.text.lower()


def test_delete_document_only_before_submission(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, _, email = _register(client, db)
    _verify_email(db, email)

    document = _upload(client, token, requirement_id).json()
    assert (
        client.delete(
            f"/seller/kyc/documents/{document['id']}", headers=_auth(token)
        ).status_code
        == 200
    )

    replacement = _upload(client, token, requirement_id).json()
    _complete_identity(client, token)
    assert _submit(client, token).status_code == 200
    assert (
        client.delete(
            f"/seller/kyc/documents/{replacement['id']}", headers=_auth(token)
        ).status_code
        == 409
    )


# ---------------- Admin review ----------------


def test_admin_cannot_approve_before_kyc_submission(client, db):
    admin = _admin_token(db)
    _requirement(client, admin)
    token, seller_id, _ = _register(client, db)

    response = client.post(
        f"/admin/sellers/{seller_id}/approve", headers=_auth(admin), json={}
    )
    assert response.status_code == 409
    assert "submitted application" in response.json()["message"].lower()

    # The same seller can still upload documents and submit normally.
    requirement_id = client.get(
        "/seller/kyc", headers=_auth(token)
    ).json()["requirements"][0]["requirement"]["id"]
    assert _upload(client, token, requirement_id).status_code == 201


def test_admin_approves_seller(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, seller_id, email = _register(client, db)
    _verify_email(db, email)
    _complete_identity(client, token)
    _upload(client, token, requirement_id)
    _submit(client, token)

    approved = client.post(
        f"/admin/sellers/{seller_id}/approve", headers=_auth(admin), json={}
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["account_status"] == "active"
    assert body["kyc_status"] == "approved"
    assert body["approved_at"] is not None
    assert all(doc["status"] == "approved" for doc in body["documents"])

    status = client.get("/seller/status", headers=_auth(token)).json()
    assert status["can_sell"] is True
    assert status["missing_documents"] == []

    history = client.get(
        f"/admin/sellers/{seller_id}/history", headers=_auth(admin)
    ).json()
    assert [row["action"] for row in history] == ["approved", "submitted"]


def test_admin_rejects_and_seller_can_resubmit(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, seller_id, email = _register(client, db)
    _verify_email(db, email)
    _complete_identity(client, token)
    _upload(client, token, requirement_id)
    _submit(client, token)

    rejected = client.post(
        f"/admin/sellers/{seller_id}/reject",
        headers=_auth(admin),
        json={"reason": "ID photo is unreadable"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["account_status"] == "rejected"
    assert rejected.json()["kyc_status"] == "rejected"
    assert rejected.json()["status_reason"] == "ID photo is unreadable"

    status = client.get("/seller/status", headers=_auth(token)).json()
    assert status["status_reason"] == "ID photo is unreadable"
    assert status["missing_documents"] == ["Government ID"]

    # A rejected document no longer satisfies the requirement; upload a new one.
    replacement = _upload(client, token, requirement_id)
    assert replacement.status_code == 201, replacement.text
    resubmitted = _submit(client, token)
    assert resubmitted.status_code == 200, resubmitted.text
    assert resubmitted.json()["kyc_status"] == "pending"


def test_reject_requires_reason(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, seller_id, email = _register(client, db)
    _verify_email(db, email)
    _complete_identity(client, token)
    _upload(client, token, requirement_id)
    _submit(client, token)

    response = client.post(
        f"/admin/sellers/{seller_id}/reject", headers=_auth(admin), json={}
    )
    assert response.status_code == 400


def test_suspend_reinstate_ban(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, seller_id, email = _register(client, db)
    _verify_email(db, email)
    _complete_identity(client, token)
    _upload(client, token, requirement_id)
    _submit(client, token)
    client.post(f"/admin/sellers/{seller_id}/approve", headers=_auth(admin), json={})

    suspended = client.post(
        f"/admin/sellers/{seller_id}/suspend",
        headers=_auth(admin),
        json={"reason": "Policy violation"},
    )
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()["account_status"] == "suspended"

    reinstated = client.post(
        f"/admin/sellers/{seller_id}/reinstate", headers=_auth(admin), json={}
    )
    assert reinstated.status_code == 200
    assert reinstated.json()["account_status"] == "active"

    banned = client.post(
        f"/admin/sellers/{seller_id}/ban",
        headers=_auth(admin),
        json={"reason": "Fraud confirmed"},
    )
    assert banned.status_code == 200
    assert banned.json()["account_status"] == "banned"

    history = client.get(
        f"/admin/sellers/{seller_id}/history", headers=_auth(admin)
    ).json()
    assert [row["action"] for row in history] == [
        "banned",
        "reinstated",
        "suspended",
        "approved",
        "submitted",
    ]


def test_admin_lists_and_searches_sellers(client, db):
    admin = _admin_token(db)
    _register(client, db, business_name="Ada Gadgets")
    _register(client, db, business_name="Bola Motors", seller_type="car_dealer")

    listed = client.get("/admin/sellers", headers=_auth(admin))
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 2
    assert {item["business_name"] for item in body["items"]} == {
        "Ada Gadgets",
        "Bola Motors",
    }

    searched = client.get(
        "/admin/sellers?search=Bola", headers=_auth(admin)
    ).json()
    assert searched["total"] == 1
    assert searched["items"][0]["business_name"] == "Bola Motors"


def test_admin_can_download_kyc_document(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, seller_id, _ = _register(client, db)
    content = b"%PDF-1.4\nadmin download test"
    document = _upload(client, token, requirement_id, content=content).json()

    response = client.get(
        f"/admin/sellers/{seller_id}/documents/{document['id']}/download",
        headers=_auth(admin),
    )
    assert response.status_code == 200
    assert response.content == content
    assert "attachment" in response.headers.get("content-disposition", "")


def test_non_admin_cannot_review_sellers(client, db):
    token, seller_id, _ = _register(client, db)

    assert client.get("/admin/sellers", headers=_auth(token)).status_code == 403
    assert (
        client.post(
            f"/admin/sellers/{seller_id}/approve", headers=_auth(token), json={}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/admin/seller-kyc-requirements",
            headers=_auth(token),
            json={"name": "Government ID"},
        ).status_code
        == 403
    )


def test_admin_seller_detail_includes_documents(client, db):
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin)
    token, seller_id, _ = _register(client, db)
    _upload(client, token, requirement_id)

    detail = client.get(f"/admin/sellers/{seller_id}", headers=_auth(admin))
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["business_name"] == "Ada Gadgets"
    assert body["identity"]["complete"] is False
    assert len(body["documents"]) == 1
    assert body["documents"][0]["requirement"]["name"] == "Government ID"
    assert db.query(SellerKycDocument).count() == 1


def test_admin_can_review_identity_and_download_identity_document(client, db):
    admin = _admin_token(db)
    token, seller_id, _ = _register(client, db)
    _complete_identity(client, token)

    detail = client.get(f"/admin/sellers/{seller_id}", headers=_auth(admin))
    assert detail.status_code == 200, detail.text
    identity = detail.json()["identity"]
    assert identity["complete"] is True
    assert identity["full_legal_name"] == "Ada Chidinma Seller"
    assert identity["id_type"] == "nin"
    assert identity["document"]["original_filename"] == "identity.png"

    download = client.get(
        f"/admin/sellers/{seller_id}/identity/document", headers=_auth(admin)
    )
    assert download.status_code == 200
    assert download.content == b"\x89PNG\r\n\x1a\nfake-png-bytes"
    assert download.headers["content-type"] == "image/png"

    assert (
        client.get(
            f"/admin/sellers/{seller_id}/identity/document", headers=_auth(token)
        ).status_code
        == 403
    )


# ---------------- Step 6: seller identity details ----------------


def _complete_identity(client, token):
    response = _identity(client, token)
    assert response.status_code == 200, response.text


def _identity(
    client,
    token,
    *,
    filename="identity.png",
    content=b"\x89PNG\r\n\x1a\nfake-png-bytes",
    content_type="image/png",
    include_file=True,
    **overrides,
):
    data = {
        "full_legal_name": "Ada Chidinma Seller",
        "date_of_birth": "1990-05-14",
        "id_type": "nin",
        "id_number": "12345678901",
    }
    data.update({k: str(v) for k, v in overrides.items()})
    files = {"file": (filename, content, content_type)} if include_file else None
    return client.put(
        "/seller/kyc/identity", headers=_auth(token), data=data, files=files
    )


def test_seller_saves_identity_details_and_document(client, db):
    token, _, _ = _register(client, db)

    before = client.get("/seller/kyc", headers=_auth(token)).json()
    assert before["identity"]["complete"] is False
    assert before["identity"]["full_legal_name"] is None

    saved = _identity(client, token)
    assert saved.status_code == 200, saved.text
    identity = saved.json()
    assert identity["complete"] is True
    assert identity["full_legal_name"] == "Ada Chidinma Seller"
    assert identity["date_of_birth"] == "1990-05-14"
    assert identity["id_type"] == "nin"
    assert identity["id_number"] == "12345678901"
    assert identity["document"]["original_filename"] == "identity.png"
    assert identity["document"]["content_type"] == "image/png"
    assert identity["document"]["size_bytes"] == len(
        b"\x89PNG\r\n\x1a\nfake-png-bytes"
    )
    assert identity["document"]["uploaded_at"] is not None

    overview = client.get("/seller/kyc", headers=_auth(token)).json()
    assert overview["identity"] == identity

    download = client.get(
        "/seller/kyc/identity/document", headers=_auth(token)
    )
    assert download.status_code == 200
    assert download.headers["content-type"] == "image/png"
    assert download.content == b"\x89PNG\r\n\x1a\nfake-png-bytes"

    # Updating text fields without replacing the file keeps the document.
    updated = _identity(
        client,
        token,
        include_file=False,
        full_legal_name="Ada C. Seller",
        id_type="passport",
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["full_legal_name"] == "Ada C. Seller"
    assert body["id_type"] == "passport"
    assert body["document"]["original_filename"] == "identity.png"
    assert body["complete"] is True

    # Replacing the file swaps the stored document.
    replaced = _identity(
        client,
        token,
        filename="passport.pdf",
        content=b"%PDF-1.4 passport",
        content_type="application/pdf",
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["document"]["original_filename"] == "passport.pdf"
    download = client.get("/seller/kyc/identity/document", headers=_auth(token))
    assert download.content == b"%PDF-1.4 passport"


def test_seller_id_number_is_encrypted_at_rest(client, db):
    token, seller_id, _ = _register(client, db)
    id_number = "98765432109"

    saved = _identity(client, token, id_number=id_number)
    assert saved.status_code == 200, saved.text
    assert saved.json()["id_number"] == id_number

    raw = db.execute(
        text(
            "SELECT id_number FROM store_profiles "
            "WHERE id = CAST(:seller_id AS uuid)"
        ),
        {"seller_id": seller_id},
    ).scalar_one()
    assert raw != id_number
    assert id_number not in raw
    assert raw.startswith("gAAAAA")

    # Authorized seller and admin reads decrypt transparently.
    overview = client.get("/seller/kyc", headers=_auth(token)).json()
    assert overview["identity"]["id_number"] == id_number

    admin = _admin_token(db)
    detail = client.get(f"/admin/sellers/{seller_id}", headers=_auth(admin))
    assert detail.status_code == 200, detail.text
    assert detail.json()["identity"]["id_number"] == id_number


def test_identity_validation_and_privacy(client, db):
    first_token, _, first_email = _register(client, db)
    second_token, _, _ = _register(client, db, business_name="Bola Phones")

    # First save requires a document.
    assert _identity(client, first_token, include_file=False).status_code == 400
    # Unsupported type and future date are rejected.
    assert _identity(
        client, first_token, filename="id.exe", content=b"MZ", content_type="application/octet-stream"
    ).status_code == 400
    assert _identity(client, first_token, date_of_birth="2999-01-01").status_code == 400
    assert _identity(client, first_token, id_type="library_card").status_code == 400
    assert client.get("/seller/kyc", headers=_auth(first_token)).json()["identity"]["complete"] is False

    # 5 MB cap on identity document uploads.
    too_big = _identity(
        client,
        first_token,
        content=b"x" * (5 * 1024 * 1024 + 1),
    )
    assert too_big.status_code == 413, too_big.text

    saved = _identity(client, first_token)
    assert saved.status_code == 200, saved.text
    # Another seller cannot download the first seller's identity document.
    assert client.get(
        "/seller/kyc/identity/document", headers=_auth(second_token)
    ).status_code == 404
    assert client.get("/seller/kyc", headers=_auth(second_token)).json()["identity"]["complete"] is False

    # Identity details are locked once the application is under review.
    admin = _admin_token(db)
    requirement_id = _requirement(client, admin, "Government ID")
    _upload(client, first_token, requirement_id)
    _verify_email(db, first_email)
    assert _submit(client, first_token).status_code == 200
    assert _identity(client, first_token).status_code == 409
