"""Initial order, dispatch, payment and location schema.

Keep this revision independent of current ORM metadata: later revisions add to it.
"""
from alembic import op
import sqlalchemy as sa

revision = '0001_initial'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    role = sa.Enum('customer', 'restaurant', 'rider', 'admin', name='actor_role')
    status = sa.Enum('PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED',
                     'CANCELLED', name='order_status')
    op.create_table('actors',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('role', role, nullable=False),
        sa.Column('capacity', sa.Integer(), nullable=False),
        sa.Column('restaurant_id', sa.String(36), unique=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_actors_role', 'actors', ['role'])
    op.create_table('orders',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('customer_id', sa.String(36), sa.ForeignKey('actors.id'), nullable=False),
        sa.Column('restaurant_id', sa.String(36), sa.ForeignKey('actors.id'), nullable=False),
        sa.Column('status', status, nullable=False),
        sa.Column('total', sa.Numeric(10, 2), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('delivery_lat', sa.Numeric(9, 6), nullable=False),
        sa.Column('delivery_lng', sa.Numeric(9, 6), nullable=False),
        sa.Column('rider_id', sa.String(36), sa.ForeignKey('actors.id')),
        sa.Column('payment_succeeded', sa.Boolean(), nullable=False),
        sa.Column('dispatch_state', sa.String(20), nullable=False),
        sa.Column('dispatch_retry_at', sa.DateTime(timezone=True)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.CheckConstraint('total >= 0', name='ck_order_total_nonnegative'))
    for column in ('customer_id', 'restaurant_id', 'status', 'rider_id', 'dispatch_state'):
        op.create_index('ix_orders_' + column, 'orders', [column])
    op.create_index('ix_orders_status_created', 'orders', ['status', 'created_at'])
    op.create_table('idempotency_keys',
        sa.Column('key', sa.String(200), primary_key=True),
        sa.Column('customer_id', sa.String(36), sa.ForeignKey('actors.id'), nullable=False),
        sa.Column('request_hash', sa.String(64), nullable=False),
        sa.Column('order_id', sa.String(36), sa.ForeignKey('orders.id'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))
    op.create_table('rider_locations',
        sa.Column('rider_id', sa.String(36), sa.ForeignKey('actors.id'), primary_key=True),
        sa.Column('latitude', sa.Numeric(9, 6), nullable=False),
        sa.Column('longitude', sa.Numeric(9, 6), nullable=False),
        sa.Column('heading', sa.Numeric(6, 2)),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False))
    op.create_table('offers',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('order_id', sa.String(36), sa.ForeignKey('orders.id'), nullable=False),
        sa.Column('rider_id', sa.String(36), sa.ForeignKey('actors.id'), nullable=False),
        sa.Column('state', sa.String(20), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('responded_at', sa.DateTime(timezone=True)),
        sa.UniqueConstraint('order_id', 'rider_id', name='uq_offer_order_rider'))
    op.create_index('ix_offers_order_id', 'offers', ['order_id'])
    op.create_index('ix_offers_rider_id', 'offers', ['rider_id'])
    op.create_index('ix_offers_rider_state', 'offers', ['rider_id', 'state'])
    op.create_table('payment_events',
        sa.Column('id', sa.String(200), primary_key=True),
        sa.Column('order_id', sa.String(36), sa.ForeignKey('orders.id'), nullable=False),
        sa.Column('received_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_payment_events_order_id', 'payment_events', ['order_id'])
    op.create_table('order_events',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('order_id', sa.String(36), sa.ForeignKey('orders.id'), nullable=False),
        sa.Column('kind', sa.String(40), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False))
    op.create_index('ix_order_events_order_time', 'order_events', ['order_id', 'created_at'])


def downgrade():
    for table in ('order_events', 'payment_events', 'offers', 'rider_locations',
                  'idempotency_keys', 'orders', 'actors'):
        op.drop_table(table)
    sa.Enum(name='order_status').drop(op.get_bind(), checkfirst=True)
    sa.Enum(name='actor_role').drop(op.get_bind(), checkfirst=True)
