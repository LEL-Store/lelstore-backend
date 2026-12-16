"""phase 9: seller ledger, settlement holds, group refunds and payouts

- system_settings: settlement_hold_days (7), min_payout_amount (1000.00).
- seller_settlements: release state per paid seller group (customer/admin
  receipt confirmation, N-day hold, dispute hold, reversal).
- seller_ledger_entries: immutable signed entries per balance bucket;
  balances are always sums of entries.
- seller_payout_accounts, seller_payouts: verified bank accounts and
  admin-approved withdrawals.
- order_group_refunds: admin-approved refunds of a seller group.

Revision ID: p9l3d4g5e6r7
Revises: p8c0m1s2n3p4
Create Date: 2026-12-15
"""

from alembic import op
import sqlalchemy as sa


revision = "p9l3d4g5e6r7"
down_revision = "p8c0m1s2n3p4"
branch_labels = None
depends_on = None


def _pk():
    return sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()"))


def _ts(name, nullable=True, default=False):
    kwargs = {"server_default": sa.func.now()} if default else {}
    return sa.Column(name, sa.TIMESTAMP(timezone=True), nullable=nullable, **kwargs)


def _fk(name, target, nullable=True, ondelete=None):
    return sa.Column(name, sa.UUID(), sa.ForeignKey(target, ondelete=ondelete), nullable=nullable)


LEGACY_PAYOUT_COLUMNS = {"paystack_transfer_id", "platform_fee", "recipient_code"}


def _drop_legacy_payouts_table() -> None:
    """Remove the old Paystack ``seller_payouts`` table if a database has it.

    Migration 1d938efa9253 dropped it, but the old seller-features code
    recreates every table at app start (``create_all``), so some development
    databases still have it. It is dropped only when it has the legacy shape
    and is empty; otherwise the upgrade stops so no payout data is lost.
    """
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("seller_payouts"):
        return
    columns = {c["name"] for c in inspector.get_columns("seller_payouts")}
    if not LEGACY_PAYOUT_COLUMNS & columns:
        raise RuntimeError(
            "A seller_payouts table already exists and is not the legacy Paystack one; "
            "inspect it before running this migration."
        )
    rows = bind.execute(sa.text("SELECT count(*) FROM seller_payouts")).scalar()
    if rows:
        raise RuntimeError(
            f"The legacy Paystack seller_payouts table has {rows} row(s). Export or move them, "
            "then drop the table and rerun this migration."
        )
    op.drop_table("seller_payouts")


