"""phase 4: allow admins to disable a property listing

Adds a `disabled` state to `property_status` so a property can be hidden from
the storefront without deleting agreements, inspections or payment history.
Disabling is implemented in `routers/admin_listings.py`.

Revision ID: e0f1a2b3c4d5
Revises: d9e0f1a2b3c4
Create Date: 2026-12-05
"""

from alembic import op

revision = "e0f1a2b3c4d5"
down_revision = "d9e0f1a2b3c4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Postgres cannot remove a value from an enum, so this is additive only.
    op.execute("ALTER TYPE property_status ADD VALUE IF NOT EXISTS 'disabled'")


def downgrade() -> None:
    # Enum values cannot be dropped safely; the extra value is harmless.
    pass
