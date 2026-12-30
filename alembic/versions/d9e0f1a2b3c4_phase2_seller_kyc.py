"""phase 2: admin-configured seller KYC

Adds the KYC requirement catalog (mirroring financing document requirements),
private document records, seller status history, and the application
submission timestamp.

Document bytes are stored outside the database by `core/kyc_storage.py`; this
migration only creates the metadata tables. Downgrade refuses while any KYC
document or status history exists so audit/evidence cannot be dropped
silently.

Revision ID: d9e0f1a2b3c4
Revises: c8d9e0f1a2b3
Create Date: 2026-12-04
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "d9e0f1a2b3c4"
down_revision = "c8d9e0f1a2b3"
branch_labels = None
depends_on = None


SELLER_TYPE = postgresql.ENUM(
    "retailer", "car_dealer", "real_agent",
    name="seller_type",
    create_type=False,
)
KYC_DOCUMENT_STATUS = postgresql.ENUM(
    "pending", "approved", "rejected",
    name="kyc_document_status",
    create_type=False,
)


def upgrade() -> None:
    bind = op.get_bind()

    KYC_DOCUMENT_STATUS.create(bind, checkfirst=True)

    op.add_column(
        "store_profiles",
        sa.Column("application_submitted_at", sa.TIMESTAMP(), nullable=True),
    )

    op.create_table(
        "seller_kyc_requirements",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("seller_type", SELLER_TYPE, nullable=True),
        sa.Column(
            "is_required", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "display_order", sa.Integer(), nullable=False, server_default=sa.text("0")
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
    )
    op.create_index(
        "ix_seller_kyc_requirements_seller_type",
        "seller_kyc_requirements",
        ["seller_type"],
    )

    op.create_table(
        "seller_kyc_documents",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("seller_id", sa.UUID(), nullable=False),
        sa.Column("requirement_id", sa.UUID(), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False, unique=True),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            KYC_DOCUMENT_STATUS,
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column("review_notes", sa.Text(), nullable=True),
        sa.Column(
            "uploaded_at",
            sa.TIMESTAMP(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("reviewed_at", sa.TIMESTAMP(), nullable=True),
        sa.Column("reviewed_by", sa.UUID(), nullable=True),
        sa.ForeignKeyConstraint(
            ["seller_id"],
            ["store_profiles.id"],
            name="fk_seller_kyc_documents_seller_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["requirement_id"],
            ["seller_kyc_requirements.id"],
            name="fk_seller_kyc_documents_requirement_id",
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by"],
            ["users.id"],
            name="fk_seller_kyc_documents_reviewed_by",
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "ix_seller_kyc_documents_seller_id", "seller_kyc_documents", ["seller_id"]
    )
    op.create_index(
        "ix_seller_kyc_documents_requirement_id",
        "seller_kyc_documents",
        ["requirement_id"],
    )
    op.create_index(
        "ix_seller_kyc_documents_status", "seller_kyc_documents", ["status"]
    )

    op.create_table(
        "seller_status_history",
        sa.Column(
            "id",
            sa.UUID(),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("seller_id", sa.UUID(), nullable=False),
        sa.Column("actor_id", sa.UUID(), nullable=True),
        sa.Column("action", sa.String(50), nullable=False),
        sa.Column("from_account_status", sa.String(30), nullable=True),
        sa.Column("to_account_status", sa.String(30), nullable=True),
        sa.Column("from_kyc_status", sa.String(30), nullable=True),
        sa.Column("to_kyc_status", sa.String(30), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.ForeignKeyConstraint(
            ["seller_id"],
            ["store_profiles.id"],
            name="fk_seller_status_history_seller_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_seller_status_history_actor_id",
            ondelete="SET NULL",
        ),
    )
    op.create_index(
        "ix_seller_status_history_seller_id", "seller_status_history", ["seller_id"]
    )


def downgrade() -> None:
    bind = op.get_bind()

    document_count = bind.execute(
        sa.text("SELECT count(*) FROM seller_kyc_documents")
    ).scalar()
    history_count = bind.execute(
        sa.text("SELECT count(*) FROM seller_status_history")
    ).scalar()
    if document_count or history_count:
        raise RuntimeError(
            "Refusing to downgrade phase 2 while seller KYC data exists "
            f"(documents={document_count}, history={history_count})."
        )

    op.drop_index("ix_seller_status_history_seller_id", table_name="seller_status_history")
    op.drop_table("seller_status_history")

    op.drop_index("ix_seller_kyc_documents_status", table_name="seller_kyc_documents")
    op.drop_index(
        "ix_seller_kyc_documents_requirement_id", table_name="seller_kyc_documents"
    )
    op.drop_index(
        "ix_seller_kyc_documents_seller_id", table_name="seller_kyc_documents"
    )
    op.drop_table("seller_kyc_documents")

    op.drop_index(
        "ix_seller_kyc_requirements_seller_type",
        table_name="seller_kyc_requirements",
    )
    op.drop_table("seller_kyc_requirements")

    op.drop_column("store_profiles", "application_submitted_at")

    op.execute("DROP TYPE IF EXISTS kyc_document_status")
