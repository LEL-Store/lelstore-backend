"""phase 5: seller delivery configuration

Creates `seller_delivery_states`, the per-seller coverage and pricing table.
It is independent of the main store's `delivery_states`; nothing here changes
the existing admin base price, state overrides, fallback or free delivery.

Downgrade drops the table. Coverage can be re-entered by sellers, so there is
no financial or audit data to preserve.

Revision ID: c7e4b2a9d1f6
Revises: e0f1a2b3c4d5
Create Date: 2026-12-05
"""

from alembic import op
import sqlalchemy as sa


revision = "c7e4b2a9d1f6"
down_revision = "e0f1a2b3c4d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "seller_delivery_states",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("seller_id", sa.UUID(), nullable=False),
        sa.Column("state_name", sa.String(100), nullable=False),
        sa.Column("delivery_price", sa.Numeric(15, 2), nullable=True),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.ForeignKeyConstraint(
            ["seller_id"],
            ["store_profiles.id"],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "seller_id", "state_name", name="uq_seller_delivery_state"
        ),
        sa.CheckConstraint(
            "is_active IS FALSE OR delivery_price IS NOT NULL",
            name="ck_seller_delivery_active_price",
        ),
        sa.CheckConstraint(
            "delivery_price IS NULL OR delivery_price >= 0",
            name="ck_seller_delivery_price_non_negative",
        ),
    )
    op.create_index(
        "ix_seller_delivery_states_seller_id",
        "seller_delivery_states",
        ["seller_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_seller_delivery_states_seller_id",
        table_name="seller_delivery_states",
    )
    op.drop_table("seller_delivery_states")
