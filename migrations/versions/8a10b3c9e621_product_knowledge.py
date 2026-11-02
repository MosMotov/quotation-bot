"""Stable product identities and source-backed knowledge."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "8a10b3c9e621"
down_revision = "c3f817d920ab"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table('knowledge_products',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('identity_key', sa.String(length=64), nullable=False),
    sa.Column('identity_basis', sa.String(), nullable=False),
    sa.Column('brand', sa.String(), nullable=True),
    sa.Column('manufacturer_part_number', sa.String(), nullable=True),
    sa.Column('model', sa.String(), nullable=True),
    sa.Column('name', sa.Text(), nullable=True),
    sa.Column('category', sa.String(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('identity_key')
    )
    op.create_table('catalogue_knowledge_links',
    sa.Column('catalogue_product_id', sa.BigInteger(), nullable=False),
    sa.Column('product_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['catalogue_product_id'], ['catalogue_products.id'], ),
    sa.ForeignKeyConstraint(['product_id'], ['knowledge_products.id'], ),
    sa.PrimaryKeyConstraint('catalogue_product_id')
    )
    op.create_index(op.f('ix_catalogue_knowledge_links_product_id'), 'catalogue_knowledge_links', ['product_id'], unique=False)
    op.create_table('supplier_products',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('supplier_id', sa.BigInteger(), nullable=False),
    sa.Column('sku_normalized', sa.String(), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('product_id', sa.BigInteger(), nullable=True),
    sa.Column('mapping_status', sa.String(), nullable=False),
    sa.Column('mapping_basis', sa.String(), nullable=False),
    sa.Column('mapping_evidence', postgresql.JSONB(), nullable=False),
    sa.Column('latest_observation_id', sa.BigInteger(), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("(mapping_status = 'MATCHED') = (product_id IS NOT NULL)", name='ck_supplier_product_identity'),
    sa.CheckConstraint("mapping_status IN ('PENDING', 'MATCHED', 'CONFLICT')", name='ck_supplier_product_mapping'),
    sa.ForeignKeyConstraint(['latest_observation_id'], ['supplier_observations.id'], ),
    sa.ForeignKeyConstraint(['product_id'], ['knowledge_products.id'], ),
    sa.ForeignKeyConstraint(['supplier_id'], ['suppliers.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('supplier_id', 'sku_normalized', name='uq_supplier_product_sku')
    )
    op.create_index(op.f('ix_supplier_products_product_id'), 'supplier_products', ['product_id'], unique=False)
    op.create_table('product_documents',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('source_url', sa.Text(), nullable=False),
    sa.Column('source_kind', sa.String(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('source_url')
    )
    op.create_table('product_document_versions',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('document_id', sa.BigInteger(), nullable=False),
    sa.Column('sha256', sa.String(length=64), nullable=False),
    sa.Column('stored_path', sa.Text(), nullable=False),
    sa.Column('media_type', sa.String(), nullable=False),
    sa.Column('fetched_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('extraction_status', sa.String(), nullable=False),
    sa.Column('is_current', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.ForeignKeyConstraint(['document_id'], ['product_documents.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('document_id', 'sha256', name='uq_product_document_content')
    )
    op.create_index('uq_current_product_document', 'product_document_versions', ['document_id'], unique=True, postgresql_where=sa.text('is_current'))
    op.create_table('product_document_sections',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('document_version_id', sa.BigInteger(), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('page_number', sa.Integer(), nullable=True),
    sa.Column('heading', sa.Text(), nullable=True),
    sa.Column('content', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['document_version_id'], ['product_document_versions.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('document_version_id', 'position', name='uq_document_section_position')
    )
    op.create_table('product_attribute_assertions',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('product_id', sa.BigInteger(), nullable=False),
    sa.Column('section_id', sa.BigInteger(), nullable=False),
    sa.Column('attribute_key', sa.String(), nullable=False),
    sa.Column('value_json', postgresql.JSONB(), nullable=False),
    sa.Column('unit', sa.String(), nullable=True),
    sa.Column('evidence_quote', sa.Text(), nullable=False),
    sa.Column('identity_quote', sa.Text(), nullable=False),
    sa.Column('applicability', postgresql.JSONB(), nullable=False),
    sa.Column('evidence_hash', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(), nullable=False),
    sa.Column('extractor', sa.String(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint("status IN ('PROPOSED', 'VERIFIED', 'REJECTED', 'CONFLICT')", name='ck_attribute_assertion_status'),
    sa.ForeignKeyConstraint(['product_id'], ['knowledge_products.id'], ),
    sa.ForeignKeyConstraint(['section_id'], ['product_document_sections.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('product_id', 'section_id', 'attribute_key', 'evidence_hash', name='uq_attribute_assertion_evidence')
    )
    op.create_index('ix_assertion_product_attribute', 'product_attribute_assertions', ['product_id', 'attribute_key', 'status'], unique=False)

def downgrade():
    op.drop_table('product_attribute_assertions')
    op.drop_table('product_document_sections')
    op.drop_table('product_document_versions')
    op.drop_table('product_documents')
    op.drop_table('supplier_products')
    op.drop_table('catalogue_knowledge_links')
    op.drop_table('knowledge_products')