def upgrade() -> None:
    _drop_legacy_payouts_table()
    op.add_column(
        "system_settings",
        sa.Column("settlement_hold_days", sa.Integer(), nullable=False, server_default="7"),
    )
    op.add_column(
        "system_settings",
        sa.Column("min_payout_amount", sa.Numeric(15, 2), nullable=False, server_default="1000.00"),
    )

    op.create_table(
        "seller_settlements",
        _pk(),
        _fk("seller_id", "store_profiles.id", nullable=False),
        _fk("order_id", "orders.id", ondelete="SET NULL"),
        _fk("group_id", "order_fulfillment_groups.id", ondelete="SET NULL"),
        _fk("snapshot_id", "order_commission_snapshots.id", nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("bucket", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("confirmed_by", sa.String(20), nullable=True),
        _fk("confirmed_by_user_id", "users.id", ondelete="SET NULL"),
        _ts("confirmed_at"),
        sa.Column("hold_days", sa.Integer(), nullable=True),
        _ts("available_at"),
        _ts("released_at"),
        sa.Column("held_reason", sa.Text(), nullable=True),
        _ts("created_at", nullable=False, default=True),
        _ts("updated_at", nullable=False, default=True),
        sa.UniqueConstraint("group_id", name="uq_seller_settlement_group"),
        sa.CheckConstraint(
            "status IN ('pending', 'holding', 'available', 'held', 'reversed')",
            name="ck_seller_settlements_status",
        ),
        sa.CheckConstraint(
            "confirmed_by IS NULL OR confirmed_by IN ('customer', 'admin')",
            name="ck_seller_settlements_confirmed_by",
        ),
    )
    for col in ("seller_id", "order_id", "available_at"):
        op.create_index(f"ix_seller_settlements_{col}", "seller_settlements", [col])

    op.create_table(
        "seller_payout_accounts",
        _pk(),
        _fk("seller_id", "store_profiles.id", nullable=False),
        sa.Column("bank_code", sa.String(20), nullable=False),
        sa.Column("bank_name", sa.String(255), nullable=True),
        sa.Column("account_number", sa.String(20), nullable=False),
        sa.Column("account_name", sa.String(255), nullable=False),
        sa.Column("name_matches", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(20), nullable=False),
        _ts("payouts_allowed_from", nullable=False),
        sa.Column("review_note", sa.Text(), nullable=True),
        _fk("reviewed_by_user_id", "users.id", ondelete="SET NULL"),
        _ts("reviewed_at"),
        _ts("created_at", nullable=False, default=True),
        sa.CheckConstraint(
            "status IN ('verified', 'needs_review', 'rejected', 'replaced')",
            name="ck_seller_payout_accounts_status",
        ),
    )
    op.create_index("ix_seller_payout_accounts_seller_id", "seller_payout_accounts", ["seller_id"])

    op.create_table(
        "seller_payouts",
        _pk(),
        _fk("seller_id", "store_profiles.id", nullable=False),
        _fk("payout_account_id", "seller_payout_accounts.id", nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("fee", sa.Numeric(15, 2), nullable=False),
        sa.Column("net_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="NGN"),
        sa.Column("status", sa.String(20), nullable=False, server_default="requested"),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("reference", sa.String(100), nullable=False),
        sa.Column("provider_transfer_id", sa.String(100), nullable=True),
        sa.Column("provider_status", sa.String(50), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        _fk("approved_by_user_id", "users.id", ondelete="SET NULL"),
        _ts("approved_at"),
        _ts("completed_at"),
        _ts("created_at", nullable=False, default=True),
        _ts("updated_at", nullable=False, default=True),
        sa.UniqueConstraint("seller_id", "idempotency_key", name="uq_seller_payout_idempotency"),
        sa.UniqueConstraint("reference", name="uq_seller_payout_reference"),
        sa.CheckConstraint(
            "status IN ('requested', 'processing', 'paid', 'failed', 'rejected')",
            name="ck_seller_payouts_status",
        ),
        sa.CheckConstraint(
            "amount > 0 AND fee >= 0 AND net_amount > 0 AND net_amount = amount - fee",
            name="ck_seller_payouts_amounts",
        ),
    )
    op.create_index("ix_seller_payouts_seller_id", "seller_payouts", ["seller_id"])

    op.create_table(
        "order_group_refunds",
        _pk(),
        _fk("order_id", "orders.id", ondelete="SET NULL"),
        _fk("group_id", "order_fulfillment_groups.id", ondelete="SET NULL"),
        _fk("seller_id", "store_profiles.id", nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("items_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("delivery_fee_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("lines", sa.JSON(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="requested"),
        sa.Column("requested_by_role", sa.String(20), nullable=False),
        _fk("requested_by_user_id", "users.id", ondelete="SET NULL"),
        _fk("decided_by_user_id", "users.id", ondelete="SET NULL"),
        _ts("decided_at"),
        sa.Column("provider_data", sa.JSON(), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        _ts("created_at", nullable=False, default=True),
        sa.CheckConstraint(
            "status IN ('requested', 'completed', 'failed', 'rejected')",
            name="ck_order_group_refunds_status",
        ),
        sa.CheckConstraint("amount > 0", name="ck_order_group_refunds_amount"),
    )
    for col in ("order_id", "group_id", "seller_id"):
        op.create_index(f"ix_order_group_refunds_{col}", "order_group_refunds", [col])

    op.create_table(
        "seller_ledger_entries",
        _pk(),
        _fk("seller_id", "store_profiles.id", nullable=False),
        sa.Column("entry_type", sa.String(30), nullable=False),
        sa.Column("bucket", sa.String(20), nullable=False),
        sa.Column("amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="NGN"),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("event_key", sa.String(200), nullable=False),
        _fk("settlement_id", "seller_settlements.id"),
        _fk("order_id", "orders.id", ondelete="SET NULL"),
        _fk("group_id", "order_fulfillment_groups.id", ondelete="SET NULL"),
        _fk("payout_id", "seller_payouts.id"),
        _fk("refund_id", "order_group_refunds.id"),
        _fk("created_by_user_id", "users.id", ondelete="SET NULL"),
        _ts("created_at", nullable=False, default=True),
        sa.UniqueConstraint("idempotency_key", name="uq_seller_ledger_idempotency"),
        sa.CheckConstraint(
            "bucket IN ('pending', 'available', 'held', 'payout_processing', 'paid_out')",
            name="ck_seller_ledger_bucket",
        ),
        sa.CheckConstraint(
            "entry_type IN ('sale', 'commission', 'delivery_fee', 'refund', "
            "'commission_reversal', 'delivery_fee_refund', 'hold', 'release', "
            "'adjustment', 'payout', 'payout_reversal', 'payout_paid')",
            name="ck_seller_ledger_entry_type",
        ),
        sa.CheckConstraint("amount <> 0", name="ck_seller_ledger_nonzero"),
    )
    op.create_index("ix_seller_ledger_seller_created", "seller_ledger_entries", ["seller_id", "created_at"])
    for col in ("event_key", "settlement_id", "order_id", "payout_id"):
        op.create_index(f"ix_seller_ledger_entries_{col}", "seller_ledger_entries", [col])

    # lel_immutable_row() was created in phase 8.
    op.execute(
        "CREATE TRIGGER trg_seller_ledger_entries_immutable BEFORE UPDATE OR DELETE "
        "ON seller_ledger_entries FOR EACH ROW EXECUTE FUNCTION "
        "lel_immutable_row('order_id', 'group_id', 'created_by_user_id');"
    )


def downgrade() -> None:
    op.drop_table("seller_ledger_entries")
    op.drop_table("order_group_refunds")
    op.drop_table("seller_payouts")
    op.drop_table("seller_payout_accounts")
    op.drop_table("seller_settlements")
    op.drop_column("system_settings", "min_payout_amount")
    op.drop_column("system_settings", "settlement_hold_days")
