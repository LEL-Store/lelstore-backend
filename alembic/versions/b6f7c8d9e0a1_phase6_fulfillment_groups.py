"""phase 6: mixed-cart checkout and fulfilment groups

Creates `order_fulfillment_groups` and links order items to a group. Each
group snapshots one seller's items subtotal, delivery fee, delivery policy and
destination at checkout, so a later price change never rewrites a placed order.

Existing orders are untouched: `order_items.fulfillment_group_id` is nullable
and legacy rows simply have no group.

Revision ID: b6f7c8d9e0a1
Revises: c7e4b2a9d1f6
Create Date: 2026-12-06
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "b6f7c8d9e0a1"
down_revision = "c7e4b2a9d1f6"
branch_labels = None
depends_on = None


item_status_enum = postgresql.ENUM(
    "pending",
    "processing",
    "paid",
    "shipped",
    "delivered",
    "cancelled",
    name="order_item_status",
    create_type=False,
)


def upgrade() -> None:
    op.create_table(
        "order_fulfillment_groups",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("order_id", sa.UUID(), nullable=False),
        sa.Column("seller_id", sa.UUID(), nullable=False),
        sa.Column(
            "subtotal",
            sa.Numeric(15, 2),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "delivery_fee",
            sa.Numeric(15, 2),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "delivery_policy",
            sa.String(20),
            nullable=False,
            server_default=sa.text("'main_store'"),
        ),
        sa.Column("delivery_state", sa.String(100), nullable=True),
        sa.Column(
            "status",
            item_status_enum,
            nullable=False,
            server_default=sa.text("'pending'"),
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
            ["order_id"], ["orders.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["seller_id"], ["store_profiles.id"]),
        sa.UniqueConstraint(
            "order_id",
            "seller_id",
            name="uq_order_fulfillment_group_seller",
        ),
        sa.CheckConstraint(
            "delivery_policy IN ('main_store', 'seller', 'pickup')",
            name="ck_fulfillment_group_delivery_policy",
        ),
        sa.CheckConstraint(
            "subtotal >= 0 AND delivery_fee >= 0",
            name="ck_fulfillment_group_non_negative_amounts",
        ),
    )
    op.create_index(
        "ix_order_fulfillment_groups_order_id",
        "order_fulfillment_groups",
        ["order_id"],
    )
    op.create_index(
        "ix_order_fulfillment_groups_seller_id",
        "order_fulfillment_groups",
        ["seller_id"],
    )

    op.add_column(
        "order_items",
        sa.Column("fulfillment_group_id", sa.UUID(), nullable=True),
    )
    op.create_foreign_key(
        "fk_order_items_fulfillment_group_id",
        "order_items",
        "order_fulfillment_groups",
        ["fulfillment_group_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_order_items_fulfillment_group_id",
        "order_items",
        ["fulfillment_group_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_order_items_fulfillment_group_id", table_name="order_items"
    )
    op.drop_constraint(
        "fk_order_items_fulfillment_group_id",
        "order_items",
        type_="foreignkey",
    )
    op.drop_column("order_items", "fulfillment_group_id")

    op.drop_index(
        "ix_order_fulfillment_groups_seller_id",
        table_name="order_fulfillment_groups",
    )
    op.drop_index(
        "ix_order_fulfillment_groups_order_id",
        table_name="order_fulfillment_groups",
    )
    op.drop_table("order_fulfillment_groups")
