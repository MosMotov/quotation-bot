from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.clock import FixedTrialClock
from app.domain.enums import ConflictStatus, ImportStatus
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.models import (
    CatalogueProduct,
    CatalogueVersion,
    SupplierImport,
    SupplierObservation,
    SupplierObservationConflict,
    WorkflowEvent,
)
from app.services.imports import CatalogueImportService, SupplierImportService
from tests.fixtures.workbooks import (
    catalogue_workbook,
    supplier_a_workbook,
    supplier_b_workbook,
)

SAMPLE_INPUTS = Path(__file__).parents[2] / "docs" / "Sample" / "02_Input_Data"


def test_catalogue_import_persists_normalized_raw_and_lineage(
    postgres_session_factory, tmp_path: Path
) -> None:
    path = catalogue_workbook(tmp_path / "catalogue.xlsx")
    result = CatalogueImportService(
        postgres_session_factory, FixedTrialClock(), CatalogueImporter()
    ).import_file(path)
    with postgres_session_factory() as session:
        product = session.scalar(select(CatalogueProduct))
        assert product is not None
        assert result.status == ImportStatus.COMPLETED
        assert product.source_sheet == "Products"
        assert product.source_row == 7
        assert product.sku_raw == " trial-at14-u7-32-512-p3 "
        assert product.sku_normalized == "TRIAL-AT14-U7-32-512-P3"


def test_catalogue_import_persists_commercial_and_flexible_product_fields(
    postgres_session_factory, tmp_path: Path
) -> None:
    path = catalogue_workbook(
        tmp_path / "catalogue.xlsx",
        extra_columns={
            "Manufacturer part number": "MPN-AT14-001",
            "Product name": "Trial AT14 Business Notebook",
            "Unit of measure": "piece",
            "Screen size inches": "14.0",
            "GPU model": "Integrated G7",
        },
    )

    CatalogueImportService(
        postgres_session_factory, FixedTrialClock(), CatalogueImporter()
    ).import_file(path)

    with postgres_session_factory() as session:
        product = session.scalar(select(CatalogueProduct))
        assert product is not None
        assert product.manufacturer_part_number == "MPN-AT14-001"
        assert product.product_name == "Trial AT14 Business Notebook"
        assert product.unit_of_measure == "piece"
        assert str(product.screen_size_inches) == "14.0"
        assert product.attributes_json == {"gpu_model": "Integrated G7"}
        assert product.attribute_schema_version == 1


def test_new_catalogue_version_becomes_current_and_closes_previous_version(
    postgres_session_factory, tmp_path: Path
) -> None:
    service = CatalogueImportService(
        postgres_session_factory, FixedTrialClock(), CatalogueImporter()
    )
    service.import_file(
        catalogue_workbook(tmp_path / "first.xlsx", metadata="first", model="AT14")
    )
    service.import_file(
        catalogue_workbook(tmp_path / "second.xlsx", metadata="second", model="AT15")
    )

    with postgres_session_factory() as session:
        versions = session.scalars(
            select(CatalogueVersion).order_by(CatalogueVersion.id)
        ).all()

    assert [version.is_current for version in versions] == [False, True]
    assert versions[0].effective_to == versions[1].effective_from
    assert versions[1].published_at == versions[1].effective_from


def test_database_rejects_impossible_catalogue_product_values(
    postgres_session_factory, tmp_path: Path
) -> None:
    CatalogueImportService(
        postgres_session_factory, FixedTrialClock(), CatalogueImporter()
    ).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))

    with postgres_session_factory() as session:
        product = session.scalar(select(CatalogueProduct))
        assert product is not None
        product.max_ram_gb = 1
        with pytest.raises(IntegrityError):
            session.commit()

    with postgres_session_factory() as session:
        product = session.scalar(select(CatalogueProduct))
        assert product is not None
        product.category = ""
        with pytest.raises(IntegrityError):
            session.commit()

    with postgres_session_factory() as session, pytest.raises(IntegrityError):
        session.execute(
            text("UPDATE catalogue_products SET attributes_json = '[]'::jsonb")
        )
        session.commit()


def test_supplier_a_and_b_import_with_raw_and_normalized_values(
    postgres_session_factory, tmp_path: Path
) -> None:
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    result_a = service.import_file(
        "SUPPLIER_A", supplier_a_workbook(tmp_path / "a.xlsx")
    )
    result_b = service.import_file(
        "SUPPLIER_B", supplier_b_workbook(tmp_path / "b.xlsx")
    )
    with postgres_session_factory() as session:
        rows = session.scalars(
            select(SupplierObservation).order_by(SupplierObservation.supplier_id)
        ).all()
        assert (result_a.rows_inserted, result_b.rows_inserted) == (1, 1)
        assert len(rows) == 2
        assert rows[0].source_row == 7
        assert rows[1].stock_qty is None
        assert rows[1].unit_cost_raw == "THB 28,400.00"


