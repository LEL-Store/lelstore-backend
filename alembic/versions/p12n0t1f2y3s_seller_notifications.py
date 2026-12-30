"""phase 12: seller notification preferences and alert tracking

- notification_preferences: listing_updates / dispute_updates per channel.
- products.stock_alert_level: last low/out-of-stock alert sent.
- seller_settlements.release_notified_at: daily "money available" summary.

Revision ID: p12n0t1f2y3s
Revises: p10d1s2p3u4t
Create Date: 2026-12-19
"""

from alembic import op
import sqlalchemy as sa


revision = "p12n0t1f2y3s"
down_revision = "p10d1s2p3u4t"
branch_labels = None
depends_on = None

PREF_COLUMNS = [
    f"{channel}_{group}"
    for group in ("listing_updates", "dispute_updates")
    for channel in ("email", "push", "in_app")
]


def upgrade() -> None:
    for name in PREF_COLUMNS:
        op.add_column(
            "notification_preferences",
            sa.Column(name, sa.Boolean(), nullable=False, server_default="true"),
        )
    op.add_column("products", sa.Column("stock_alert_level", sa.String(10), nullable=True))
    op.add_column(
        "seller_settlements",
        sa.Column("release_notified_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("seller_settlements", "release_notified_at")
    op.drop_column("products", "stock_alert_level")
    for name in reversed(PREF_COLUMNS):
        op.drop_column("notification_preferences", name)
