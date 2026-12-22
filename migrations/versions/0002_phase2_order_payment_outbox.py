"""Customer-scoped idempotency, webhook fingerprints, actor history and outbox."""
from alembic import op
import sqlalchemy as sa


revision = "0002_phase2"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("idempotency_keys_pkey", "idempotency_keys", type_="primary")
    op.create_primary_key("idempotency_keys_pkey", "idempotency_keys", ["customer_id", "key"])

    op.add_column("payment_events", sa.Column("payload_hash", sa.String(length=64), nullable=True))
    # Historical events predate payload fingerprints and cannot be safely replayed;
    # mark them with a sentinel so a replay receives a conflict, never double-applies.
    op.execute("UPDATE payment_events SET payload_hash = repeat('0', 64) WHERE payload_hash IS NULL")
    op.alter_column("payment_events", "payload_hash", nullable=False)

    op.add_column("order_events", sa.Column("actor_id", sa.String(length=36), nullable=True))
    op.create_foreign_key("fk_order_events_actor_id_actors", "order_events", "actors",
                          ["actor_id"], ["id"])

    op.create_table(
        "outbox_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("aggregate_id", sa.String(length=36), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_outbox_events_event_type", "outbox_events", ["event_type"])
    op.create_index("ix_outbox_events_aggregate_id", "outbox_events", ["aggregate_id"])
    op.create_index("ix_outbox_events_published_at", "outbox_events", ["published_at"])


def downgrade():
    op.drop_index("ix_outbox_events_published_at", table_name="outbox_events")
    op.drop_index("ix_outbox_events_aggregate_id", table_name="outbox_events")
    op.drop_index("ix_outbox_events_event_type", table_name="outbox_events")
    op.drop_table("outbox_events")
    op.drop_constraint("fk_order_events_actor_id_actors", "order_events", type_="foreignkey")
    op.drop_column("order_events", "actor_id")
    op.drop_column("payment_events", "payload_hash")
    op.drop_constraint("idempotency_keys_pkey", "idempotency_keys", type_="primary")
    op.create_primary_key("idempotency_keys_pkey", "idempotency_keys", ["key"])