def test_identical_file_does_not_duplicate_observations(
    postgres_session_factory, tmp_path: Path
) -> None:
    path = supplier_a_workbook(tmp_path / "a.xlsx")
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    first = service.import_file("SUPPLIER_A", path)
    second = service.import_file("SUPPLIER_A", path)
    with postgres_session_factory() as session:
        count = session.scalar(select(func.count()).select_from(SupplierObservation))
        import_count = session.scalar(select(func.count()).select_from(SupplierImport))
        current_count = session.scalar(
            select(func.count())
            .select_from(SupplierImport)
            .where(SupplierImport.is_current.is_(True))
        )
    assert first.rows_inserted == 1
    assert second.status == ImportStatus.DUPLICATE
    assert second.duplicate_of_import_id == first.import_id
    assert count == 1
    assert import_count == 1
    assert current_count == 1


def test_repacked_file_publishes_a_new_snapshot_with_same_observation(
    postgres_session_factory, tmp_path: Path
) -> None:
    first_path = supplier_a_workbook(tmp_path / "a1.xlsx", metadata="first")
    second_path = supplier_a_workbook(tmp_path / "a2.xlsx", metadata="second")
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    service.import_file("SUPPLIER_A", first_path)
    second = service.import_file("SUPPLIER_A", second_path)
    with postgres_session_factory() as session:
        rows = session.scalars(
            select(SupplierObservation).order_by(SupplierObservation.id)
        ).all()
        imports = session.scalars(
            select(SupplierImport).order_by(SupplierImport.id)
        ).all()
    assert second.rows_duplicate == 0
    assert second.rows_inserted == 1
    assert len(rows) == 2
    assert [record.is_current for record in imports] == [False, True]


def test_changed_values_at_same_timestamp_are_published_in_new_snapshot(
    postgres_session_factory, tmp_path: Path
) -> None:
    first_path = supplier_a_workbook(tmp_path / "a1.xlsx", cost=28000)
    changed_path = supplier_a_workbook(tmp_path / "a2.xlsx", cost=28500)
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    service.import_file("SUPPLIER_A", first_path)
    changed = service.import_file("SUPPLIER_A", changed_path)
    with postgres_session_factory() as session:
        rows = session.scalars(
            select(SupplierObservation).order_by(SupplierObservation.id)
        ).all()
        conflict_count = session.scalar(
            select(func.count()).select_from(SupplierObservationConflict)
        )
    assert changed.rows_conflict == 0
    assert len(rows) == 2
    assert [row.unit_cost_thb for row in rows] == [28000, 28500]
    assert conflict_count == 0


def test_snapshot_replacement_removes_omitted_skus_but_keeps_history(
    postgres_session_factory, tmp_path: Path
) -> None:
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    service.import_file(
        "SUPPLIER_A",
        supplier_a_workbook(tmp_path / "first.xlsx", sku="SKU-OLD"),
    )
    second = service.import_file(
        "SUPPLIER_A",
        supplier_a_workbook(tmp_path / "second.xlsx", sku="SKU-NEW", cost=29000),
    )

    with postgres_session_factory() as session:
        current = session.scalars(
            select(SupplierObservation)
            .join(SupplierImport, SupplierImport.id == SupplierObservation.supplier_import_id)
            .where(SupplierImport.is_current.is_(True))
        ).all()
        history = session.scalars(select(SupplierObservation)).all()
        imports = session.scalars(select(SupplierImport).order_by(SupplierImport.id)).all()

    assert second.status == ImportStatus.COMPLETED
    assert len(history) == 2
    assert [row.sku_normalized for row in current] == ["SKU-NEW"]
    assert [record.is_current for record in imports] == [False, True]


