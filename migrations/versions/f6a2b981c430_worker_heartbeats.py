"""Persist worker liveness, progress and counters."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = 'f6a2b981c430'
down_revision = 'e3a74d219b60'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('worker_heartbeats',
        sa.Column('instance_id', sa.String(), primary_key=True),
        sa.Column('service', sa.String(), nullable=False),
        sa.Column('pid', sa.Integer(), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('last_progress_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('details', JSONB(), nullable=False))
    op.create_index('ix_worker_heartbeats_service', 'worker_heartbeats', ['service'])
    op.create_index('ix_worker_heartbeats_last_seen_at', 'worker_heartbeats', ['last_seen_at'])
    op.create_index('ix_jobs_status_locked_at', 'jobs', ['status', 'locked_at'])


def downgrade():
    op.drop_index('ix_jobs_status_locked_at', table_name='jobs')
    op.drop_table('worker_heartbeats')
