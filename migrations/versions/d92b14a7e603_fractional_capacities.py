"""Preserve memory capacities below one GB and typed attribute precision."""
from alembic import op
import sqlalchemy as sa

revision = 'd92b14a7e603'
down_revision = 'c81a903e57d2'
branch_labels = None
depends_on = None


def upgrade():
    for column in ('installed_ram_gb','max_ram_gb','ssd_gb'):
        op.alter_column('catalogue_products', column, existing_type=sa.Integer(),
            type_=sa.Numeric(24,12), postgresql_using=f'{column}::numeric(24,12)')
    op.alter_column('product_attribute_values','value_number', existing_type=sa.Numeric(24,6),
        type_=sa.Numeric(30,12), postgresql_using='value_number::numeric(30,12)')


def downgrade():
    connection = op.get_bind()
    fractional = connection.scalar(sa.text('SELECT count(*) FROM catalogue_products WHERE '
        'installed_ram_gb <> trunc(installed_ram_gb) OR max_ram_gb <> trunc(max_ram_gb) OR ssd_gb <> trunc(ssd_gb)'))
    if fractional:
        raise ValueError('Cannot downgrade fractional capacities without losing source facts')
    for column in ('installed_ram_gb','max_ram_gb','ssd_gb'):
        op.alter_column('catalogue_products',column,existing_type=sa.Numeric(24,12),
            type_=sa.Integer(),postgresql_using=f'{column}::integer')
    op.alter_column('product_attribute_values','value_number',existing_type=sa.Numeric(30,12),type_=sa.Numeric(24,6))
