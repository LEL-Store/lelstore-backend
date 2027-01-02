from db.session import Base
from sqlalchemy import (
    Column, String, UUID, Text, Date, Integer, DECIMAL,
    TIMESTAMP, func, Enum, ForeignKey, Boolean, Numeric, JSON,
    UniqueConstraint, CheckConstraint, Index, text
)
from sqlalchemy.orm import relationship

from core.pii_crypto import EncryptedString

# ---------------- USERS ----------------


class User(Base):
    __tablename__ = "users"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    email = Column(String(255), unique=True, index=True, nullable=False)
    hashed_password = Column(String(255), nullable=True)
    google_id = Column(String(255), unique=True, index=True, nullable=True)
    role = Column(Enum("customer", "seller", "admin",
                  name="user_roles"), default="customer")
    
    # Email verification
    email_verified = Column(Boolean, default=False)
    email_verified_at = Column(TIMESTAMP, nullable=True)
    
    # Security fields
    failed_login_attempts = Column(Integer, default=0)
    locked_until = Column(TIMESTAMP, nullable=True)
    last_login = Column(TIMESTAMP, nullable=True)
    password_changed_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    is_active = Column(Boolean, default=True)  # False = deletion requested / soft-deleted
    # Play-compliant grace-period deletion: request -> 30d blocked login -> purge PII.
    deletion_requested_at = Column(TIMESTAMP, nullable=True)
    deleted_at = Column(TIMESTAMP, nullable=True)  # purge due date (request + 30 days)
    
    
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    profile = relationship("Profile", back_populates="user", uselist=False)
    seller_profile = relationship(
        "StoreProfile",
        back_populates="user",
        foreign_keys="StoreProfile.user_id",
        uselist=False,
    )

    @property
    def name(self):
        if self.profile and self.profile.name:
            return self.profile.name
        if self.role == "admin":
            return "System Administrator"
        return self.email.split("@")[0]

    @property
    def phone(self):
        if self.profile and self.profile.phone:
            return self.profile.phone
        return None

    notifications = relationship("Notification", back_populates="recipient", cascade="all, delete-orphan")
    notification_prefs = relationship("NotificationPreferences", back_populates="user", uselist=False, cascade="all, delete-orphan")
    inspections = relationship("GeneralInspection", back_populates="user")
    agreements = relationship("GeneralAgreement", back_populates="user")
    financing_applications = relationship("FinancingApplication", back_populates="user", foreign_keys="[FinancingApplication.user_id]")


# ---------------- SYSTEM SETTINGS ----------------
class SystemSettings(Base):
    __tablename__ = "system_settings"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    scope = Column(String(50), unique=True, nullable=False, default="default")

    # General settings
    site_name = Column(String(255), nullable=False, default="LEL Marketplace")
    site_description = Column(Text, nullable=True)
    contact_email = Column(String(255), nullable=True)
    support_email = Column(String(255), nullable=True)
    currency = Column(String(10), nullable=False, default="NGN")
    language = Column(String(10), nullable=False, default="en")
    timezone = Column(String(100), nullable=False, default="Africa/Lagos")

    # Payment settings
    installment_min_percent = Column(Numeric(5, 2), nullable=False, default=0)
    installment_price_floor = Column(Numeric(15, 2), nullable=False, default=0)

    # Inspection policy settings
    minimum_inspection_notice_hours = Column(Integer, nullable=False, default=24)
    inspection_cancellation_cutoff_hours = Column(Integer, nullable=False, default=12)
    missed_inspection_expiry_hours = Column(Integer, nullable=False, default=24)

    # Security settings
    require_email_verification = Column(Boolean, nullable=False, default=True)
    access_token_lifetime_minutes = Column(Integer, nullable=False, default=30)
    max_login_attempts = Column(Integer, nullable=False, default=5)
    lockout_duration_minutes = Column(Integer, nullable=False, default=15)

    # Notification settings
    new_user_notifications = Column(Boolean, nullable=False, default=True)
    dispute_notifications = Column(Boolean, nullable=False, default=True)
    system_alerts = Column(Boolean, nullable=False, default=True)
    weekly_reports = Column(Boolean, nullable=False, default=True)

    # Store defaults (single-vendor)
    default_grace_period_days = Column(Integer, nullable=True)

    # Delivery settings
    base_delivery_price = Column(Numeric(15, 2), default=0)
    store_pickup_location = Column(Text, nullable=True)
    store_pickup_address = Column(Text, nullable=True)

    # Promo banner settings (admin-controlled storefront banner)
    promo_banner_enabled = Column(Boolean, nullable=False, default=False)
    promo_banner_tag = Column(String(50), nullable=True)
    promo_banner_headline = Column(String(255), nullable=True)
    promo_banner_discount_prefix = Column(String(100), nullable=True)
    promo_banner_discount_value = Column(String(50), nullable=True)
    promo_banner_discount_suffix = Column(String(50), nullable=True)
    promo_banner_cta_text = Column(String(100), nullable=True)
    promo_banner_cta_link = Column(String(255), nullable=True)

    # Seller settlement and payouts (phase 9)
    settlement_hold_days = Column(Integer, nullable=False, default=7, server_default="7")
    min_payout_amount = Column(
        Numeric(15, 2), nullable=False, default=1000, server_default="1000.00"
    )

    updated_by_user_id = Column(UUID, ForeignKey("users.id"), nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())


