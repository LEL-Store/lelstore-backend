"""Encrypt seller KYC ID numbers at rest.

Widens `store_profiles.id_number` from VARCHAR(100) to TEXT so Fernet
ciphertext fits, and encrypts every existing non-empty value with the
configured PII_ENCRYPTION_KEY.

Revision ID: e9n1c2r3y4p5
Revises: p13s6l1f2c3y4
Create Date: 2027-01-02
"""

from alembic import op
import sqlalchemy as sa

from core.pii_crypto import decrypt_pii, encrypt_pii, is_encrypted_pii


revision = "e9n1c2r3y4p5"
down_revision = "p13s6l1f2c3y4"
branch_labels = None
depends_on = None


def _transform_existing(transform) -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, id_number FROM store_profiles "
            "WHERE id_number IS NOT NULL"
        )
    ).fetchall()
    for row_id, value in rows:
        new_value = transform(value)
        conn.execute(
            sa.text(
                "UPDATE store_profiles SET id_number = :value WHERE id = :row_id"
            ),
            {"value": new_value, "row_id": row_id},
        )


def upgrade() -> None:
    op.alter_column(
        "store_profiles",
        "id_number",
        existing_type=sa.String(length=100),
        type_=sa.Text(),
        existing_nullable=True,
    )

    def encrypt_value(value: str):
        if value is None:
            return None
        if value == "":
            return None
        if is_encrypted_pii(value):
            return value
        return encrypt_pii(value)

    _transform_existing(encrypt_value)


def downgrade() -> None:
    def decrypt_value(value: str):
        if value is None:
            return None
        if is_encrypted_pii(value):
            return decrypt_pii(value)
        return value

    _transform_existing(decrypt_value)
    op.alter_column(
        "store_profiles",
        "id_number",
        existing_type=sa.Text(),
        type_=sa.String(length=100),
        existing_nullable=True,
    )
