"""Enforce offer lifecycle and retry invariants."""
from alembic import op
import sqlalchemy as sa


revision = "0003_phase4"
down_revision = "0002_phase2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("orders", sa.Column("dispatch_attempts", sa.Integer(), nullable=False,
                                         server_default="0"))
    op.add_column("offers", sa.Column("resolution_reason", sa.String(length=40), nullable=True))
    op.execute("""
        UPDATE offers
        SET resolution_reason = CASE
                WHEN state IN ('stale', 'capacity', 'offline') THEN state
                ELSE resolution_reason
            END,
            state = CASE
                WHEN state = 'pending' THEN 'PENDING'
                WHEN state = 'accepted' THEN 'ACCEPTED'
                WHEN state = 'expired' THEN 'EXPIRED'
                ELSE 'CANCELLED'
            END
    """)
    op.create_check_constraint("ck_offer_state", "offers",
        "state IN ('PENDING', 'ACCEPTED', 'EXPIRED', 'CANCELLED')")
    op.create_check_constraint("ck_offer_expiry_after_creation", "offers",
                               "expires_at > created_at")
    op.create_index("uq_offers_one_pending_per_order", "offers", ["order_id"], unique=True,
                    postgresql_where=sa.text("state = 'PENDING'"))

    op.create_table(
        "order_assignments",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("order_id", sa.String(length=36),
                  sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("rider_id", sa.String(length=36),
                  sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("release_reason", sa.String(length=40), nullable=True),
        sa.CheckConstraint("released_at IS NULL OR released_at >= assigned_at",
                           name="ck_assignment_release_after_assign"),
    )
    op.create_index("ix_order_assignments_order_id", "order_assignments", ["order_id"])
    op.create_index("ix_order_assignments_rider_id", "order_assignments", ["rider_id"])
    op.create_index("ix_order_assignments_rider_active", "order_assignments",
                    ["rider_id", "released_at"])
    op.create_index("uq_order_assignments_one_active_per_order", "order_assignments", ["order_id"],
                    unique=True, postgresql_where=sa.text("released_at IS NULL"))
    op.execute("""
        INSERT INTO order_assignments(id, order_id, rider_id, assigned_at, released_at,
                                      release_reason)
        SELECT gen_random_uuid()::text, id, rider_id, updated_at,
               CASE WHEN status IN ('DELIVERED', 'CANCELLED') THEN updated_at ELSE NULL END,
               CASE WHEN status = 'DELIVERED' THEN 'delivered'
                    WHEN status = 'CANCELLED' THEN 'cancelled' ELSE NULL END
        FROM orders WHERE rider_id IS NOT NULL
    """)


def downgrade():
    op.drop_index("uq_order_assignments_one_active_per_order", table_name="order_assignments")
    op.drop_index("ix_order_assignments_rider_active", table_name="order_assignments")
    op.drop_index("ix_order_assignments_rider_id", table_name="order_assignments")
    op.drop_index("ix_order_assignments_order_id", table_name="order_assignments")
    op.drop_table("order_assignments")
    op.drop_index("uq_offers_one_pending_per_order", table_name="offers")
    op.drop_constraint("ck_offer_expiry_after_creation", "offers", type_="check")
    op.drop_constraint("ck_offer_state", "offers", type_="check")
    op.execute("""
        UPDATE offers SET state = CASE
            WHEN state = 'PENDING' THEN 'pending'
            WHEN state = 'ACCEPTED' THEN 'accepted'
            WHEN state = 'EXPIRED' THEN 'expired'
            ELSE coalesce(resolution_reason, 'cancelled')
        END
    """)
    op.drop_column("offers", "resolution_reason")
    op.drop_column("orders", "dispatch_attempts")
