"""align the seller KYC enum with the deployed schema

The deployed `seller_kyc_status` type only has `pending`, `approved` and
`rejected`. The phase 1 migration can still create a fourth `not_submitted`
label when it runs on a database where the type does not already exist, so the
same migration history produces two different schemas.

This migration normalises both cases to the deployed contract:

  * any legacy `not_submitted` value becomes `pending` (the account has not
    been reviewed yet; `application_submitted_at` records whether it was sent)
  * the enum is recreated with exactly the three deployed labels

Downgrade restores the four-label enum for older code, but does not invent
`not_submitted` rows.

Revision ID: a9c1e2f3b4d5
Revises: b6f7c8d9e0a1
Create Date: 2026-12-06
"""

from alembic import op
import sqlalchemy as sa


revision = "a9c1e2f3b4d5"
down_revision = "b6f7c8d9e0a1"
branch_labels = None
depends_on = None


TYPE_NAME = "seller_kyc_status"
ARCHIVE_NAME = "seller_kyc_status_old"
ARRAY_NAME = f"_{TYPE_NAME}"
ARRAY_ARCHIVE_NAME = f"_{ARCHIVE_NAME}"


def _has_label(bind, label: str) -> bool:
    return bind.execute(
        sa.text(
            """
            SELECT 1
            FROM pg_enum e
            JOIN pg_type t ON t.oid = e.enumtypid
            WHERE t.typname = :type_name AND e.enumlabel = :label
            """
        ),
        {"type_name": TYPE_NAME, "label": label},
    ).scalar() is not None


def _has_type(bind, name: str) -> bool:
    return bind.execute(
        sa.text("SELECT 1 FROM pg_type WHERE typname = :name"),
        {"name": name},
    ).scalar() is not None


def _recreate_enum(labels: str) -> None:
    # Renaming an enum does not rename its auto-generated array type, so both
    # names must be moved before the new type can be created.
    op.execute(f"ALTER TYPE {TYPE_NAME} RENAME TO {ARCHIVE_NAME}")
    if _has_type(op.get_bind(), ARRAY_NAME):
        op.execute(
            f"ALTER TYPE {ARRAY_NAME} RENAME TO {ARRAY_ARCHIVE_NAME}"
        )

    op.execute(f"CREATE TYPE {TYPE_NAME} AS ENUM ({labels})")
    op.execute(
        f"ALTER TABLE store_profiles "
        f"ALTER COLUMN kyc_status TYPE {TYPE_NAME} "
        f"USING kyc_status::text::{TYPE_NAME}"
    )

    # Dropping the base type also drops its auto-generated array type.
    op.execute(f"DROP TYPE {ARCHIVE_NAME}")


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_label(bind, "not_submitted"):
        return

    op.execute(
        "UPDATE store_profiles SET kyc_status = 'pending' "
        "WHERE kyc_status = 'not_submitted'"
    )
    _recreate_enum("'pending', 'approved', 'rejected'")


def downgrade() -> None:
    bind = op.get_bind()
    if _has_label(bind, "not_submitted"):
        return

    _recreate_enum("'not_submitted', 'pending', 'approved', 'rejected'")
