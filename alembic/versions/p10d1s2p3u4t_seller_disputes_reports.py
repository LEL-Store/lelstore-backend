"""phase 10: seller-group disputes, case files and customer reports

- disputes: optional seller group + seller, reason, disputed items, seller
  response deadline, outcome and linked refund; new status awaiting_seller;
  one open dispute per seller group.
- seller_settlements: held_from_status / hold_remaining_seconds so a dispute
  pauses the hold timer and the remaining time resumes afterwards.
- dispute_messages: case-file messages, admin-only notes and timeline events.
- customer_reports: product / seller reports for admin review.
- case_evidence: private evidence files for disputes and reports.

Revision ID: p10d1s2p3u4t
Revises: p9l3d4g5e6r7
Create Date: 2026-12-18
"""

from alembic import op
import sqlalchemy as sa


revision = "p10d1s2p3u4t"
down_revision = "p9l3d4g5e6r7"
branch_labels = None
depends_on = None


def _pk():
    return sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _ts(name, nullable=True, default=False):
    kwargs = {"server_default": sa.func.now()} if default else {}
    return sa.Column(name, sa.TIMESTAMP(timezone=True), nullable=nullable, **kwargs)


def _fk(name, target, nullable=True, ondelete=None):
    return sa.Column(name, sa.UUID(), sa.ForeignKey(target, ondelete=ondelete), nullable=nullable)


DISPUTE_COLUMNS = [
    ("group_id", lambda: _fk("group_id", "order_fulfillment_groups.id", ondelete="SET NULL")),
    ("seller_id", lambda: _fk("seller_id", "store_profiles.id")),
    ("reason_code", lambda: sa.Column("reason_code", sa.String(30), nullable=True)),
    ("requested_outcome", lambda: sa.Column("requested_outcome", sa.String(20), nullable=True)),
    ("items", lambda: sa.Column("items", sa.JSON(), nullable=True)),
    ("seller_response_due_at", lambda: _ts("seller_response_due_at")),
    ("seller_reminded_at", lambda: _ts("seller_reminded_at")),
    ("seller_responded_at", lambda: _ts("seller_responded_at")),
    ("escalated_at", lambda: _ts("escalated_at")),
    ("outcome", lambda: sa.Column("outcome", sa.String(20), nullable=True)),
    ("resolution_reason", lambda: sa.Column("resolution_reason", sa.Text(), nullable=True)),
    ("resolved_by_user_id", lambda: _fk("resolved_by_user_id", "users.id", ondelete="SET NULL")),
    ("resolved_at", lambda: _ts("resolved_at")),
    ("refund_id", lambda: _fk("refund_id", "order_group_refunds.id", ondelete="SET NULL")),
]


