import os

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session

from app.persistence.models import Supplier, SupplierImport
from tests.unit.test_models import EXPECTED_TABLES

TEST_URL = os.environ["DATABASE_URL"]


def reset_test_schema() -> None:
    assert TEST_URL.rsplit("/", 1)[-1].endswith("_test")
    engine = create_engine(TEST_URL, isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    engine.dispose()


def test_clean_database_migrates_to_head_and_seeds_suppliers() -> None:
    reset_test_schema()
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    engine = create_engine(TEST_URL)
    assert EXPECTED_TABLES <= set(inspect(engine).get_table_names())
    with Session(engine) as session:
        rows = session.execute(
            select(Supplier.code, Supplier.importer_key).order_by(Supplier.code)
        ).all()
    assert rows == [("SUPPLIER_A", "supplier_a"), ("SUPPLIER_B", "supplier_b")]
    product_columns = {
        column["name"] for column in inspect(engine).get_columns("catalogue_products")
    }
    assert {
        "manufacturer_part_number",
        "product_name",
        "unit_of_measure",
        "screen_size_inches",
        "attributes_json",
        "attribute_schema_version",
    } <= product_columns
    version_columns = {
        column["name"] for column in inspect(engine).get_columns("catalogue_versions")
    }
    assert {"published_at", "effective_from", "effective_to", "is_current"} <= (
        version_columns
    )
    observation_indexes = {
        index["name"]
        for index in inspect(engine).get_indexes("supplier_observations")
    }
    assert {
        "ix_supplier_observations_sku",
        "ix_supplier_observations_latest",
    } <= observation_indexes
    engine.dispose()


def test_product_migration_preserves_legacy_screen_text() -> None:
    reset_test_schema()
    config = Config("alembic.ini")
    command.upgrade(config, "c9e4a2d6f801")
    engine = create_engine(TEST_URL)
    with engine.begin() as connection:
        version_id = connection.scalar(
            text(
                "INSERT INTO catalogue_versions "
                "(original_filename, file_sha256, stored_path, status, created_at) "
                "VALUES ('legacy.xlsx', :sha, '/legacy.xlsx', 'COMPLETED', now()) "
                "RETURNING id"
            ),
            {"sha": "a" * 64},
        )
        for source_row, sku, screen_size in (
            (7, "NUMERIC-SCREEN", "14.0"),
            (8, "LEGACY-SCREEN", "14-inch"),
        ):
            connection.execute(
                text(
                    "INSERT INTO catalogue_products "
                    "(catalogue_version_id, sku_raw, sku_normalized, category, "
                    "screen_size, lifecycle, source_sheet, source_row, "
                    "raw_values_json, created_at) "
                    "VALUES (:version_id, :sku_raw, :sku_normalized, 'Notebook', "
                    ":screen_size, "
                    "'Active', 'Products', :source_row, '{}'::jsonb, now())"
                ),
                {
                    "version_id": version_id,
                    "sku_raw": sku,
                    "sku_normalized": sku,
                    "screen_size": screen_size,
                    "source_row": source_row,
                },
            )
    engine.dispose()

    command.upgrade(config, "head")
    migrated_engine = create_engine(TEST_URL)
    with migrated_engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT sku_normalized, screen_size_inches, "
                "attributes_json ->> 'legacy_screen_size' "
                "FROM catalogue_products ORDER BY sku_normalized"
            )
        ).all()
    migrated_engine.dispose()

    assert rows == [
        ("LEGACY-SCREEN", None, "14-inch"),
        ("NUMERIC-SCREEN", 14, None),
    ]

    command.downgrade(config, "c9e4a2d6f801")
    downgraded_engine = create_engine(TEST_URL)
    with downgraded_engine.connect() as connection:
        downgraded_rows = connection.execute(
            text(
                "SELECT sku_normalized, screen_size "
                "FROM catalogue_products ORDER BY sku_normalized"
            )
        ).all()
    downgraded_engine.dispose()

    assert downgraded_rows == [
        ("LEGACY-SCREEN", "14-inch"),
        ("NUMERIC-SCREEN", "14.0"),
    ]


def test_email_classification_migration_preserves_existing_rows() -> None:
    reset_test_schema()
    config = Config("alembic.ini")
    command.upgrade(config, "d4f8b3c1a902")
    engine = create_engine(TEST_URL)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO emails (provider, provider_message_id, to_addresses_json, "
                "ingested_at, status, raw_metadata_json) "
                "VALUES ('GMAIL', 'legacy-email', '[]'::jsonb, now(), 'NEW', '{}'::jsonb)"
            )
        )
    engine.dispose()

    command.upgrade(config, "head")
    migrated_engine = create_engine(TEST_URL)
    columns = {column["name"] for column in inspect(migrated_engine).get_columns("emails")}
    with migrated_engine.connect() as connection:
        values = connection.execute(
            text(
                "SELECT enquiry_classification, classification_reason, "
                "classification_model, classified_at FROM emails "
                "WHERE provider_message_id = 'legacy-email'"
            )
        ).one()
    migrated_engine.dispose()

    assert {
        "enquiry_classification",
        "classification_reason",
        "classification_model",
        "classified_at",
    } <= columns
    assert values == (None, None, None, None)


