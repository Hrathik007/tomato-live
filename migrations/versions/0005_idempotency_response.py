"""Store the original order creation response for idempotent replays."""
from alembic import op
import sqlalchemy as sa

revision = '0005_idempotency_response'
down_revision = '0004_phase5'
branch_labels = None
depends_on = None


def upgrade():
    # Old rows have no exact response snapshot; leave them null rather than
    # inventing historical timestamps or values.
    op.add_column('idempotency_keys', sa.Column('response_payload', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('idempotency_keys', 'response_payload')
