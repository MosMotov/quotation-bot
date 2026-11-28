"""Index comparison membership used by supplier knowledge retrieval."""
from alembic import op

revision = "d91f6a27b843"
down_revision = "c82e9f5317ba"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_comparison_candidate_comparison_product", "comparison_candidates",
        ["comparison_id", "catalogue_product_id"])


def downgrade():
    op.drop_index("ix_comparison_candidate_comparison_product", table_name="comparison_candidates")