def test_archived_checksum_reactivates_snapshot_and_current_checksum_is_noop(
    postgres_session_factory, tmp_path: Path
) -> None:
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    first_path = supplier_a_workbook(tmp_path / "first.xlsx", sku="SKU-OLD")
    second_path = supplier_a_workbook(tmp_path / "second.xlsx", sku="SKU-NEW")
    first = service.import_file("SUPPLIER_A", first_path)
    service.import_file("SUPPLIER_A", second_path)
    reactivated = service.import_file("SUPPLIER_A", first_path)
    repeated = service.import_file("SUPPLIER_A", first_path)

    with postgres_session_factory() as session:
        imports = session.scalars(select(SupplierImport).order_by(SupplierImport.id)).all()
        current = [record for record in imports if record.is_current]
        events = session.scalars(
            select(WorkflowEvent).where(
                WorkflowEvent.event_type == "SUPPLIER_SNAPSHOT_REACTIVATED"
            )
        ).all()

    assert reactivated.status == ImportStatus.DUPLICATE
    assert reactivated.import_id == first.import_id
    assert repeated.status == ImportStatus.DUPLICATE
    assert len(imports) == 2
    assert [record.id for record in current] == [first.import_id]
    assert len(events) == 1


def test_duplicate_and_conflicting_rows_are_scoped_to_one_snapshot(
    postgres_session_factory, tmp_path: Path
) -> None:
    from openpyxl import load_workbook

    duplicate_path = supplier_a_workbook(tmp_path / "duplicate.xlsx")
    workbook = load_workbook(duplicate_path)
    sheet = workbook["Stock Price"]
    row = [sheet.cell(7, column).value for column in range(1, 8)]
    sheet.append(row)
    workbook.save(duplicate_path)
    conflict_path = supplier_a_workbook(tmp_path / "conflict.xlsx")
    workbook = load_workbook(conflict_path)
    sheet = workbook["Stock Price"]
    row = [sheet.cell(7, column).value for column in range(1, 8)]
    row[2] = 28500
    sheet.append(row)
    workbook.save(conflict_path)
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )

    duplicate = service.import_file("SUPPLIER_A", duplicate_path)
    conflict = service.import_file("SUPPLIER_A", conflict_path)

    with postgres_session_factory() as session:
        rows = session.scalars(select(SupplierObservation)).all()
        conflicts = session.scalars(select(SupplierObservationConflict)).all()
    assert duplicate.rows_duplicate == 1
    assert duplicate.rows_inserted == 1
    assert conflict.rows_conflict == 1
    assert conflict.rows_inserted == 1
    assert len(rows) == 2
    assert len(conflicts) == 1
    assert conflicts[0].incoming_import_id == conflict.import_id


def test_failed_parse_keeps_previous_snapshot_current(
    postgres_session_factory, tmp_path: Path
) -> None:
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    first = service.import_file(
        "SUPPLIER_A", supplier_a_workbook(tmp_path / "first.xlsx")
    )
    invalid = tmp_path / "broken.xlsx"
    invalid.write_bytes(b"not a workbook")

    with pytest.raises(Exception):
        service.import_file("SUPPLIER_A", invalid)

    with postgres_session_factory() as session:
        current = session.scalar(
            select(SupplierImport).where(SupplierImport.is_current.is_(True))
        )
        failed = session.scalar(
            select(SupplierImport).where(SupplierImport.status == ImportStatus.FAILED)
        )
    assert current.id == first.import_id
    assert failed is not None
    assert failed.is_current is False


def test_concurrent_imports_leave_exactly_one_current_snapshot(
    postgres_session_factory, tmp_path: Path
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    paths = [
        supplier_a_workbook(tmp_path / "first.xlsx", sku="SKU-FIRST"),
        supplier_a_workbook(tmp_path / "second.xlsx", sku="SKU-SECOND", cost=30000),
    ]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(lambda path: service.import_file("SUPPLIER_A", path), paths)
        )

    with postgres_session_factory() as session:
        current = session.scalars(
            select(SupplierImport).where(SupplierImport.is_current.is_(True))
        ).all()
    assert all(result.status == ImportStatus.COMPLETED for result in results)
    assert len(current) == 1


def test_invalid_price_is_retained_as_invalid_source_evidence(
    postgres_session_factory, tmp_path: Path
) -> None:
    path = supplier_a_workbook(tmp_path / "invalid.xlsx", cost=0)
    service = SupplierImportService(
        postgres_session_factory, FixedTrialClock(), default_registry()
    )
    result = service.import_file("SUPPLIER_A", path)
    with postgres_session_factory() as session:
        observation = session.scalar(select(SupplierObservation))
    assert result.rows_invalid == 1
    assert result.rows_inserted == 1
    assert result.errors[0].source_row == 7
    assert result.errors[0].codes == ["INVALID_PRICE"]
    assert observation is not None
    assert observation.is_valid is False
    assert observation.unit_cost_thb is None
    assert observation.validation_codes_json == ["INVALID_PRICE"]


