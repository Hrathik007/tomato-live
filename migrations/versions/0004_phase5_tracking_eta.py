"""Persist restaurant coordinates for grounded tracking ETA."""
from alembic import op
import sqlalchemy as sa


revision = "0004_phase5"
down_revision = "0003_phase4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("actors", sa.Column("latitude", sa.Numeric(9, 6), nullable=True))
    op.add_column("actors", sa.Column("longitude", sa.Numeric(9, 6), nullable=True))


def downgrade():
    op.drop_column("actors", "longitude")
    op.drop_column("actors", "latitude")