def upgrade() -> None:
    # PostgreSQL 12+ allows this inside the migration transaction; the new
    # value is not used again in this transaction.
    op.execute("ALTER TYPE dispute_status_enum ADD VALUE IF NOT EXISTS 'awaiting_seller'")

    for _, make in DISPUTE_COLUMNS:
        op.add_column("disputes", make())
    op.create_index("ix_disputes_group_id", "disputes", ["group_id"])
    op.create_index("ix_disputes_seller_id", "disputes", ["seller_id"])
    op.create_index("ix_disputes_seller_response_due_at", "disputes", ["seller_response_due_at"])
    op.create_index(
        "uq_dispute_open_group", "disputes", ["group_id"], unique=True,
        postgresql_where=sa.text("group_id IS NOT NULL AND status NOT IN ('resolved', 'closed')"),
    )

    op.add_column("seller_settlements", sa.Column("held_from_status", sa.String(20), nullable=True))
    op.add_column("seller_settlements", sa.Column("hold_remaining_seconds", sa.Integer(), nullable=True))

    op.create_table(
        "dispute_messages",
        _pk(),
        _fk("dispute_id", "disputes.id", nullable=False, ondelete="CASCADE"),
        _fk("author_user_id", "users.id", ondelete="SET NULL"),
        sa.Column("author_role", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False, server_default="message"),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("internal", sa.Boolean(), nullable=False, server_default="false"),
        _ts("created_at", nullable=False, default=True),
        sa.CheckConstraint(
            "author_role IN ('customer', 'seller', 'admin', 'system')", name="ck_dispute_messages_role"
        ),
        sa.CheckConstraint("kind IN ('message', 'event')", name="ck_dispute_messages_kind"),
    )
    op.create_index("ix_dispute_messages_dispute_id", "dispute_messages", ["dispute_id"])

    op.create_table(
        "customer_reports",
        _pk(),
        _fk("reporter_user_id", "users.id", ondelete="SET NULL"),
        sa.Column("target_type", sa.String(20), nullable=False),
        _fk("product_id", "products.id", ondelete="SET NULL"),
        _fk("seller_id", "store_profiles.id", nullable=False),
        sa.Column("reason_code", sa.String(30), nullable=False),
        sa.Column("details", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("admin_note", sa.Text(), nullable=True),
        _fk("resolved_by_user_id", "users.id", ondelete="SET NULL"),
        _ts("resolved_at"),
        _ts("created_at", nullable=False, default=True),
        sa.CheckConstraint("target_type IN ('product', 'seller')", name="ck_customer_reports_target"),
        sa.CheckConstraint(
            "status IN ('open', 'dismissed', 'action_taken')", name="ck_customer_reports_status"
        ),
        sa.CheckConstraint(
            "(target_type = 'product' AND product_id IS NOT NULL) OR target_type = 'seller'",
            name="ck_customer_reports_product",
        ),
    )
    op.create_index("ix_customer_reports_reporter_user_id", "customer_reports", ["reporter_user_id"])
    op.create_index("ix_customer_reports_product_id", "customer_reports", ["product_id"])
    op.create_index("ix_customer_reports_seller_id", "customer_reports", ["seller_id"])
    op.execute(
        "CREATE UNIQUE INDEX uq_customer_report_open ON customer_reports "
        "(reporter_user_id, target_type, seller_id, "
        "COALESCE(product_id, '00000000-0000-0000-0000-000000000000'::uuid)) "
        "WHERE status = 'open'"
    )

    op.create_table(
        "case_evidence",
        _pk(),
        _fk("dispute_id", "disputes.id", ondelete="CASCADE"),
        _fk("report_id", "customer_reports.id", ondelete="CASCADE"),
        _fk("uploaded_by_user_id", "users.id", ondelete="SET NULL"),
        sa.Column("uploader_role", sa.String(20), nullable=False),
        sa.Column("storage_key", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        _ts("created_at", nullable=False, default=True),
        sa.CheckConstraint(
            "(dispute_id IS NOT NULL) <> (report_id IS NOT NULL)", name="ck_case_evidence_one_case"
        ),
        sa.CheckConstraint(
            "uploader_role IN ('customer', 'seller', 'admin')", name="ck_case_evidence_role"
        ),
    )
    op.create_index("ix_case_evidence_dispute_id", "case_evidence", ["dispute_id"])
    op.create_index("ix_case_evidence_report_id", "case_evidence", ["report_id"])


def downgrade() -> None:
    op.drop_table("case_evidence")
    op.execute("DROP INDEX IF EXISTS uq_customer_report_open")
    op.drop_table("customer_reports")
    op.drop_table("dispute_messages")
    op.drop_column("seller_settlements", "hold_remaining_seconds")
    op.drop_column("seller_settlements", "held_from_status")
    op.drop_index("uq_dispute_open_group", table_name="disputes")
    op.drop_index("ix_disputes_seller_response_due_at", table_name="disputes")
    op.drop_index("ix_disputes_seller_id", table_name="disputes")
    op.drop_index("ix_disputes_group_id", table_name="disputes")
    for name, _ in reversed(DISPUTE_COLUMNS):
        op.drop_column("disputes", name)
    # Enum values cannot be dropped; move rows off it and leave the value.
    op.execute("UPDATE disputes SET status = 'under_review' WHERE status = 'awaiting_seller'")