def test_supplier_snapshot_migration_backfills_latest_completed_import() -> None:
    reset_test_schema()
    config = Config("alembic.ini")
    command.upgrade(config, "f08e2b6c941d")
    engine = create_engine(TEST_URL)
    with engine.begin() as connection:
        supplier_id = connection.scalar(
            text("SELECT id FROM suppliers WHERE code = 'SUPPLIER_A'")
        )
        connection.execute(
            text(
                "INSERT INTO supplier_imports "
                "(supplier_id, original_filename, stored_path, file_sha256, status, "
                "started_at, finished_at, created_at) VALUES "
                "(:supplier_id, 'old.xlsx', '/old.xlsx', :old_hash, 'COMPLETED', "
                "now(), '2026-09-01T00:00:00+00:00', now()), "
                "(:supplier_id, 'latest.xlsx', '/latest.xlsx', :latest_hash, 'COMPLETED', "
                "now(), '2026-09-02T00:00:00+00:00', now()), "
                "(:supplier_id, 'failed.xlsx', '/failed.xlsx', :failed_hash, 'FAILED', "
                "now(), '2026-09-03T00:00:00+00:00', now())"
            ),
            {
                "supplier_id": supplier_id,
                "old_hash": "1" * 64,
                "latest_hash": "2" * 64,
                "failed_hash": "3" * 64,
            },
        )
    engine.dispose()

    command.upgrade(config, "head")
    migrated_engine = create_engine(TEST_URL)
    with Session(migrated_engine) as session:
        imports = session.scalars(
            select(SupplierImport).order_by(SupplierImport.original_filename)
        ).all()
    indexes = {
        index["name"] for index in inspect(migrated_engine).get_indexes("supplier_imports")
    }
    migrated_engine.dispose()

    assert {record.original_filename: record.is_current for record in imports} == {
        "failed.xlsx": False,
        "latest.xlsx": True,
        "old.xlsx": False,
    }
    assert "uq_supplier_import_current" in indexes


