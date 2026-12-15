"""phase 8: platform commission rules and immutable commission snapshots

- ``commission_rules``: append-only history of the commission setting
  (rate, per_product/per_order, effective date, who and why).
- ``order_commission_snapshots`` (+ ``_lines``): the commission charged on an
  independent seller's fulfilment group, recorded once when the order becomes
  fully paid. Main-store groups never get one.

All three tables reject UPDATE/DELETE through a trigger; referencing columns
may only be cleared to NULL when the referenced row is deleted. Seeds an
initial 0% per-product rule; admins set the real rate via the API.

Revision ID: p8c0m1s2n3p4
Revises: p7o1r2d3e4r5
Create Date: 2026-12-15
"""

from alembic import op
import sqlalchemy as sa


revision = "p8c0m1s2n3p4"
down_revision = "p7o1r2d3e4r5"
branch_labels = None
depends_on = None


IMMUTABLE_ROW_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION lel_immutable_row() RETURNS trigger AS $$
DECLARE
    old_row jsonb;
    new_row jsonb;
    col text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION '% rows are immutable and cannot be deleted', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    old_row := to_jsonb(OLD);
    new_row := to_jsonb(NEW);
    IF TG_NARGS > 0 THEN
        FOREACH col IN ARRAY TG_ARGV LOOP
            IF new_row->>col IS NOT NULL
               AND (new_row->col) IS DISTINCT FROM (old_row->col) THEN
                RAISE EXCEPTION '%.% can only be cleared, not changed', TG_TABLE_NAME, col
                    USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            old_row := old_row - col;
            new_row := new_row - col;
        END LOOP;
    END IF;
    IF old_row IS DISTINCT FROM new_row THEN
        RAISE EXCEPTION '% rows are immutable', TG_TABLE_NAME
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def _trigger(table: str, *clearable: str) -> str:
    args = ", ".join(f"'{c}'" for c in clearable)
    return (
        f"CREATE TRIGGER trg_{table}_immutable BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION lel_immutable_row({args});"
    )


def _uuid_pk():
    return sa.Column(
        "id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")
    )


def _created_at():
    return sa.Column(
        "created_at", sa.TIMESTAMP(timezone=True), nullable=False,
        server_default=sa.func.now(),
    )


def upgrade() -> None:
    op.execute(IMMUTABLE_ROW_FUNCTION_SQL)

    op.create_table(
        "commission_rules",
        _uuid_pk(),
        sa.Column("rate_percent", sa.Numeric(5, 2), nullable=False),
        sa.Column("calculation_method", sa.String(20), nullable=False),
        sa.Column("effective_from", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_by_user_id", sa.UUID(),
            sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        ),
        _created_at(),
        sa.CheckConstraint(
            "rate_percent >= 0 AND rate_percent <= 100",
            name="ck_commission_rules_rate_range",
        ),
        sa.CheckConstraint(
            "calculation_method IN ('per_product', 'per_order')",
            name="ck_commission_rules_method",
        ),
        sa.CheckConstraint("length(btrim(reason)) > 0", name="ck_commission_rules_reason"),
    )
    op.create_index(
        "ix_commission_rules_effective", "commission_rules",
        ["effective_from", "created_at"],
    )

    op.create_table(
        "order_commission_snapshots",
        _uuid_pk(),
        sa.Column(
            "order_id", sa.UUID(),
            sa.ForeignKey("orders.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column(
            "group_id", sa.UUID(),
            sa.ForeignKey("order_fulfillment_groups.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "seller_id", sa.UUID(), sa.ForeignKey("store_profiles.id"), nullable=False
        ),
        sa.Column(
            "rule_id", sa.UUID(), sa.ForeignKey("commission_rules.id"), nullable=False
        ),
        sa.Column("rate_percent", sa.Numeric(5, 2), nullable=False),
        sa.Column("calculation_method", sa.String(20), nullable=False),
        sa.Column("base_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("commission_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("delivery_fee", sa.Numeric(15, 2), nullable=False),
        sa.Column("seller_net_amount", sa.Numeric(15, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="NGN"),
        _created_at(),
        sa.UniqueConstraint("group_id", name="uq_order_commission_snapshot_group"),
        sa.CheckConstraint(
            "calculation_method IN ('per_product', 'per_order')",
            name="ck_order_commission_snapshots_method",
        ),
        sa.CheckConstraint(
            "base_amount >= 0 AND commission_amount >= 0 AND delivery_fee >= 0 "
            "AND commission_amount <= base_amount",
            name="ck_order_commission_snapshots_amounts",
        ),
    )
    op.create_index(
        "ix_order_commission_snapshots_order_id", "order_commission_snapshots", ["order_id"]
    )
    op.create_index(
        "ix_order_commission_snapshots_seller_id", "order_commission_snapshots", ["seller_id"]
    )

    op.create_table(
        "order_commission_snapshot_lines",
        _uuid_pk(),
        sa.Column(
            "snapshot_id", sa.UUID(),
            sa.ForeignKey("order_commission_snapshots.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "order_item_id", sa.UUID(),
            sa.ForeignKey("order_items.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("product_id", sa.UUID(), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Numeric(15, 2), nullable=False),
        sa.Column("line_base", sa.Numeric(15, 2), nullable=False),
        sa.Column("line_commission", sa.Numeric(15, 2), nullable=False),
        _created_at(),
        sa.CheckConstraint(
            "quantity > 0 AND unit_price >= 0 AND line_base >= 0 "
            "AND line_commission >= 0 AND line_commission <= line_base",
            name="ck_order_commission_snapshot_lines_amounts",
        ),
    )
    op.create_index(
        "ix_order_commission_snapshot_lines_snapshot_id",
        "order_commission_snapshot_lines", ["snapshot_id"],
    )

    op.execute(_trigger("commission_rules", "created_by_user_id"))
    op.execute(_trigger("order_commission_snapshots", "order_id", "group_id"))
    op.execute(_trigger("order_commission_snapshot_lines", "order_item_id"))

    op.execute(
        "INSERT INTO commission_rules (rate_percent, calculation_method, effective_from, reason) "
        "VALUES (0.00, 'per_product', now(), 'Initial default')"
    )


def downgrade() -> None:
    # Dropping the tables drops their triggers (and the seeded rule).
    op.drop_table("order_commission_snapshot_lines")
    op.drop_table("order_commission_snapshots")
    op.drop_table("commission_rules")
    op.execute("DROP FUNCTION IF EXISTS lel_immutable_row()")