# ---------------- DELIVERY STATES ----------------
class DeliveryState(Base):
    __tablename__ = "delivery_states"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    state_name = Column(String(100), unique=True, nullable=False)
    delivery_price = Column(Numeric(15, 2), nullable=True)  # If null, uses base price
    is_active = Column(Boolean, default=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    addresses = relationship("Address", back_populates="delivery_state")


# ---------------- PROFILES (CUSTOMERS) ----------------
class Profile(Base):
    __tablename__ = "profiles"

    id = Column(UUID, ForeignKey("users.id"), primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    phone = Column(String(50), nullable=True)
    kyc_status = Column(Enum("pending", "approved", "rejected",
                        name="kyc_status"), nullable=False, server_default="pending")
    approval_date = Column(Date, nullable=True)
    avatar_url = Column(Text, nullable=True)
    bio = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    user = relationship("User", back_populates="profile")
    orders = relationship("Order", back_populates="buyer")
    payments = relationship("Payment", back_populates="buyer")
    addresses = relationship("Address", back_populates="user")
    reviews = relationship("Review", back_populates="user")
    wishlists = relationship("Wishlist", back_populates="user")
    stats = relationship("Stats", back_populates="user", uselist=False)


# ---------------- STORE PROFILE (main store + independent sellers) ----------------
class StoreProfile(Base):
    __tablename__ = "store_profiles"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    business_name = Column(String(255), nullable=False, default="LEL Store")
    description = Column(Text, nullable=True)
    contact_email = Column(String(255), nullable=True)
    contact_phone = Column(String(50), nullable=True)
    website_url = Column(Text, nullable=True)

    # Compulsory seller onboarding. Contact details and the store location are
    # collected after signup, before KYC submission and before any publishing
    # write. The main LEL Store row leaves these null.
    store_state_id = Column(
        UUID,
        ForeignKey("delivery_states.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    store_city = Column(String(100), nullable=True)
    store_address = Column(Text, nullable=True)
    onboarding_completed_at = Column(TIMESTAMP, nullable=True)

    # Seller identity. The main LEL Store row has no user, no seller_type and
    # is flagged `is_main_store`; independent sellers have all of the below.
    user_id = Column(
        UUID, ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    seller_type = Column(
        Enum("retailer", "car_dealer", "real_agent", name="seller_type"),
        nullable=True,
    )
    account_status = Column(
        Enum(
            "pending", "active", "suspended", "banned", "rejected",
            name="seller_account_status",
        ),
        nullable=True,
    )
    kyc_status = Column(
        Enum(
            "pending", "approved", "rejected",
            name="seller_kyc_status",
        ),
        nullable=True,
    )
    is_main_store = Column(Boolean, nullable=False, default=False, server_default="false")
    approved_by = Column(
        UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at = Column(TIMESTAMP, nullable=True)
    application_submitted_at = Column(TIMESTAMP, nullable=True)
    status_reason = Column(Text, nullable=True)

    # Step 6: KYC identity details (business owner / authorised representative).
    full_legal_name = Column(String(255), nullable=True)
    date_of_birth = Column(Date, nullable=True)
    id_type = Column(String(50), nullable=True)
    id_number = Column(EncryptedString(), nullable=True)
    identity_document_storage_key = Column(String(512), nullable=True)
    identity_document_filename = Column(String(255), nullable=True)
    identity_document_content_type = Column(String(100), nullable=True)
    identity_document_size_bytes = Column(Integer, nullable=True)
    identity_document_uploaded_at = Column(TIMESTAMP, nullable=True)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    @property
    def store_state_name(self):
        return self.store_state.state_name if self.store_state else None

    @property
    def onboarding_complete(self) -> bool:
        return bool(
            self.onboarding_completed_at
            and self.contact_email
            and self.contact_email.strip()
            and self.contact_phone
            and self.contact_phone.strip()
            and self.store_state_id
            and self.store_city
            and self.store_city.strip()
            and self.store_address
            and self.store_address.strip()
        )

    __table_args__ = (
        CheckConstraint(
            "(is_main_store IS TRUE AND user_id IS NULL) OR "
            "(is_main_store IS FALSE AND user_id IS NOT NULL "
            "AND seller_type IS NOT NULL AND account_status IS NOT NULL "
            "AND kyc_status IS NOT NULL)",
            name="ck_store_profiles_seller_shape",
        ),
        Index("uq_store_profiles_user_id", "user_id", unique=True),
        Index(
            "uq_store_profiles_main_store",
            "is_main_store",
            unique=True,
            postgresql_where=text("is_main_store IS TRUE"),
        ),
        CheckConstraint(
            "onboarding_completed_at IS NULL OR ("
            "contact_email IS NOT NULL AND btrim(contact_email) <> '' AND "
            "contact_phone IS NOT NULL AND btrim(contact_phone) <> '' AND "
            "store_state_id IS NOT NULL AND "
            "store_city IS NOT NULL AND btrim(store_city) <> '' AND "
            "store_address IS NOT NULL AND btrim(store_address) <> ''"
            ")",
            name="ck_store_profiles_onboarding_complete",
        ),
    )

    # Relationships
    user = relationship(
        "User", back_populates="seller_profile", foreign_keys=[user_id]
    )
    approved_by_user = relationship("User", foreign_keys=[approved_by])
    store_state = relationship("DeliveryState")
    products = relationship("Product", back_populates="seller")
    payments = relationship("Payment", back_populates="seller")
    kyc_documents = relationship(
        "SellerKycDocument",
        back_populates="seller",
        cascade="all, delete-orphan",
    )
    status_history = relationship(
        "SellerStatusHistory",
        back_populates="seller",
        cascade="all, delete-orphan",
        order_by="SellerStatusHistory.created_at.desc()",
    )
    delivery_states = relationship(
        "SellerDeliveryState",
        back_populates="seller",
        cascade="all, delete-orphan",
    )


# ---------------- SELLER DELIVERY ----------------
class SellerDeliveryState(Base):
    """A seller's own delivery coverage and price for one Nigerian state.

    This is deliberately separate from `DeliveryState`, which belongs to the
    main LEL Store. A seller is served only in states they explicitly
    configured and left active, at their own price; there is no fallback to
    main-store prices and no main-store free-delivery rule.

    `delivery_price` may be NULL only while the state is inactive (the plan's
    "not served" row). Activating a state requires a price.
    """

    __tablename__ = "seller_delivery_states"
    __table_args__ = (
        UniqueConstraint(
            "seller_id", "state_name", name="uq_seller_delivery_state"
        ),
        CheckConstraint(
            "is_active IS FALSE OR delivery_price IS NOT NULL",
            name="ck_seller_delivery_active_price",
        ),
        CheckConstraint(
            "delivery_price IS NULL OR delivery_price >= 0",
            name="ck_seller_delivery_price_non_negative",
        ),
        CheckConstraint(
            "estimated_days_min IS NULL OR estimated_days_max IS NULL "
            "OR estimated_days_max >= estimated_days_min",
            name="ck_seller_delivery_days_range",
        ),
    )

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    seller_id = Column(
        UUID,
        ForeignKey("store_profiles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Canonical Nigerian state name (e.g. "Lagos", "FCT"); validated in
    # `core/nigeria_states.py` so coverage can be compared reliably.
    state_name = Column(String(100), nullable=False)
    delivery_price = Column(Numeric(15, 2), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    # Step 6: estimated delivery window shown next to the price.
    estimated_days_min = Column(Integer, nullable=True)
    estimated_days_max = Column(Integer, nullable=True)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(
        TIMESTAMP,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )

    seller = relationship("StoreProfile", back_populates="delivery_states")


# ---------------- SELLER KYC / APPROVAL ----------------
class SellerKycRequirement(Base):
    """Admin-configured catalog of documents a seller must upload.

    Mirrors `FinancingDocumentRequirement`. `seller_type` is optional: NULL
    means the requirement applies to every seller, otherwise only to that
    seller type (e.g. a car-dealer licence).
    """

    __tablename__ = "seller_kyc_requirements"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    seller_type = Column(
        Enum("retailer", "car_dealer", "real_agent", name="seller_type"),
        nullable=True,
    )
    is_required = Column(Boolean, nullable=False, default=True)
    is_active = Column(Boolean, nullable=False, default=True)
    display_order = Column(Integer, nullable=False, default=0)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    documents = relationship("SellerKycDocument", back_populates="requirement")


class SellerKycDocument(Base):
    __tablename__ = "seller_kyc_documents"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    seller_id = Column(
        UUID,
        ForeignKey("store_profiles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    requirement_id = Column(
        UUID,
        ForeignKey("seller_kyc_requirements.id"),
        nullable=False,
        index=True,
    )
    original_filename = Column(String(255), nullable=False)
    # Opaque key under KYC_STORAGE_DIR. Never expose this path to clients.
    storage_key = Column(String(512), nullable=False, unique=True)
    content_type = Column(String(100), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    status = Column(
        Enum(
            "pending", "approved", "rejected",
            name="kyc_document_status",
        ),
        nullable=False,
        default="pending",
    )
    review_notes = Column(Text, nullable=True)
    uploaded_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    reviewed_at = Column(TIMESTAMP, nullable=True)
    reviewed_by = Column(
        UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    seller = relationship("StoreProfile", back_populates="kyc_documents")
    requirement = relationship("SellerKycRequirement", back_populates="documents")
    reviewer = relationship("User", foreign_keys=[reviewed_by])


class SellerStatusHistory(Base):
    """Append-only record of seller account/KYC transitions."""

    __tablename__ = "seller_status_history"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    seller_id = Column(
        UUID,
        ForeignKey("store_profiles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    actor_id = Column(
        UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    action = Column(String(50), nullable=False)
    from_account_status = Column(String(30), nullable=True)
    to_account_status = Column(String(30), nullable=True)
    from_kyc_status = Column(String(30), nullable=True)
    to_kyc_status = Column(String(30), nullable=True)
    reason = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())

    seller = relationship("StoreProfile", back_populates="status_history")
    actor = relationship("User", foreign_keys=[actor_id])


# ---------------- CATEGORIES ----------------
class Category(Base):
    __tablename__ = "categories"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text, nullable=True)
    icon = Column(String(50), nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())

    # Relationships
    products = relationship("Product", back_populates="category")


# ---------------- PRODUCTS ----------------
class Product(Base):
    __tablename__ = "products"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    price = Column(Numeric(15, 2), nullable=False)
    # Sale: base `price` is never mutated; discount window controls the display.
    # NULL/0 percent = no sale. Blank start/end = active immediately/indefinitely.
    discount_percent = Column(Numeric(5, 2), nullable=True, default=None)
    discount_starts_at = Column(TIMESTAMP, nullable=True, default=None)
    discount_ends_at = Column(TIMESTAMP, nullable=True, default=None)
    stock_quantity = Column(Integer, default=0)
    # Phase 12: last stock level the seller was alerted about (low / out),
    # cleared once restocked, so each drop is notified once.
    stock_alert_level = Column(String(10), nullable=True)
    category_id = Column(UUID, ForeignKey("categories.id"), nullable=False)
    status = Column(Enum("active", "inactive", "out_of_stock",
                    name="product_status"), default="active")
    amenities = Column(JSON, nullable=True, default=list)
    # Step 6: listing lifecycle/moderation (independent of the storefront status).
    lifecycle_status = Column(String(20), nullable=False, default="published", server_default="published")
    lifecycle_reason = Column(Text, nullable=True)
    # Step 6: product attributes shown on the seller listing form.
    brand = Column(String(120), nullable=True)
    condition = Column(String(50), nullable=True)
    colour = Column(String(80), nullable=True)
    size_variant = Column(String(120), nullable=True)
    warranty = Column(String(120), nullable=True)
    key_attributes = Column(JSON, nullable=True, default=list)
    # Step 6: public product detail views.
    views_count = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    seller = relationship("StoreProfile", back_populates="products")
    category = relationship("Category", back_populates="products")
    # Order items should NOT be cascade deleted - they're part of financial records
    order_items = relationship("OrderItem", back_populates="product")
    # Reviews and wishlists can be cascade deleted since they become meaningless without the product
    reviews = relationship("Review", back_populates="product", cascade="all, delete-orphan")
    wishlists = relationship("Wishlist", back_populates="product", cascade="all, delete-orphan")
    images = relationship("AssetImage", back_populates="product", cascade="all, delete-orphan")


class AssetImage(Base):
    __tablename__ = "asset_images"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    image_url = Column(Text, nullable=False)
    
    # Optional foreign keys for different asset types
    product_id = Column(UUID, ForeignKey("products.id", ondelete="CASCADE"), nullable=True)
    car_id = Column(UUID, ForeignKey("cars.id", ondelete="CASCADE"), nullable=True)
    property_id = Column(UUID, ForeignKey("properties.id", ondelete="CASCADE"), nullable=True)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())

    # Relationships
    product = relationship("Product", back_populates="images")
    car = relationship("Car", back_populates="images")
    property = relationship("Property", back_populates="images")


# ---------------- ORDERS ----------------
class Order(Base):
    __tablename__ = "orders"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    buyer_id = Column(UUID, ForeignKey("profiles.id"), nullable=False)
    total_amount = Column(Numeric(15, 2), nullable=False)
    status = Column(Enum("pending", "processing", "paid", "shipped", "delivered",
                    "cancelled", "partially_shipped", "partially_delivered",
                    "partially_cancelled", name="order_status"), default="pending")
    delivery_address = Column(UUID, ForeignKey("addresses.id"), nullable=True)
    estimated_delivery_date = Column(TIMESTAMP, nullable=True)  # Admin-settable; defaults to created_at + 7 days on the frontend when unset

    # Delivery fields
    delivery_type = Column(Enum("pickup", "delivery", name="delivery_type"), default="delivery")
    delivery_fee = Column(Numeric(15, 2), default=0)

    # Referral reward orders are still normal orders for fulfilment, but are
    # distinguishable for reporting and never charged for the product itself.
    order_type = Column(
        Enum("standard", "referral_reward", name="order_type"),
        nullable=False,
        server_default="standard",
    )
    referral_claim_id = Column(
        UUID,
        ForeignKey("referral_reward_claims.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
    )
    pickup_location = Column(Text, nullable=True)  # For pickup orders
    pickup_address = Column(Text, nullable=True)  # Full address snapshot at checkout

    # Payment URL fields
    payment_url = Column(Text, nullable=True)  # Legacy hosted-checkout URL (unused by Flutterwave Direct API)
    payment_reference = Column(String(100), nullable=True)  # Our tx_ref, sent to Flutterwave as tx_ref
    payment_initialized_at = Column(TIMESTAMP, nullable=True)  # When payment was first initialized

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    buyer = relationship("Profile", back_populates="orders")
    delivery_addr = relationship("Address", back_populates="orders")
    order_items = relationship(
        "OrderItem", back_populates="order", cascade="all, delete-orphan")
    fulfillment_groups = relationship(
        "OrderFulfillmentGroup",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderFulfillmentGroup.created_at.asc()",
    )
    payments = relationship("Payment", back_populates="order")


# ---------------- ORDER ITEMS ----------------
# One shared Enum instance so both order items and fulfillment groups use the
# exact same Postgres type (`order_item_status`) instead of creating it twice.
ORDER_ITEM_STATUS_VALUES = (
    "pending", "processing", "paid", "shipped", "delivered", "cancelled",
)
order_item_status_enum = Enum(*ORDER_ITEM_STATUS_VALUES, name="order_item_status")


class OrderItem(Base):
    __tablename__ = "order_items"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    order_id = Column(UUID, ForeignKey(
        "orders.id", ondelete="CASCADE"), nullable=False)
    product_id = Column(UUID, ForeignKey(
        "products.id", ondelete="CASCADE"), nullable=False)
    quantity = Column(Integer, nullable=False)
    price = Column(Numeric(15, 2), nullable=False)
    status = Column(order_item_status_enum, default="pending", nullable=False)
    # Phase 6: the seller/sub-order this line belongs to. NULL only on legacy
    # rows created before mixed-cart checkout; new rows are always grouped.
    fulfillment_group_id = Column(
        UUID,
        ForeignKey("order_fulfillment_groups.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    order = relationship("Order", back_populates="order_items")
    product = relationship("Product", back_populates="order_items")
    fulfillment_group = relationship(
        "OrderFulfillmentGroup", back_populates="items"
    )


# ---------------- FULFILLMENT GROUPS ----------------
class OrderFulfillmentGroup(Base):
    """One seller's (or the main store's) slice of a customer order.

    A mixed cart creates one group per fulfilment owner. Each group snapshots
    its own items subtotal, delivery fee, delivery policy and destination at
    checkout, so later price changes never rewrite a placed order. This is the
    unit phase 7 seller order management operates on.
    """

    __tablename__ = "order_fulfillment_groups"
    __table_args__ = (
        UniqueConstraint(
            "order_id", "seller_id", name="uq_order_fulfillment_group_seller"
        ),
        CheckConstraint(
            "delivery_policy IN ('main_store', 'seller', 'pickup')",
            name="ck_fulfillment_group_delivery_policy",
        ),
        CheckConstraint(
            "subtotal >= 0 AND delivery_fee >= 0",
            name="ck_fulfillment_group_non_negative_amounts",
        ),
    )

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    order_id = Column(
        UUID, ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    seller_id = Column(
        UUID, ForeignKey("store_profiles.id"), nullable=False, index=True
    )
    subtotal = Column(Numeric(15, 2), nullable=False, default=0)
    delivery_fee = Column(Numeric(15, 2), nullable=False, default=0)
    delivery_policy = Column(String(20), nullable=False, default="main_store")
    delivery_state = Column(String(100), nullable=True)
    status = Column(
        order_item_status_enum, nullable=False, server_default="pending"
    )
    # Phase 7 seller fulfilment metadata.
    carrier = Column(String(100), nullable=True)
    tracking_number = Column(String(255), nullable=True)
    cancellation_reason = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    order = relationship("Order", back_populates="fulfillment_groups")
    seller = relationship("StoreProfile")
    items = relationship("OrderItem", back_populates="fulfillment_group")
    events = relationship(
        "OrderFulfillmentEvent",
        back_populates="group",
        cascade="all, delete-orphan",
        order_by="OrderFulfillmentEvent.created_at.asc()",
    )

    @property
    def seller_name(self):
        return self.seller.business_name if self.seller else None

    # Phase 12 contact privacy: customers see the store's name and city; the
    # store's address and phone only for a paid pickup order. Never the
    # seller's personal or KYC details.
    @property
    def seller_city(self):
        if self.seller is None or self.seller.is_main_store:
            return None
        return self.seller.store_city

    @property
    def pickup_contact(self):
        seller = self.seller
        if (
            seller is None or seller.is_main_store or self.delivery_policy != "pickup"
            or self.status in ("pending", "cancelled")
        ):
            return None
        return {
            "address": seller.store_address,
            "city": seller.store_city,
            "state": seller.store_state_name,
            "phone": seller.contact_phone,
        }

    @property
    def is_main_store(self) -> bool:
        return self.delivery_policy in ("main_store", "pickup")


class OrderFulfillmentEvent(Base):
    """Durable status/audit trail for one seller's fulfilment group.

    Phase 7 sellers move their own group through paid → processing → shipped →
    delivered, or cancel it with a reason. Payment reconciliation and admin
    order actions also record events so the timeline never depends on a single
    mutable `updated_at` column.
    """

    __tablename__ = "order_fulfillment_group_events"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    group_id = Column(
        UUID,
        ForeignKey("order_fulfillment_groups.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = Column(order_item_status_enum, nullable=False)
    actor_user_id = Column(
        UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    actor_role = Column(String(20), nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())

    group = relationship("OrderFulfillmentGroup", back_populates="events")


# ---------------- PAYMENTS ----------------
class Payment(Base):
    __tablename__ = "payments"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    order_id = Column(UUID, ForeignKey("orders.id"), nullable=True)
    agreement_id = Column(UUID, ForeignKey("general_agreements.id"), nullable=True)
    buyer_id = Column(UUID, ForeignKey("profiles.id"), nullable=False)
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=True)
    amount = Column(Numeric(15, 2), nullable=False)

    status = Column(Enum("pending", "completed", "failed",
                    "refunded", name="payment_status"), default="pending")
    payment_category = Column(Enum("order", "asset_deposit", "asset_installment", "full_pay", 
                                  name="payment_category"), default="order")
    # type for internal handling (deposit, installment, etc)
    payment_type = Column(Enum("order", "deposit", "installment", "full_pay", 
                               name="asset_payment_type"), nullable=True)
    payment_method = Column(String(50), nullable=True, default="flutterwave")
    transaction_id = Column(String(100), unique=True, nullable=False)
    # Human-readable receipt identifier (RCPT-YYYYMMDD-XXXXXXXX). Nullable so a
    # missed creation path degrades to a derived value instead of failing the
    # insert; tighten to NOT NULL once every creation path is verified.
    receipt_number = Column(String(50), unique=True, index=True, nullable=True)
    
    # Payment URL fields
    authorization_url = Column(Text, nullable=True)  # Legacy Paystack field, unused by Flutterwave Direct API
    access_code = Column(String(100), nullable=True)  # Legacy Paystack field, unused by Flutterwave Direct API
    reference = Column(String(100), nullable=True)  # Our tx_ref (LEL_…), sent to Flutterwave as tx_ref
    transaction_metadata = Column(JSON, nullable=True)  # Arbitrary payment metadata (fee breakdown, etc.)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    order = relationship("Order", back_populates="payments")
    agreement = relationship("GeneralAgreement", back_populates="payments")
    buyer = relationship("Profile", back_populates="payments")
    seller = relationship("StoreProfile", back_populates="payments")


# ---------------- REVIEWS ----------------
class Review(Base):
    __tablename__ = "reviews"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    # A review belongs to exactly one of product_id/car_id/property_id (enforced in the service layer).
    product_id = Column(UUID, ForeignKey("products.id"), nullable=True)
    car_id = Column(UUID, ForeignKey("cars.id"), nullable=True)
    property_id = Column(UUID, ForeignKey("properties.id"), nullable=True)
    user_id = Column(UUID, ForeignKey("profiles.id"), nullable=False)
    # Should add CHECK constraint (1-5)
    rating = Column(Integer, nullable=False)
    comment = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    product = relationship("Product", back_populates="reviews")
    car = relationship("Car")
    property = relationship("Property")
    user = relationship("Profile", back_populates="reviews")


# ---------------- ADDRESSES ----------------
class Address(Base):
    __tablename__ = "addresses"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    user_id = Column(UUID, ForeignKey("profiles.id"), nullable=False)
    title = Column(String(50), nullable=False)
    street_address = Column(String(255), nullable=False)
    city = Column(String(100), nullable=False)
    state_province = Column(String(100), nullable=False)  # Kept for backward compatibility
    delivery_state_id = Column(UUID, ForeignKey("delivery_states.id"), nullable=True)  # New foreign key
    postal_code = Column(String(20), nullable=False)
    country = Column(String(100), nullable=False)
    is_default = Column(Boolean, default=False)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    user = relationship("Profile", back_populates="addresses")
    orders = relationship("Order", back_populates="delivery_addr")
    delivery_state = relationship("DeliveryState", back_populates="addresses")


# ---------------- WISHLISTS ----------------
class Wishlist(Base):
    __tablename__ = "wishlists"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    user_id = Column(UUID, ForeignKey("profiles.id"), nullable=False)
    product_id = Column(UUID, ForeignKey("products.id"), nullable=False)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    user = relationship("Profile", back_populates="wishlists")
    product = relationship("Product", back_populates="wishlists")


# ---------------- USER STATS ----------------
class Stats(Base):
    __tablename__ = "stats"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    user_id = Column(UUID, ForeignKey("profiles.id"),
                     unique=True, nullable=False)
    total_buys = Column(Integer, default=0)
    total_sells = Column(Integer, default=0)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    # Relationships
    user = relationship("Profile", back_populates="stats")


# ---------------- ADMIN STATS ----------------
class AdminStats(Base):
    __tablename__ = "admin_stats"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    total_users = Column(Integer, default=0)
    total_products = Column(Integer, default=0)
    total_orders = Column(Integer, default=0)
    total_payments = Column(Integer, default=0)
    total_revenue = Column(DECIMAL(12, 2), default=0)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())


# ---------------- NOTIFICATIONS ----------------
class Notification(Base):
    __tablename__ = "notifications"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    user_id = Column(UUID, ForeignKey("users.id"), nullable=False, index=True)

    type = Column(Enum(
        "order_confirmed",
        "order_processing",
        "order_shipped",
        "order_delivered",
        "order_cancelled",
        "payment_successful",
        "payment_failed",
        "account_verified",
        "password_changed",
        "profile_updated",
        "wishlist_item_back_in_stock",
        "system_announcement",
        "promotional_offer",
        "car_approved",
        "car_rejected",
        "inspection_scheduled",
        "inspection_confirmed",
        "inspection_rejected",
        "inspection_complete",
        "property_acquired",
        "agreement_created",
        "agreement_approved",
        "agreement_rejected",
        "agreement_activated",
        "agreement_completed",
        "agreement_update",
        "installment_paid",
        "payment_refunded",
        "payment_reminder",
        "installment_due",
        "installment_defaulted",
        "financing_application_submitted",
        "financing_application_approved",
        "financing_application_rejected",
        "financing_application_revoked",
        "referral_confirmed",
        "referral_qualified",
        "referral_reward_awarded",
        "referral_order_created",
        name="notification_type"
    ), nullable=False)

    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)

    priority = Column(Enum("low", "medium", "high", "urgent", name="notification_priority"), default="low")

    channels = Column(Text, nullable=False, default="in_app")  # comma-separated values

    data = Column(Text, nullable=True)  # JSON string

    is_read = Column(Boolean, default=False)
    is_sent = Column(Boolean, default=False)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    read_at = Column(TIMESTAMP, nullable=True)
    sent_at = Column(TIMESTAMP, nullable=True)
    expires_at = Column(TIMESTAMP, nullable=True)

    # Relationships
    recipient = relationship("User", back_populates="notifications")


class NotificationPreferences(Base):
    __tablename__ = "notification_preferences"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    user_id = Column(UUID, ForeignKey("users.id"), unique=True, nullable=False, index=True)

    # Email
    email_order_updates = Column(Boolean, default=True)
    email_payment_updates = Column(Boolean, default=True)
    email_account_updates = Column(Boolean, default=True)
    email_promotional_offers = Column(Boolean, default=False)
    email_system_announcements = Column(Boolean, default=True)

    # SMS
    sms_order_updates = Column(Boolean, default=False)
    sms_payment_updates = Column(Boolean, default=False)
    sms_account_updates = Column(Boolean, default=False)

    # Push
    push_order_updates = Column(Boolean, default=True)
    push_payment_updates = Column(Boolean, default=True)
    push_account_updates = Column(Boolean, default=True)
    push_promotional_offers = Column(Boolean, default=False)

    # In-app
    in_app_order_updates = Column(Boolean, default=True)
    in_app_payment_updates = Column(Boolean, default=True)
    in_app_account_updates = Column(Boolean, default=True)
    in_app_promotional_offers = Column(Boolean, default=True)
    in_app_system_announcements = Column(Boolean, default=True)
    # Phase 12 seller groups.
    email_listing_updates = Column(Boolean, nullable=False, default=True, server_default="true")
    push_listing_updates = Column(Boolean, nullable=False, default=True, server_default="true")
    in_app_listing_updates = Column(Boolean, nullable=False, default=True, server_default="true")
    email_dispute_updates = Column(Boolean, nullable=False, default=True, server_default="true")
    push_dispute_updates = Column(Boolean, nullable=False, default=True, server_default="true")
    in_app_dispute_updates = Column(Boolean, nullable=False, default=True, server_default="true")

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    # Relationships
    user = relationship("User", back_populates="notification_prefs")


# ---------------- AUTOMOTIVE ----------------

class Car(Base):
    __tablename__ = "cars"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False)
    brand = Column(String(100), nullable=False)
    model = Column(String(100), nullable=False)
    year = Column(Integer, nullable=False)
    price = Column(Numeric(15, 2), nullable=False)
    min_deposit_percentage = Column(Numeric(5, 2), default=10)
    monthly_allowed = Column(Boolean, nullable=False, default=True)

    status = Column(Enum("available", "out_of_stock", name="car_listing_status"), default="available")
    lifecycle_status = Column(String(20), nullable=False, default="published", server_default="published")
    lifecycle_reason = Column(Text, nullable=True)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    # Relationships
    seller = relationship("StoreProfile")
    units = relationship("CarUnit", back_populates="car_listing", cascade="all, delete-orphan")
    images = relationship("AssetImage", back_populates="car", cascade="all, delete-orphan")
    inspections = relationship("GeneralInspection", primaryjoin="and_(Car.id==foreign(GeneralInspection.asset_id), GeneralInspection.asset_type=='automotive')", back_populates="car", cascade="all, delete-orphan")
    agreements = relationship("GeneralAgreement", primaryjoin="and_(Car.id==foreign(GeneralAgreement.asset_id), GeneralAgreement.asset_type=='automotive')", back_populates="car", cascade="all, delete-orphan")


class CarUnit(Base):
    __tablename__ = "car_units"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    car_id = Column(UUID, ForeignKey("cars.id"), nullable=False)
    vin = Column(String(100), unique=True, nullable=False)
    mileage = Column(Integer, nullable=False)
    color = Column(String(50), nullable=True)
    status = Column(Enum("available", "inspected", "awaiting_payment", "sold", "reserved", 
                        name="unit_status"), default="available")
    
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    # Relationships
    car_listing = relationship("Car", back_populates="units")




# ---------------- REAL ESTATE ----------------

class Property(Base):
    __tablename__ = "properties"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    price = Column(Numeric(15, 2), nullable=False)
    min_deposit_percentage = Column(Numeric(5, 2), default=10)
    monthly_allowed = Column(Boolean, nullable=False, default=True)
    location = Column(String(255), nullable=False)
    buildings_count = Column(Integer, default=1)
    bedrooms = Column(Integer, nullable=True)
    bathrooms = Column(Numeric(3, 1), nullable=True)
    square_feet = Column(Integer, nullable=True)
    amenities = Column(JSON, nullable=True, default=list)
    latitude = Column(Numeric(9, 6), nullable=True)
    longitude = Column(Numeric(9, 6), nullable=True)

    listing_type = Column(Enum("sale", "rental", "professional", name="listing_type"), default="sale")
    status = Column(Enum("available", "pending_inspection", "property_inspected", "awaiting_payment", 
                        "reserved", "sold", "rented", "under_financing", "acquired", "disabled", name="property_status"), default="available")
    lifecycle_status = Column(String(20), nullable=False, default="published", server_default="published")
    lifecycle_reason = Column(Text, nullable=True)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    # Relationships
    seller = relationship("StoreProfile")
    images = relationship("AssetImage", back_populates="property", cascade="all, delete-orphan")
    inspections = relationship("GeneralInspection", primaryjoin="and_(Property.id==foreign(GeneralInspection.asset_id), GeneralInspection.asset_type=='property')", back_populates="property", cascade="all, delete-orphan", overlaps="inspections")
    agreements = relationship("GeneralAgreement", primaryjoin="and_(Property.id==foreign(GeneralAgreement.asset_id), GeneralAgreement.asset_type=='property')", back_populates="property", cascade="all, delete-orphan", overlaps="agreements")
    units = relationship("PropertyUnit", back_populates="property", cascade="all, delete-orphan")


class PropertyUnit(Base):
    __tablename__ = "property_units"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    property_id = Column(UUID, ForeignKey("properties.id"), nullable=False)
    
    unit_name = Column(String(100), nullable=True) # e.g. Block A, Building 1
    unit_number = Column(String(50), nullable=True) # e.g. Flat 101, Apartment A
    status = Column(Enum("available", "pending_inspection", "property_inspected", "awaiting_payment", 
                        "reserved", "sold", "rented", "under_financing", "acquired", 
                        name="property_unit_status"), default="available")
    
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    property = relationship("Property", back_populates="units")


# ---------------- UNIFIED ASSET MODELS (NEW) ----------------

class GeneralInspection(Base):
    __tablename__ = "general_inspections"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False)
    user_id = Column(UUID, ForeignKey("users.id"), nullable=False)

    asset_type = Column(Enum("automotive", "property", name="asset_category"), nullable=False)
    asset_id = Column(UUID, nullable=False)
    unit_id = Column(UUID, nullable=True)

    inspection_date = Column(TIMESTAMP, nullable=False)
    notes = Column(Text, nullable=True)
    agreed_price = Column(Numeric(15, 2), nullable=True)
    
    status = Column(Enum("scheduled", "confirmed", "completed", "rejected", 
                        "agreement_pending", "agreement_accepted", 
                        name="gen_inspection_status"), default="scheduled")
    
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    # Relationships
    seller = relationship("StoreProfile")
    user = relationship("User", back_populates="inspections")
    car = relationship("Car", primaryjoin="and_(foreign(GeneralInspection.asset_id)==Car.id, GeneralInspection.asset_type=='automotive')", back_populates="inspections", overlaps="property,inspections")
    property = relationship("Property", primaryjoin="and_(foreign(GeneralInspection.asset_id)==Property.id, GeneralInspection.asset_type=='property')", back_populates="inspections", overlaps="car,inspections")


class GeneralAgreement(Base):
    __tablename__ = "general_agreements"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False)
    user_id = Column(UUID, ForeignKey("users.id"), nullable=False)
    inspection_id = Column(UUID, ForeignKey("general_inspections.id"), nullable=True)
    
    asset_type = Column(Enum("automotive", "property", name="asset_category"), nullable=False)
    asset_id = Column(UUID, nullable=False)
    unit_id = Column(UUID, nullable=True)
    
    total_price = Column(Numeric(15, 2), nullable=False)
    deposit_paid = Column(Numeric(15, 2), nullable=True)
    remaining_balance = Column(Numeric(15, 2), nullable=True)
    
    plan_type = Column(Enum("structured", "flexible", name="financing_plan_type"), nullable=False)
    payment_plan = Column(Enum("monthly", "full_payment", "installment", name="agreement_payment_plan"), nullable=False)
    duration_months = Column(Integer, nullable=True)
    monthly_installment = Column(Numeric(15, 2), nullable=True)
    next_due_date = Column(TIMESTAMP, nullable=True)
    
    status = Column(Enum("pending_review", "pending_deposit", "active", "completed", "defaulted", "cancelled", 
                        name="gen_agreement_status"), default="pending_review")
    
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    # Relationships
    seller = relationship("StoreProfile")
    user = relationship("User", back_populates="agreements")
    inspection = relationship("GeneralInspection")
    payments = relationship("Payment", back_populates="agreement")
    car = relationship("Car", primaryjoin="and_(foreign(GeneralAgreement.asset_id)==Car.id, GeneralAgreement.asset_type=='automotive')", back_populates="agreements", overlaps="property,agreements")
    property = relationship("Property", primaryjoin="and_(foreign(GeneralAgreement.asset_id)==Property.id, GeneralAgreement.asset_type=='property')", back_populates="agreements", overlaps="car,agreements")


class PaymentMandate(Base):
    """A recurring card-token authorization (Flutterwave tokenized charge) backing a
    structured GeneralAgreement's monthly installments. One mandate per agreement."""
    __tablename__ = "payment_mandates"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    agreement_id = Column(UUID, ForeignKey("general_agreements.id"), nullable=False, unique=True)
    user_id = Column(UUID, ForeignKey("users.id"), nullable=False)

    provider = Column(String(50), nullable=False, default="flutterwave")
    status = Column(Enum("pending_authorization", "active", "revoked", "failed",
                        name="mandate_status"), default="pending_authorization")

    # Flutterwave tokenized charges must reuse the exact email the token was created with.
    email = Column(String(255), nullable=False)
    reference = Column(String(100), nullable=True)  # local mandate reference (LEL_MANDATE_…)
    authorization_code = Column(String(255), nullable=True)  # Flutterwave card token (flw-t1nf-…)
    bank_name = Column(String(100), nullable=True)
    account_number_last4 = Column(String(10), nullable=True)
    failed_attempts = Column(Integer, nullable=False, default=0)
    authorized_at = Column(TIMESTAMP, nullable=True)  # set once the card token is captured

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    agreement = relationship("GeneralAgreement")


# ---------------- FINANCING APPLICATIONS ----------------

class FinancingDocumentRequirement(Base):
    """Admin-configured catalog of document types applicants must upload
    alongside a FinancingApplication (e.g. "Government ID", "Payslip")."""
    __tablename__ = "financing_document_requirements"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    is_required = Column(Boolean, nullable=False, default=True)
    is_active = Column(Boolean, nullable=False, default=True)
    display_order = Column(Integer, nullable=False, default=0)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    documents = relationship("FinancingApplicationDocument", back_populates="requirement")


class FinancingApplication(Base):
    """A customer's profile-level financing eligibility application. Not tied to a
    specific asset - once approved, the user may select monthly/installment plans on
    any purchase. Rows are never reused across submissions: rejection/revocation is
    terminal for that row and a resubmission creates a new one, preserving history."""
    __tablename__ = "financing_applications"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    user_id = Column(UUID, ForeignKey("users.id"), nullable=False, index=True)

    employment_status = Column(Enum(
        "employed", "self_employed", "business_owner", "unemployed", "retired", "student",
        name="financing_employment_status"
    ), nullable=False)
    employer_name = Column(String(255), nullable=True)
    job_title = Column(String(255), nullable=True)
    monthly_income = Column(Numeric(15, 2), nullable=False)
    employment_duration_months = Column(Integer, nullable=True)
    additional_notes = Column(Text, nullable=True)

    status = Column(Enum(
        "pending_review", "approved", "rejected", "revoked",
        name="financing_application_status"
    ), default="pending_review", nullable=False)

    reviewed_by = Column(UUID, ForeignKey("users.id"), nullable=True)
    reviewed_at = Column(TIMESTAMP, nullable=True)
    decision_reason = Column(Text, nullable=True)

    revoked_by = Column(UUID, ForeignKey("users.id"), nullable=True)
    revoked_at = Column(TIMESTAMP, nullable=True)
    revocation_reason = Column(Text, nullable=True)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    user = relationship("User", back_populates="financing_applications", foreign_keys=[user_id])
    documents = relationship("FinancingApplicationDocument", back_populates="application", cascade="all, delete-orphan")


class FinancingApplicationDocument(Base):
    __tablename__ = "financing_application_documents"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    application_id = Column(UUID, ForeignKey("financing_applications.id", ondelete="CASCADE"), nullable=False)
    requirement_id = Column(UUID, ForeignKey("financing_document_requirements.id"), nullable=False)
    document_url = Column(Text, nullable=False)
    original_filename = Column(String(255), nullable=True)
    uploaded_at = Column(TIMESTAMP, server_default=func.current_timestamp())

    application = relationship("FinancingApplication", back_populates="documents")
    requirement = relationship("FinancingDocumentRequirement", back_populates="documents")


# ---------------- AUDIT LOGS ----------------

class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    admin_id = Column(UUID, ForeignKey("users.id"), nullable=False)
    target_id = Column(UUID, nullable=True)
    action = Column(String(255), nullable=False)
    details = Column(Text, nullable=True)
    
    timestamp = Column(TIMESTAMP, server_default=func.current_timestamp())

    # Relationships
    admin = relationship("User")


# ---------------- DISPUTES (NEW) ----------------

class Dispute(Base):
    __tablename__ = "disputes"
    __table_args__ = (
        # One open dispute per seller group.
        Index(
            "uq_dispute_open_group", "group_id", unique=True,
            postgresql_where=text("group_id IS NOT NULL AND status NOT IN ('resolved', 'closed')"),
        ),
    )

    id = Column(UUID, primary_key=True, index=True, default=func.gen_random_uuid())
    user_id = Column(UUID, ForeignKey("users.id"), nullable=False, index=True)
    order_id = Column(UUID, ForeignKey("orders.id"), nullable=True, index=True)
    agreement_id = Column(UUID, ForeignKey("general_agreements.id"), nullable=True, index=True)
    
    title = Column(String(255), nullable=False)
    reason = Column(Text, nullable=False)
    status = Column(
        Enum("open", "under_review", "resolved", "closed", "awaiting_seller", name="dispute_status_enum"),
        default="open",
    )
    resolution_notes = Column(Text, nullable=True)

    # Phase 10: a dispute against one independent seller's part of an order.
    # Legacy disputes (whole order / agreement) leave these empty.
    group_id = Column(
        UUID, ForeignKey("order_fulfillment_groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=True, index=True)
    reason_code = Column(String(30), nullable=True)
    requested_outcome = Column(String(20), nullable=True)
    # [{"order_item_id": ..., "quantity": n}] — the items the customer disputes.
    items = Column(JSON, nullable=True)
    seller_response_due_at = Column(TIMESTAMP(timezone=True), nullable=True, index=True)
    seller_reminded_at = Column(TIMESTAMP(timezone=True), nullable=True)
    seller_responded_at = Column(TIMESTAMP(timezone=True), nullable=True)
    escalated_at = Column(TIMESTAMP(timezone=True), nullable=True)
    outcome = Column(String(20), nullable=True)
    resolution_reason = Column(Text, nullable=True)
    resolved_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_at = Column(TIMESTAMP(timezone=True), nullable=True)
    refund_id = Column(UUID, ForeignKey("order_group_refunds.id", ondelete="SET NULL"), nullable=True)
    
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(), onupdate=func.current_timestamp())

    # Relationships
    user = relationship("User", foreign_keys=[user_id])
    order = relationship("Order")
    agreement = relationship("GeneralAgreement")


# ---------------- LEGAL DOCelationship("GeneralAgreement")


# ---------------- LEGAL DOCUMENTS (admin-editable public pages) ----------------


class LegalDocument(Base):
    """Terms of Service and Privacy Policy: structured JSON + rendered HTML; public read."""

    __tablename__ = "legal_documents"

    slug = Column(String(32), primary_key=True)
    body_html = Column(Text, nullable=True)
    effective_date_label = Column(String(120), nullable=True)
    effective_date = Column(Date, nullable=True)
    structure_json = Column(Text, nullable=True)
    updated_at = Column(
        TIMESTAMP,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


# ---------------- CAMPAIGN BANNERS (admin-managed home carousel) ----------------


class CampaignBanner(Base):
    """Home hero carousel slides managed by admins; public read of active ones."""

    __tablename__ = "campaign_banners"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    title = Column(String(255), nullable=False, default="")
    subtitle = Column(String(500), nullable=True)
    image_url = Column(Text, nullable=False)
    cta_text = Column(String(100), nullable=True)
    cta_link = Column(String(500), nullable=True)
    display_order = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(),
                        onupdate=func.current_timestamp())


# ---------------- EXTERNAL PAYMENTS (admin-recorded, offline sales) ----------------
# Standalone ledger for cash / bank-transfer / POS sales to anyone (customer
# or guest). Deliberately NOT linked to `payments`: no FK either way, so the
# Flutterwave flow is untouched. The receipt PDF is generated on the FE,
# uploaded to Cloudinary, and only the URL is stored here (V1: public
# unguessable URL).


class ExternalPayment(Base):
    __tablename__ = "external_payments"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    # EXT-RCPT-YYYYMMDD-XXXXXXXX — distinct prefix so it never collides with
    # payments.RCPT-... in UX/search.
    receipt_number = Column(String(50), unique=True, index=True, nullable=False)
    payer_name = Column(String(255), nullable=False)
    payer_email = Column(String(255), nullable=False, index=True)
    payer_phone = Column(String(50), nullable=True)
    # Optional link when the email matches a registered customer; NULL = guest.
    buyer_id = Column(UUID, ForeignKey("profiles.id"), nullable=True)
    amount = Column(Numeric(15, 2), nullable=False)
    channel = Column(Enum("cash", "bank_transfer", "pos",
                          name="external_payment_channel"), nullable=False)
    status = Column(String(20), nullable=False, default="completed")
    notes = Column(Text, nullable=True)
    paid_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    recorded_by = Column(UUID, ForeignKey("users.id"), nullable=False)
    # Cloudinary secure_url of the FE-generated receipt PDF (V1 public URL).
    pdf_url = Column(Text, nullable=True)

    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    items = relationship("ExternalPaymentItem", back_populates="payment",
                         cascade="all, delete-orphan")


class ExternalPaymentItem(Base):
    __tablename__ = "external_payment_items"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    external_payment_id = Column(UUID, ForeignKey(
        "external_payments.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    quantity = Column(Integer, nullable=False)
    unit_price = Column(Numeric(15, 2), nullable=False)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())

    payment = relationship("ExternalPayment", back_populates="items")


# ---------------- PUSH DEVICE TOKENS (Expo push notifications) ----------------


class PushDeviceToken(Base):
    """Expo push tokens registered by customer devices; one row per token."""

    __tablename__ = "push_device_tokens"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    user_id = Column(UUID, ForeignKey("users.id"), nullable=False, index=True)
    expo_push_token = Column(String(255), unique=True, nullable=False, index=True)
    platform = Column(String(16), nullable=True)  # ios | android
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(),
                        onupdate=func.current_timestamp())


# ---------------- REFERRAL CAMPAIGNS ----------------
class ReferralCampaign(Base):
    """Admin-configured referral campaign with a fixed reward catalogue.

    ``terms_locked_at`` is set on activation. Once locked, the economic terms
    (required referrals, reward products, delivery policy, device cap) cannot
    change; only descriptive fields and the end date may be extended.
    """

    __tablename__ = "referral_campaigns"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    required_referrals = Column(Integer, nullable=False, default=1)
    start_at = Column(TIMESTAMP, nullable=False)
    end_at = Column(TIMESTAMP, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    ended_at = Column(TIMESTAMP, nullable=True)
    customer_pays_delivery = Column(Boolean, nullable=False, default=False)
    terms_locked_at = Column(TIMESTAMP, nullable=True)
    max_credited_referrals_per_device = Column(Integer, nullable=False, default=1)
    created_by = Column(UUID, ForeignKey("users.id"), nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    products = relationship(
        "ReferralCampaignProduct",
        back_populates="campaign",
        cascade="all, delete-orphan",
        order_by="ReferralCampaignProduct.display_order",
    )
    participations = relationship(
        "ReferralParticipation", back_populates="campaign"
    )


class ReferralCampaignProduct(Base):
    __tablename__ = "referral_campaign_products"
    __table_args__ = (
        UniqueConstraint("campaign_id", "product_id",
                         name="uq_referral_campaign_product"),
    )

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    campaign_id = Column(
        UUID,
        ForeignKey("referral_campaigns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id = Column(
        UUID, ForeignKey("products.id", ondelete="RESTRICT"), nullable=False
    )
    display_order = Column(Integer, nullable=False, default=0)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())

    campaign = relationship("ReferralCampaign", back_populates="products")
    product = relationship("Product")


class ReferralParticipation(Base):
    """A customer's single entry into one campaign."""

    __tablename__ = "referral_participations"
    __table_args__ = (
        UniqueConstraint("campaign_id", "user_id",
                         name="uq_referral_participation_user"),
    )

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    campaign_id = Column(
        UUID,
        ForeignKey("referral_campaigns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(UUID, ForeignKey("users.id", ondelete="CASCADE"),
                     nullable=False, index=True)
    referral_code = Column(String(16), unique=True, nullable=False, index=True)
    status = Column(
        Enum("active", "qualified", "rewarded", "cancelled",
             name="referral_participation_status"),
        nullable=False,
        default="active",
    )
    qualified_at = Column(TIMESTAMP, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    campaign = relationship("ReferralCampaign", back_populates="participations")
    user = relationship("User")
    referrals = relationship(
        "Referral", back_populates="participation", cascade="all, delete-orphan"
    )
    claim = relationship(
        "ReferralRewardClaim", back_populates="participation", uselist=False
    )


class Referral(Base):
    """Attribution of one new user to one participation.

    ``referred_user_id`` is globally unique: a new account can only ever be
    credited to one campaign, even if it later opens another referral link.
    """

    __tablename__ = "referrals"
    __table_args__ = (
        UniqueConstraint("referred_user_id", name="uq_referral_referred_user"),
        CheckConstraint("referrer_user_id <> referred_user_id",
                        name="ck_referral_no_self_referral"),
    )

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    participation_id = Column(
        UUID,
        ForeignKey("referral_participations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    campaign_id = Column(
        UUID, ForeignKey("referral_campaigns.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    referrer_user_id = Column(UUID, ForeignKey("users.id", ondelete="CASCADE"),
                              nullable=False, index=True)
    referred_user_id = Column(UUID, ForeignKey("users.id", ondelete="CASCADE"),
                              nullable=False, index=True)
    code_used = Column(String(16), nullable=False)
    status = Column(
        Enum("pending", "confirmed", "rejected", "expired",
             name="referral_status"),
        nullable=False,
        default="pending",
    )
    device_hash = Column(String(64), nullable=True, index=True)
    signup_ip_hash = Column(String(64), nullable=True)
    rejection_reason = Column(String(120), nullable=True)
    registered_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    confirmed_at = Column(TIMESTAMP, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    participation = relationship("ReferralParticipation", back_populates="referrals")
    campaign = relationship("ReferralCampaign")
    referrer = relationship("User", foreign_keys=[referrer_user_id])
    referred = relationship("User", foreign_keys=[referred_user_id])


class ReferralRewardClaim(Base):
    """One durable reward claim per qualified participation."""

    __tablename__ = "referral_reward_claims"
    __table_args__ = (
        UniqueConstraint("participation_id", name="uq_referral_claim_participation"),
    )

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    participation_id = Column(
        UUID,
        ForeignKey("referral_participations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    campaign_id = Column(
        UUID, ForeignKey("referral_campaigns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status = Column(
        Enum("unlocked", "awarded", "order_created", "fulfilled", "cancelled",
             name="referral_claim_status"),
        nullable=False,
        default="unlocked",
    )
    won_product_id = Column(
        UUID, ForeignKey("products.id", ondelete="RESTRICT"), nullable=True
    )
    # Frozen copy of the wheel at draw time: product ids, names, prices, images
    # and the winning segment. Keeps the animation/result auditable even if the
    # catalogue later changes.
    wheel_snapshot = Column(JSON, nullable=True)
    segment_index = Column(Integer, nullable=True)
    draw_nonce = Column(String(64), nullable=True)
    awarded_at = Column(TIMESTAMP, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())
    updated_at = Column(TIMESTAMP, server_default=func.current_timestamp(
    ), onupdate=func.current_timestamp())

    participation = relationship("ReferralParticipation", back_populates="claim")
    campaign = relationship("ReferralCampaign")
    won_product = relationship("Product")


class ReferralEvent(Base):
    """Append-only lifecycle audit for referral campaigns and rewards."""

    __tablename__ = "referral_events"

    id = Column(UUID, primary_key=True, index=True,
                default=func.gen_random_uuid())
    event = Column(String(64), nullable=False, index=True)
    campaign_id = Column(UUID, ForeignKey("referral_campaigns.id", ondelete="SET NULL"),
                         nullable=True, index=True)
    participation_id = Column(
        UUID, ForeignKey("referral_participations.id", ondelete="SET NULL"),
        nullable=True, index=True
    )
    referral_id = Column(UUID, ForeignKey("referrals.id", ondelete="SET NULL"),
                         nullable=True)
    claim_id = Column(UUID, ForeignKey("referral_reward_claims.id", ondelete="SET NULL"),
                      nullable=True)
    actor_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"),
                           nullable=True)
    details = Column(JSON, nullable=True)
    created_at = Column(TIMESTAMP, server_default=func.current_timestamp())


# ---------------- PLATFORM COMMISSION (phase 8) ----------------
#
# Commission rules and order commission snapshots are append-only financial
# records. A database trigger rejects UPDATE and DELETE on them; the only
# change allowed is a referencing column (listed per table) becoming NULL
# when the row it points at is deleted (e.g. a buyer's account deletion).

IMMUTABLE_ROW_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION lel_immutable_row() RETURNS trigger AS $$
DECLARE
    old_row jsonb;
    new_row jsonb;
    col text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION '% rows are immutable and cannot be deleted', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    old_row := to_jsonb(OLD);
    new_row := to_jsonb(NEW);
    IF TG_NARGS > 0 THEN
        FOREACH col IN ARRAY TG_ARGV LOOP
            IF new_row->>col IS NOT NULL
               AND (new_row->col) IS DISTINCT FROM (old_row->col) THEN
                RAISE EXCEPTION '%.% can only be cleared, not changed', TG_TABLE_NAME, col
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            old_row := old_row - col;
            new_row := new_row - col;
        END LOOP;
    END IF;
    IF old_row IS DISTINCT FROM new_row THEN
        RAISE EXCEPTION '% rows are immutable', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def immutable_trigger_sql(table: str, *clearable_columns: str) -> str:
    args = ", ".join(f"'{c}'" for c in clearable_columns)
    return (
        f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION lel_immutable_row({args});"
    )


class CommissionRule(Base):
    """One version of the platform commission setting.

    Never edited: a change inserts a new row. The rule in force is the newest
    row whose ``effective_from`` has passed (ties broken by ``created_at``).
    """

    __tablename__ = "commission_rules"
    __table_args__ = (
        CheckConstraint(
            "rate_percent >= 0 AND rate_percent <= 100",
            name="ck_commission_rules_rate_range",
        ),
        CheckConstraint(
            "calculation_method IN ('per_product', 'per_order')",
            name="ck_commission_rules_method",
        ),
        CheckConstraint(
            "length(btrim(reason)) > 0", name="ck_commission_rules_reason"
        ),
        Index("ix_commission_rules_effective", "effective_from", "created_at"),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    rate_percent = Column(Numeric(5, 2), nullable=False)
    calculation_method = Column(String(20), nullable=False)
    effective_from = Column(TIMESTAMP(timezone=True), nullable=False)
    reason = Column(Text, nullable=False)
    created_by_user_id = Column(
        UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    created_by = relationship("User")


class OrderCommissionSnapshot(Base):
    """Commission charged on one independent seller's fulfilment group.

    Taken once, when the order becomes fully paid, with the rule in force at
    that moment. Amounts never change afterwards; Phase 9 reversals are ledger
    entries, not edits. ``order_id``/``group_id`` become NULL only if the
    order itself is deleted, so the financial record survives.
    """

    __tablename__ = "order_commission_snapshots"
    __table_args__ = (
        UniqueConstraint("group_id", name="uq_order_commission_snapshot_group"),
        CheckConstraint(
            "calculation_method IN ('per_product', 'per_order')",
            name="ck_order_commission_snapshots_method",
        ),
        CheckConstraint(
            "base_amount >= 0 AND commission_amount >= 0 AND delivery_fee >= 0 "
            "AND commission_amount <= base_amount",
            name="ck_order_commission_snapshots_amounts",
        ),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    order_id = Column(
        UUID, ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True
    )
    group_id = Column(
        UUID,
        ForeignKey("order_fulfillment_groups.id", ondelete="SET NULL"),
        nullable=True,
    )
    seller_id = Column(
        UUID, ForeignKey("store_profiles.id"), nullable=False, index=True
    )
    rule_id = Column(UUID, ForeignKey("commission_rules.id"), nullable=False)
    rate_percent = Column(Numeric(5, 2), nullable=False)
    calculation_method = Column(String(20), nullable=False)
    base_amount = Column(Numeric(15, 2), nullable=False)
    commission_amount = Column(Numeric(15, 2), nullable=False)
    delivery_fee = Column(Numeric(15, 2), nullable=False)
    # What the seller is owed for this group: items - commission + delivery.
    seller_net_amount = Column(Numeric(15, 2), nullable=False)
    currency = Column(String(3), nullable=False, server_default="NGN")
    created_at = Column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    rule = relationship("CommissionRule")
    seller = relationship("StoreProfile")
    lines = relationship(
        "OrderCommissionSnapshotLine",
        back_populates="snapshot",
        order_by="OrderCommissionSnapshotLine.created_at.asc()",
    )


class OrderCommissionSnapshotLine(Base):
    """Per-item commission inside a snapshot, so partial refunds can reverse
    exactly the commission charged on the refunded lines."""

    __tablename__ = "order_commission_snapshot_lines"
    __table_args__ = (
        CheckConstraint(
            "quantity > 0 AND unit_price >= 0 AND line_base >= 0 "
            "AND line_commission >= 0 AND line_commission <= line_base",
            name="ck_order_commission_snapshot_lines_amounts",
        ),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    snapshot_id = Column(
        UUID,
        ForeignKey("order_commission_snapshots.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    order_item_id = Column(
        UUID, ForeignKey("order_items.id", ondelete="SET NULL"), nullable=True
    )
    product_id = Column(UUID, nullable=True)
    quantity = Column(Integer, nullable=False)
    unit_price = Column(Numeric(15, 2), nullable=False)
    line_base = Column(Numeric(15, 2), nullable=False)
    line_commission = Column(Numeric(15, 2), nullable=False)
    created_at = Column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    snapshot = relationship("OrderCommissionSnapshot", back_populates="lines")


def _install_immutability(table, clearable):
    from sqlalchemy import DDL, event

    # DDL text is %-formatted by the driver; double the plpgsql % markers.
    event.listen(
        table, "after_create", DDL(IMMUTABLE_ROW_FUNCTION_SQL.replace("%", "%%"))
    )
    event.listen(
        table, "after_create", DDL(immutable_trigger_sql(table.name, *clearable))
    )


_install_immutability(CommissionRule.__table__, ("created_by_user_id",))
_install_immutability(OrderCommissionSnapshot.__table__, ("order_id", "group_id"))
_install_immutability(OrderCommissionSnapshotLine.__table__, ("order_item_id",))



# ---------------- SELLER LEDGER, SETTLEMENT AND PAYOUTS (phase 9) ----------------
#
# Balances are never stored: they are sums of immutable ledger entries per
# bucket. Moving money between buckets (pending -> available, available ->
# payout_processing, ...) is a pair of entries with the same ``event_key``.

LEDGER_BUCKETS = ("pending", "available", "held", "payout_processing", "paid_out")
LEDGER_ENTRY_TYPES = (
    "sale", "commission", "delivery_fee",
    "refund", "commission_reversal", "delivery_fee_refund",
    "hold", "release", "adjustment",
    "payout", "payout_reversal", "payout_paid",
)


class SellerSettlement(Base):
    """Release state of one independent seller's group of a paid order.

    pending  -> waiting for the customer (or an admin) to confirm receipt
    holding  -> receipt confirmed; money becomes available at ``available_at``
    available-> released to the seller's available balance
    held     -> frozen while a dispute on the order is open
    reversed -> fully refunded/cancelled; nothing left to release
    """

    __tablename__ = "seller_settlements"
    __table_args__ = (
        UniqueConstraint("group_id", name="uq_seller_settlement_group"),
        CheckConstraint(
            "status IN ('pending', 'holding', 'available', 'held', 'reversed')",
            name="ck_seller_settlements_status",
        ),
        CheckConstraint(
            "confirmed_by IS NULL OR confirmed_by IN ('customer', 'admin')",
            name="ck_seller_settlements_confirmed_by",
        ),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False, index=True)
    order_id = Column(UUID, ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True)
    group_id = Column(
        UUID, ForeignKey("order_fulfillment_groups.id", ondelete="SET NULL"), nullable=True
    )
    snapshot_id = Column(UUID, ForeignKey("order_commission_snapshots.id"), nullable=False)
    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    # Where the settlement's remaining money currently sits in the ledger.
    bucket = Column(String(20), nullable=False, default="pending", server_default="pending")
    confirmed_by = Column(String(20), nullable=True)
    confirmed_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    confirmed_at = Column(TIMESTAMP(timezone=True), nullable=True)
    hold_days = Column(Integer, nullable=True)
    available_at = Column(TIMESTAMP(timezone=True), nullable=True, index=True)
    released_at = Column(TIMESTAMP(timezone=True), nullable=True)
    held_reason = Column(Text, nullable=True)
    # Phase 10: while a dispute on this group is open the settlement is held;
    # these remember what to go back to (and the hold time left) afterwards.
    held_from_status = Column(String(20), nullable=True)
    # Phase 12: when the seller's daily "money available" summary covered it.
    release_notified_at = Column(TIMESTAMP(timezone=True), nullable=True)
    hold_remaining_seconds = Column(Integer, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    seller = relationship("StoreProfile")
    snapshot = relationship("OrderCommissionSnapshot")
    group = relationship("OrderFulfillmentGroup")


class SellerPayoutAccount(Base):
    """A seller's bank account for payouts. Never edited after verification;
    a change adds a new row and marks the old one ``replaced``."""

    __tablename__ = "seller_payout_accounts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('verified', 'needs_review', 'rejected', 'replaced')",
            name="ck_seller_payout_accounts_status",
        ),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False, index=True)
    bank_code = Column(String(20), nullable=False)
    bank_name = Column(String(255), nullable=True)
    account_number = Column(String(20), nullable=False)
    account_name = Column(String(255), nullable=False)
    name_matches = Column(Boolean, nullable=False, default=False)
    status = Column(String(20), nullable=False)
    # Payouts to this account are allowed only from this moment (48h after a change).
    payouts_allowed_from = Column(TIMESTAMP(timezone=True), nullable=False)
    review_note = Column(Text, nullable=True)
    reviewed_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())

    seller = relationship("StoreProfile")

    @property
    def account_number_masked(self) -> str:
        number = self.account_number or ""
        return ("*" * max(len(number) - 4, 0)) + number[-4:]


class SellerPayout(Base):
    """A seller's withdrawal request and its transfer."""

    __tablename__ = "seller_payouts"
    __table_args__ = (
        UniqueConstraint("seller_id", "idempotency_key", name="uq_seller_payout_idempotency"),
        UniqueConstraint("reference", name="uq_seller_payout_reference"),
        CheckConstraint(
            "status IN ('requested', 'processing', 'paid', 'failed', 'rejected')",
            name="ck_seller_payouts_status",
        ),
        CheckConstraint(
            "amount > 0 AND fee >= 0 AND net_amount > 0 AND net_amount = amount - fee",
            name="ck_seller_payouts_amounts",
        ),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False, index=True)
    payout_account_id = Column(UUID, ForeignKey("seller_payout_accounts.id"), nullable=False)
    amount = Column(Numeric(15, 2), nullable=False)
    fee = Column(Numeric(15, 2), nullable=False)
    net_amount = Column(Numeric(15, 2), nullable=False)
    currency = Column(String(3), nullable=False, server_default="NGN")
    status = Column(String(20), nullable=False, default="requested", server_default="requested")
    idempotency_key = Column(String(100), nullable=False)
    reference = Column(String(100), nullable=False)
    provider_transfer_id = Column(String(100), nullable=True)
    provider_status = Column(String(50), nullable=True)
    failure_reason = Column(Text, nullable=True)
    approved_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at = Column(TIMESTAMP(timezone=True), nullable=True)
    completed_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    seller = relationship("StoreProfile")
    payout_account = relationship("SellerPayoutAccount")


class OrderGroupRefund(Base):
    """A refund of (part of) one seller group, approved by an admin and sent
    back to the customer through the payment provider."""

    __tablename__ = "order_group_refunds"
    __table_args__ = (
        CheckConstraint(
            "status IN ('requested', 'completed', 'failed', 'rejected')",
            name="ck_order_group_refunds_status",
        ),
        CheckConstraint("amount > 0", name="ck_order_group_refunds_amount"),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    order_id = Column(UUID, ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True)
    group_id = Column(
        UUID, ForeignKey("order_fulfillment_groups.id", ondelete="SET NULL"), nullable=True, index=True
    )
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False, index=True)
    amount = Column(Numeric(15, 2), nullable=False)
    items_amount = Column(Numeric(15, 2), nullable=False)
    delivery_fee_amount = Column(Numeric(15, 2), nullable=False)
    # [{"order_item_id": ..., "quantity": n}] — the refunded lines.
    lines = Column(JSON, nullable=False)
    reason = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="requested", server_default="requested")
    requested_by_role = Column(String(20), nullable=False)
    requested_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at = Column(TIMESTAMP(timezone=True), nullable=True)
    provider_data = Column(JSON, nullable=True)
    failure_reason = Column(Text, nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())

    seller = relationship("StoreProfile")


class SellerLedgerEntry(Base):
    """Immutable record of one money movement for a seller."""

    __tablename__ = "seller_ledger_entries"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_seller_ledger_idempotency"),
        CheckConstraint(
            "bucket IN ('pending', 'available', 'held', 'payout_processing', 'paid_out')",
            name="ck_seller_ledger_bucket",
        ),
        CheckConstraint(
            "entry_type IN ('sale', 'commission', 'delivery_fee', 'refund', "
            "'commission_reversal', 'delivery_fee_refund', 'hold', 'release', "
            "'adjustment', 'payout', 'payout_reversal', 'payout_paid')",
            name="ck_seller_ledger_entry_type",
        ),
        CheckConstraint("amount <> 0", name="ck_seller_ledger_nonzero"),
        Index("ix_seller_ledger_seller_created", "seller_id", "created_at"),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False)
    entry_type = Column(String(30), nullable=False)
    bucket = Column(String(20), nullable=False)
    amount = Column(Numeric(15, 2), nullable=False)  # signed
    currency = Column(String(3), nullable=False, server_default="NGN")
    description = Column(Text, nullable=False)
    idempotency_key = Column(String(200), nullable=False)
    # Entries that belong together (e.g. both legs of a release) share this.
    event_key = Column(String(200), nullable=False, index=True)
    settlement_id = Column(UUID, ForeignKey("seller_settlements.id"), nullable=True, index=True)
    order_id = Column(UUID, ForeignKey("orders.id", ondelete="SET NULL"), nullable=True, index=True)
    group_id = Column(
        UUID, ForeignKey("order_fulfillment_groups.id", ondelete="SET NULL"), nullable=True
    )
    payout_id = Column(UUID, ForeignKey("seller_payouts.id"), nullable=True, index=True)
    refund_id = Column(UUID, ForeignKey("order_group_refunds.id"), nullable=True)
    created_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())


_install_immutability(
    SellerLedgerEntry.__table__, ("order_id", "group_id", "created_by_user_id")
)


# ---------------- PHASE 10: DISPUTE CASE FILES AND CUSTOMER REPORTS ----------------

DISPUTE_REASONS = ("not_received", "damaged", "wrong_item", "missing_items", "not_as_described", "other")
REPORT_REASONS = ("counterfeit", "prohibited", "misleading", "scam", "offensive", "other")


class DisputeMessage(Base):
    """One entry on a dispute's case file: a message from a party, an
    admin note (``internal`` = admins only) or a system timeline event."""

    __tablename__ = "dispute_messages"
    __table_args__ = (
        CheckConstraint(
            "author_role IN ('customer', 'seller', 'admin', 'system')", name="ck_dispute_messages_role"
        ),
        CheckConstraint("kind IN ('message', 'event')", name="ck_dispute_messages_kind"),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    dispute_id = Column(UUID, ForeignKey("disputes.id", ondelete="CASCADE"), nullable=False, index=True)
    author_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    author_role = Column(String(20), nullable=False)
    kind = Column(String(20), nullable=False, default="message", server_default="message")
    body = Column(Text, nullable=False)
    internal = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())


class CustomerReport(Base):
    """A customer's report of a product or seller for admin review."""

    __tablename__ = "customer_reports"
    __table_args__ = (
        CheckConstraint("target_type IN ('product', 'seller')", name="ck_customer_reports_target"),
        CheckConstraint(
            "status IN ('open', 'dismissed', 'action_taken')", name="ck_customer_reports_status"
        ),
        CheckConstraint(
            "(target_type = 'product' AND product_id IS NOT NULL) OR target_type = 'seller'",
            name="ck_customer_reports_product",
        ),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    reporter_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    target_type = Column(String(20), nullable=False)
    product_id = Column(UUID, ForeignKey("products.id", ondelete="SET NULL"), nullable=True, index=True)
    seller_id = Column(UUID, ForeignKey("store_profiles.id"), nullable=False, index=True)
    reason_code = Column(String(30), nullable=False)
    details = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="open", server_default="open")
    admin_note = Column(Text, nullable=True)
    resolved_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    resolved_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())


# One open report per customer per product / seller (product_id is NULL for
# seller reports, so it is compared through COALESCE).
Index(
    "uq_customer_report_open",
    CustomerReport.reporter_user_id,
    CustomerReport.target_type,
    CustomerReport.seller_id,
    func.coalesce(CustomerReport.product_id, text("'00000000-0000-0000-0000-000000000000'::uuid")),
    unique=True,
    postgresql_where=text("status = 'open'"),
)


class CaseEvidence(Base):
    """A private file attached to a dispute or a customer report.

    Stored outside any static mount; streamed only after an access check.
    """

    __tablename__ = "case_evidence"
    __table_args__ = (
        CheckConstraint(
            "(dispute_id IS NOT NULL) <> (report_id IS NOT NULL)", name="ck_case_evidence_one_case"
        ),
        CheckConstraint(
            "uploader_role IN ('customer', 'seller', 'admin')", name="ck_case_evidence_role"
        ),
    )

    id = Column(UUID, primary_key=True, default=func.gen_random_uuid())
    dispute_id = Column(UUID, ForeignKey("disputes.id", ondelete="CASCADE"), nullable=True, index=True)
    report_id = Column(UUID, ForeignKey("customer_reports.id", ondelete="CASCADE"), nullable=True, index=True)
    uploaded_by_user_id = Column(UUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    uploader_role = Column(String(20), nullable=False)
    storage_key = Column(String(255), nullable=False)
    content_type = Column(String(100), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    original_filename = Column(String(255), nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
