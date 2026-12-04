"""phase 1: seller identity

Adds the identity layer for independent sellers on top of the single-vendor
schema:

  1. Adds 'seller' to the `user_roles` enum.
  2. Recreates the `seller_type`, `seller_account_status` and
     `seller_kyc_status` enums (they were dropped in 4b06b54684d0).
  3. Extends `store_profiles` into a per-seller account while keeping the
     single LEL Store row as `is_main_store = true`.
  4. Enforces exactly one main store and one seller account per user.

The main store row has no `user_id`; every independent seller row must have a
user, type, account status and KYC status. That invariant is enforced with a
check constraint, not just application code.

Downgrade is intentionally guarded: it refuses to run while seller accounts
exist, so a rollback can never silently delete seller data.

Revision ID: c8d9e0f1a2b3
Revises: b7c1d2e3f4a5
Create Date: 2026-12-04
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "c8d9e0f1a2b3"
down_revision = "b7c1d2e3f4a5"
branch_labels = None
depends_on = None


SELLER_TYPE = postgresql.ENUM(
    "retailer", "car_dealer", "real_agent",
    name="seller_type",
    create_type=False,
)
SELLER_ACCOUNT_STATUS = postgresql.ENUM(
    "pending", "active", "suspended", "banned", "rejected",
    name="seller_account_status",
    create_type=False,
)
SELLER_KYC_STATUS = postgresql.ENUM(
    "not_submitted", "pending", "approved", "rejected",
    name="seller_kyc_status",
    create_type=False,
)


def upgrade() -> None:
    bind = op.get_bind()

    # The single-vendor schema should hold exactly one store row. Refuse to
    # guess if that is not true rather than failing later on the check
    # constraint with a cryptic message.
    store_count = bind.execute(sa.text("SELECT count(*) FROM store_profiles")).scalar()
    if store_count and store_count > 1:
        raise RuntimeError(
            "Phase 1 expects exactly one store_profiles row (the main store) "
            f"but found {store_count}. Resolve this before migrating."
        )

    # 1. Allow the seller role. ADD VALUE cannot be used in the same
    # transaction that later references it, so commit this first.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE user_roles ADD VALUE IF NOT EXISTS 'seller'")

    # 2. Enums dropped during the single-vendor conversion.
    SELLER_TYPE.create(bind, checkfirst=True)
    SELLER_ACCOUNT_STATUS.create(bind, checkfirst=True)
    SELLER_KYC_STATUS.create(bind, checkfirst=True)

    # 3. Seller columns on the existing store account table.
    op.add_column(
        "store_profiles",
        sa.Column("user_id", sa.UUID(), nullable=True),
    )
    op.add_column(
        "store_profiles",
        sa.Column("seller_type", SELLER_TYPE, nullable=True),
    )
    op.add_column(
        "store_profiles",
        sa.Column("account_status", SELLER_ACCOUNT_STATUS, nullable=True),
    )
    op.add_column(
        "store_profiles",
        sa.Column("kyc_status", SELLER_KYC_STATUS, nullable=True),
    )
    op.add_column(
        "store_profiles",
        sa.Column(
            "is_main_store",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "store_profiles",
        sa.Column("approved_by", sa.UUID(), nullable=True),
    )
    op.add_column(
        "store_profiles",
        sa.Column("approved_at", sa.TIMESTAMP(), nullable=True),
    )
    op.add_column(
        "store_profiles",
        sa.Column("status_reason", sa.Text(), nullable=True),
    )

    op.create_foreign_key(
        "fk_store_profiles_user_id_users",
        "store_profiles",
        "users",
        ["user_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_store_profiles_approved_by_users",
        "store_profiles",
        "users",
        ["approved_by"],
        ["id"],
        ondelete="SET NULL",
    )

    # 4. Backfill the existing single store row, then lock the invariant in.
    op.execute(
        """
        UPDATE store_profiles
        SET is_main_store = TRUE
        WHERE id = (
            SELECT id FROM store_profiles
            ORDER BY created_at ASC NULLS LAST, id ASC
            LIMIT 1
        )
        """
    )

    op.create_check_constraint(
        "ck_store_profiles_seller_shape",
        "store_profiles",
        "(is_main_store IS TRUE AND user_id IS NULL) OR "
        "(is_main_store IS FALSE AND user_id IS NOT NULL "
        "AND seller_type IS NOT NULL AND account_status IS NOT NULL "
        "AND kyc_status IS NOT NULL)",
    )
    op.create_index(
        "uq_store_profiles_user_id",
        "store_profiles",
        ["user_id"],
        unique=True,
    )
    op.create_index(
        "uq_store_profiles_main_store",
        "store_profiles",
        ["is_main_store"],
        unique=True,
        postgresql_where=sa.text("is_main_store IS TRUE"),
    )
    op.create_index(
        "ix_store_profiles_account_status",
        "store_profiles",
        ["account_status"],
    )


def downgrade() -> None:
    bind = op.get_bind()

    seller_users = bind.execute(
        sa.text("SELECT count(*) FROM users WHERE role = 'seller'")
    ).scalar()
    seller_profiles = bind.execute(
        sa.text("SELECT count(*) FROM store_profiles WHERE is_main_store = FALSE")
    ).scalar()
    if seller_users or seller_profiles:
        raise RuntimeError(
            "Refusing to downgrade phase 1 while seller accounts exist "
            f"(users={seller_users}, store_profiles={seller_profiles}). "
            "Remove or migrate seller accounts first."
        )

    op.drop_index("ix_store_profiles_account_status", table_name="store_profiles")
    op.drop_index("uq_store_profiles_main_store", table_name="store_profiles")
    op.drop_index("uq_store_profiles_user_id", table_name="store_profiles")
    op.drop_constraint(
        "ck_store_profiles_seller_shape", "store_profiles", type_="check"
    )
    op.drop_constraint(
        "fk_store_profiles_approved_by_users", "store_profiles", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_store_profiles_user_id_users", "store_profiles", type_="foreignkey"
    )

    op.drop_column("store_profiles", "status_reason")
    op.drop_column("store_profiles", "approved_at")
    op.drop_column("store_profiles", "approved_by")
    op.drop_column("store_profiles", "is_main_store")
    op.drop_column("store_profiles", "kyc_status")
    op.drop_column("store_profiles", "account_status")
    op.drop_column("store_profiles", "seller_type")
    op.drop_column("store_profiles", "user_id")

    op.execute("DROP TYPE IF EXISTS seller_kyc_status")
    op.execute("DROP TYPE IF EXISTS seller_account_status")
    op.execute("DROP TYPE IF EXISTS seller_type")

    # Rebuild user_roles without 'seller'. Safe because the guard above
    # refused to proceed while any seller user still exists.
    op.execute("ALTER TYPE user_roles RENAME TO user_roles_old")
    op.execute("CREATE TYPE user_roles AS ENUM ('customer', 'admin')")
    op.execute(
        "ALTER TABLE users ALTER COLUMN role TYPE user_roles "
        "USING role::text::user_roles"
    )
    op.execute("DROP TYPE user_roles_old")
