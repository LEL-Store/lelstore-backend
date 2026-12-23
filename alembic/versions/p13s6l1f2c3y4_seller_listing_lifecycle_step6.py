"""phase 13 (Step 6): seller listing lifecycle, attributes, KYC identity,
delivery estimates, product views and lifetime totals

Additive only: existing listing `status` columns and storefront filters stay
untouched. New columns:

- store_profiles: identity details + uploaded identity document metadata.
- seller_delivery_states: estimated_days_min / estimated_days_max.
- products: lifecycle_status/lifecycle_reason, brand/condition/colour/
  size_variant/warranty/key_attributes, views_count.
- cars, properties: lifecycle_status/lifecycle_reason.

Existing rows default to `published`; legacy hidden rows are backfilled to
`paused` to match their old storefront status.

Revision ID: p13s6l1f2c3y4
Revises: p12n0t1f2y3s
Create Date: 2026-12-23
"""

from alembic import op
import sqlalchemy as sa


revision = "p13s6l1f2c3y4"
down_revision = "p12n0t1f2y3s"
branch_labels = None
depends_on = None

IDENTITY_COLUMNS = [
    ("full_legal_name", sa.String(255)),
    ("date_of_birth", sa.Date()),
    ("id_type", sa.String(50)),
    ("id_number", sa.String(100)),
    ("identity_document_storage_key", sa.String(512)),
    ("identity_document_filename", sa.String(255)),
    ("identity_document_content_type", sa.String(100)),
    ("identity_document_size_bytes", sa.Integer()),
    ("identity_document_uploaded_at", sa.TIMESTAMP()),
]

PRODUCT_ATTRIBUTE_COLUMNS = [
    ("brand", sa.String(120)),
    ("condition", sa.String(50)),
    ("colour", sa.String(80)),
    ("size_variant", sa.String(120)),
    ("warranty", sa.String(120)),
]


def upgrade() -> None:
    # KYC identity fields on the seller profile.
    for name, column_type in IDENTITY_COLUMNS:
        op.add_column("store_profiles", sa.Column(name, column_type, nullable=True))

    # Estimated delivery window per configured state.
    op.add_column(
        "seller_delivery_states",
        sa.Column("estimated_days_min", sa.Integer(), nullable=True),
    )
    op.add_column(
        "seller_delivery_states",
        sa.Column("estimated_days_max", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "ck_seller_delivery_days_range",
        "seller_delivery_states",
        "estimated_days_min IS NULL OR estimated_days_max IS NULL "
        "OR estimated_days_max >= estimated_days_min",
    )

    # Listing lifecycle (all listing families).
    for table in ("products", "cars", "properties"):
        op.add_column(
            table,
            sa.Column(
                "lifecycle_status",
                sa.String(20),
                nullable=False,
                server_default="published",
            ),
        )
        op.add_column(table, sa.Column("lifecycle_reason", sa.Text(), nullable=True))

    # Product attributes and public detail views.
    for name, column_type in PRODUCT_ATTRIBUTE_COLUMNS:
        op.add_column("products", sa.Column(name, column_type, nullable=True))
    op.add_column("products", sa.Column("key_attributes", sa.JSON(), nullable=True))
    op.add_column(
        "products",
        sa.Column(
            "views_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )

    # Backfill legacy hidden listings without touching their `status` values.
    # Cast to text so enum values added in earlier migrations can be compared
    # safely inside this same transaction on a fresh upgrade.
    op.execute(
        "UPDATE products SET lifecycle_status = 'paused' "
        "WHERE status::text = 'inactive'"
    )
    op.execute(
        "UPDATE cars SET lifecycle_status = 'paused' "
        "WHERE status::text = 'out_of_stock'"
    )
    op.execute(
        "UPDATE properties SET lifecycle_status = 'paused' "
        "WHERE status::text = 'disabled'"
    )


def downgrade() -> None:
    op.drop_column("products", "views_count")
    op.drop_column("products", "key_attributes")
    for name, _ in reversed(PRODUCT_ATTRIBUTE_COLUMNS):
        op.drop_column("products", name)

    for table in ("products", "cars", "properties"):
        op.drop_column(table, "lifecycle_reason")
        op.drop_column(table, "lifecycle_status")

    op.drop_constraint(
        "ck_seller_delivery_days_range", "seller_delivery_states", type_="check"
    )
    op.drop_column("seller_delivery_states", "estimated_days_max")
    op.drop_column("seller_delivery_states", "estimated_days_min")

    for name, _ in reversed(IDENTITY_COLUMNS):
        op.drop_column("store_profiles", name)
