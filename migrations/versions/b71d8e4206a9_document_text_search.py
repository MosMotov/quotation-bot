"""Search all captured section text without oversized tsvectors."""
from alembic import op

revision = "b71d8e4206a9"
down_revision = "8a10b3c9e621"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("""
        CREATE TABLE product_document_search_chunks (
            section_id bigint NOT NULL REFERENCES product_document_sections(id) ON DELETE CASCADE,
            position integer NOT NULL,
            content text NOT NULL,
            search_vector tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
            PRIMARY KEY (section_id, position)
        )
    """)
    op.execute("""
        CREATE FUNCTION refresh_product_document_search() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM product_document_search_chunks WHERE section_id = NEW.id;
            INSERT INTO product_document_search_chunks(section_id, position, content)
            SELECT NEW.id, offset_value, substring(NEW.content FROM offset_value FOR 8000)
            FROM generate_series(1, char_length(NEW.content), 7000) AS offset_value;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER product_document_search_refresh
        AFTER INSERT OR UPDATE OF content ON product_document_sections
        FOR EACH ROW EXECUTE FUNCTION refresh_product_document_search()
    """)
    op.execute("""
        INSERT INTO product_document_search_chunks(section_id, position, content)
        SELECT section.id, offset_value, substring(section.content FROM offset_value FOR 8000)
        FROM product_document_sections AS section
        CROSS JOIN LATERAL generate_series(1, char_length(section.content), 7000) AS offset_value
    """)
    op.execute("CREATE INDEX ix_document_search_vector ON product_document_search_chunks USING gin(search_vector)")
    op.execute("CREATE INDEX ix_document_search_literal ON product_document_search_chunks USING gin(content gin_trgm_ops)")


def downgrade():
    op.execute("DROP TRIGGER product_document_search_refresh ON product_document_sections")
    op.execute("DROP FUNCTION refresh_product_document_search()")
    op.drop_table("product_document_search_chunks")
    # pg_trgm may also be used by another feature or have existed before this migration.
