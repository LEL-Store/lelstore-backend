"""seller onboarding: contact details and store location

Adds the compulsory onboarding fields to `store_profiles`. Sellers provide a
contact email, contact phone and a store location (state, city/LGA and street
address) after signup and before KYC submission, approval, or publishing.

The state is a foreign key to the existing `delivery_states` table. Existing
sellers and the main-store row keep null values, so they remain readable but
must complete onboarding before their next publishing or delivery write.

Revision ID: f4a5b6c7d8e9
Revises: a9c1e2f3b4d5
Create Date: 2026-12-08
"""

from alembic import op
import sqlalchemy as sa


revision = "f4a5b6c7d8e9"
down_revision = "a9c1e2f3b4d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "store_profiles", sa.Column("store_state_id", sa.UUID(), nullable=True)
    )
    op.add_column(
        "store_profiles", sa.Column("store_city", sa.String(100), nullable=True)
    )
    op.add_column(
        "store_profiles", sa.Column("store_address", sa.Text(), nullable=True)
    )
    op.add_column(
        "store_profiles",
        sa.Column("onboarding_completed_at", sa.TIMESTAMP(), nullable=True),
    )
    op.create_foreign_key(
        "fk_store_profiles_store_state",
        "store_profiles",
        "delivery_states",
        ["store_state_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_store_profiles_store_state_id",
        "store_profiles",
        ["store_state_id"],
    )
    op.create_check_constraint(
        "ck_store_profiles_onboarding_complete",
        "store_profiles",
        "onboarding_completed_at IS NULL OR ("
        "contact_email IS NOT NULL AND btrim(contact_email) <> '' AND "
        "contact_phone IS NOT NULL AND btrim(contact_phone) <> '' AND "
        "store_state_id IS NOT NULL AND "
        "store_city IS NOT NULL AND btrim(store_city) <> '' AND "
        "store_address IS NOT NULL AND btrim(store_address) <> ''"
        ")",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_store_profiles_onboarding_complete",
        "store_profiles",
        type_="check",
    )
    op.drop_index(
        "ix_store_profiles_store_state_id",
        table_name="store_profiles",
    )
    op.drop_constraint(
        "fk_store_profiles_store_state",
        "store_profiles",
        type_="foreignkey",
    )
    op.drop_column("store_profiles", "onboarding_completed_at")
    op.drop_column("store_profiles", "store_address")
    op.drop_column("store_profiles", "store_city")
    op.drop_column("store_profiles", "store_state_id")
