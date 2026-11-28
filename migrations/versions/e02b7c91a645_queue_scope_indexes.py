"""Index scoped job coalescing and enquiry event history."""
from alembic import op

revision = "e02b7c91a645"
down_revision = "d91f6a27b843"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_jobs_entity_status", "jobs", ["job_type", "entity_type", "entity_id", "status"])
    op.create_index("ix_workflow_events_entity_event", "workflow_events", ["entity_type", "entity_id", "event_type", "id"])


def downgrade():
    op.drop_index("ix_workflow_events_entity_event", table_name="workflow_events")
    op.drop_index("ix_jobs_entity_status", table_name="jobs")
