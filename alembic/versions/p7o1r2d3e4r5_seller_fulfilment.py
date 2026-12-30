"""phase 7: seller fulfilment metadata and status timeline

Sellers now move their own fulfilment group through paid → processing →
shipped → delivered, or cancel it with a reason. This adds optional carrier,
tracking and cancellation fields to `order_fulfillment_groups`, plus a durable
per-group event timeline so status timestamps never depend on a single mutable
`updated_at` column.

Revision ID: p7o1r2d3e4r5
Revises: f4a5b6c7d8e9
Create Date: 2026-12-12
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "p7o1r2d3e4r5"
down_revision = "f4a5b6c7d8e9"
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
    op.add_column(
        "order_fulfillment_groups",
        sa.Column("carrier", sa.String(100), nullable=True),
    )
    op.add_column(
        "order_fulfillment_groups",
        sa.Column("tracking_number", sa.String(255), nullable=True),
    )
    op.add_column(
        "order_fulfillment_groups",
        sa.Column("cancellation_reason", sa.Text(), nullable=True),
    )

    op.create_table(
        "order_fulfillment_group_events",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("group_id", sa.UUID(), nullable=False),
        sa.Column("status", item_status_enum, nullable=False),
        sa.Column("actor_user_id", sa.UUID(), nullable=True),
        sa.Column("actor_role", sa.String(20), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.ForeignKeyConstraint(
            ["group_id"],
            ["order_fulfillment_groups.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["users.id"], ondelete="SET NULL"
        ),
    )
    op.create_index(
        "ix_order_fulfillment_group_events_group_id",
        "order_fulfillment_group_events",
        ["group_id"],
    )

    # Give every pre-existing group a starting timeline entry so the detail
    # view is never blank for orders placed before phase 7.
    op.execute(
        """
        INSERT INTO order_fulfillment_group_events
            (group_id, status, actor_role, note)
        SELECT id, status, 'system', 'Existing fulfilment group'
        FROM order_fulfillment_groups
        """
    )


def downgrade() -> None:
    op.drop_index(
        "ix_order_fulfillment_group_events_group_id",
        table_name="order_fulfillment_group_events",
    )
    op.drop_table("order_fulfillment_group_events")
    op.drop_column("order_fulfillment_groups", "cancellation_reason")
    op.drop_column("order_fulfillment_groups", "tracking_number")
    op.drop_column("order_fulfillment_groups", "carrier")