def test_supplier_allocation_migration_backfills_legacy_quote_and_candidate() -> None:
    reset_test_schema()
    config = Config("alembic.ini")
    command.upgrade(config, "a12fe9d7c530")
    engine = create_engine(TEST_URL)
    with engine.begin() as connection:
        supplier_ids = dict(
            connection.execute(text("SELECT code, id FROM suppliers")).all()
        )
        now = "2026-09-01T00:00:00+00:00"
        catalogue_id = connection.scalar(
            text(
                "INSERT INTO catalogue_versions "
                "(original_filename, file_sha256, stored_path, status, published_at, "
                "effective_from, is_current, created_at) "
                "VALUES ('legacy.xlsx', :hash, '/legacy.xlsx', 'COMPLETED', "
                ":now, :now, true, :now) RETURNING id"
            ),
            {"hash": "a" * 64, "now": now},
        )
        product_id = connection.scalar(
            text(
                "INSERT INTO catalogue_products "
                "(catalogue_version_id, sku_raw, sku_normalized, category, "
                "lifecycle, source_sheet, source_row, raw_values_json, created_at) "
                "VALUES (:catalogue_id, 'LEGACY-SKU', 'LEGACY-SKU', 'Notebook', "
                "'Active', 'Products', 2, '{}'::jsonb, :now) RETURNING id"
            ),
            {"catalogue_id": catalogue_id, "now": now},
        )
        enquiry_id = connection.scalar(
            text(
                "INSERT INTO enquiries (request_id, original_text, status, "
                "created_at, updated_at) VALUES ('LEGACY-QUOTE', 'legacy', 'OFFER_SELECTED', "
                ":now, :now) RETURNING id"
            ),
            {"now": now},
        )
        item_id = connection.scalar(
            text(
                "INSERT INTO enquiry_items (enquiry_id, line_no, request_type, "
                "quantity, exact_sku, status, created_at) VALUES (:enquiry_id, 1, "
                "'EXACT_SKU', 5, 'LEGACY-SKU', 'OFFER_SELECTED', :now) RETURNING id"
            ),
            {"enquiry_id": enquiry_id, "now": now},
        )
        imports = {}
        observations = {}
        for code in ("SUPPLIER_A", "SUPPLIER_B"):
            supplier_id = supplier_ids[code]
            import_id = connection.scalar(
                text(
                    "INSERT INTO supplier_imports "
                    "(supplier_id, original_filename, stored_path, file_sha256, status, "
                    "started_at, finished_at, created_at, is_current) "
                    "VALUES (:supplier_id, :filename, :path, :hash, 'COMPLETED', "
                    ":now, :now, :now, true) RETURNING id"
                ),
                {
                    "supplier_id": supplier_id,
                    "filename": f"{code}.xlsx",
                    "path": f"/{code}.xlsx",
                    "hash": ("b" if code == "SUPPLIER_A" else "c") * 64,
                    "now": now,
                },
            )
            imports[code] = import_id
            observations[code] = connection.scalar(
                text(
                    "INSERT INTO supplier_observations "
                    "(supplier_id, supplier_import_id, sku_raw, sku_normalized, "
                    "unit_cost_raw, unit_cost_thb, stock_raw, stock_qty, currency_raw, "
                    "currency_normalized, source_timestamp_raw, source_timestamp, "
                    "source_sheet, source_row, raw_values_json, is_valid, "
                    "validation_codes_json, observation_hash, imported_at) "
                    "VALUES (:supplier_id, :import_id, 'LEGACY-SKU', 'LEGACY-SKU', "
                    "'100', 100, '5', 5, 'THB', 'THB', '2026-09-01', "
                    "CAST(:now AS timestamptz), 'Offers', 2, "
                    "'{}'::jsonb, true, '[]'::jsonb, :hash, :now) RETURNING id"
                ),
                {
                    "supplier_id": supplier_id,
                    "import_id": import_id,
                    "now": now,
                    "hash": "d" * 64 if code == "SUPPLIER_A" else "e" * 64,
                },
            )
        comparison_id = connection.scalar(
            text(
                "INSERT INTO comparisons (enquiry_item_id, catalogue_version_id, "
                "evaluation_time, status, started_at, completed_at, created_at) "
                "VALUES (:item_id, :catalogue_id, :now, 'OFFER_SELECTED', :now, :now, :now) "
                "RETURNING id"
            ),
            {"item_id": item_id, "catalogue_id": catalogue_id, "now": now},
        )
        candidate_id = connection.scalar(
            text(
                "INSERT INTO comparison_candidates "
                "(comparison_id, catalogue_product_id, supplier_observation_id, "
                "sku_normalized, supplier_id, unit_cost_thb, stock_qty, source_timestamp, "
                "age_seconds, is_eligible, is_selected, rejection_codes_json, "
                "validation_details_json, rank_order, created_at) "
                "VALUES (:comparison_id, :product_id, :observation_id, 'LEGACY-SKU', "
                ":supplier_id, 100, 5, :now, 0, true, true, '[]'::jsonb, '{}'::jsonb, "
                "1, :now) RETURNING id"
            ),
            {
                "comparison_id": comparison_id,
                "product_id": product_id,
                "observation_id": observations["SUPPLIER_A"],
                "supplier_id": supplier_ids["SUPPLIER_A"],
                "now": now,
            },
        )
        connection.execute(
            text("UPDATE comparisons SET selected_candidate_id = :id WHERE id = :comparison_id"),
            {"id": candidate_id, "comparison_id": comparison_id},
        )
        quote_id = connection.scalar(
            text(
                "INSERT INTO quotations (quote_number, enquiry_id, created_at) "
                "VALUES ('QT-LEGACY', :enquiry_id, :now) RETURNING id"
            ),
            {"enquiry_id": enquiry_id, "now": now},
        )
        version_id = connection.scalar(
            text(
                "INSERT INTO quotation_versions "
                "(quotation_id, version_no, status, source_comparison_id, currency, "
                "selected_supplier_id, selected_sku, quantity, unit_supplier_cost_internal, "
                "unit_selling_price, line_total, content_hash, created_at) "
                "VALUES (:quote_id, 1, 'PENDING_APPROVAL', :comparison_id, 'THB', "
                ":supplier_id, 'LEGACY-SKU', 5, 100, 110, 550, :digest, :now) RETURNING id"
            ),
            {
                "quote_id": quote_id,
                "comparison_id": comparison_id,
                "supplier_id": supplier_ids["SUPPLIER_A"],
                "digest": "f" * 64,
                "now": now,
            },
        )
        connection.execute(
            text("UPDATE quotations SET current_version_id = :version_id WHERE id = :quote_id"),
            {"version_id": version_id, "quote_id": quote_id},
        )
        line_id = connection.scalar(
            text(
                "INSERT INTO quotation_lines "
                "(quotation_version_id, line_no, enquiry_item_id, catalogue_product_id, "
                "supplier_observation_id, sku, description, quantity, "
                "unit_supplier_cost_internal, unit_selling_price, line_total) "
                "VALUES (:version_id, 1, :item_id, :product_id, :observation_id, "
                "'LEGACY-SKU', 'Legacy item', 5, 100, 110, 550) RETURNING id"
            ),
            {
                "version_id": version_id,
                "item_id": item_id,
                "product_id": product_id,
                "observation_id": observations["SUPPLIER_A"],
            },
        )
    engine.dispose()

    command.upgrade(config, "head")
    migrated_engine = create_engine(TEST_URL)
    with migrated_engine.connect() as connection:
        allocation = connection.execute(
            text(
                "SELECT supplier_observation_id, quantity, unit_cost_thb "
                "FROM quotation_line_supplier_allocations WHERE quotation_line_id = :line_id"
            ),
            {"line_id": line_id},
        ).one()
        allocated_quantity = connection.scalar(
            text("SELECT allocated_quantity FROM comparison_candidates WHERE id = :id"),
            {"id": candidate_id},
        )
    migrated_engine.dispose()

    assert allocation == (observations["SUPPLIER_A"], 5, 100)
    assert allocated_quantity == 5
