from decimal import Decimal

import pytest

from app.importers.base import SupplierImporter, WorkbookFormatError
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import ImporterRegistry
from app.importers.suppliers import SupplierAImporter, SupplierBImporter
from tests.fixtures.workbooks import (
    CATALOGUE_HEADERS,
    catalogue_workbook,
    supplier_a_workbook,
    supplier_b_workbook,
)


def test_supplier_a_skips_metadata_and_preserves_lineage(tmp_path) -> None:
    path = supplier_a_workbook(tmp_path / "a.xlsx")
    importer = SupplierAImporter()
    raw = next(importer.parse(path))
    row = importer.normalize(raw)
    assert raw.source_row == 7
    assert row.sku_normalized == "TRIAL-AT14-U7-32-512-P3"
    assert row.unit_cost_thb == Decimal("28000.00")
    assert row.raw_values["SKU"] == " trial-at14-u7-32-512-p3 "


def test_supplier_b_parses_text_formats_and_unknown_stock(tmp_path) -> None:
    path = supplier_b_workbook(tmp_path / "b.xlsx")
    importer = SupplierBImporter()
    row = importer.normalize(next(importer.parse(path)))
    assert row.unit_cost_thb == Decimal("28400.00")
    assert row.stock_qty is None
    assert row.currency_normalized == "THB"
    assert row.source_timestamp.isoformat() == "2026-09-18T09:00:00+07:00"


def test_catalogue_starts_at_row_7_and_keeps_structured_fields(tmp_path) -> None:
    path = catalogue_workbook(tmp_path / "catalogue.xlsx")
    importer = CatalogueImporter()
    row = importer.normalize(next(importer.parse(path)))
    assert row.source_row == 7
    assert row.installed_ram_gb == 32
    assert row.included_warranty_years == 3
    assert row.sku_normalized == "TRIAL-AT14-U7-32-512-P3"


def test_catalogue_imports_commercial_fields_screen_and_flexible_attributes(
    tmp_path,
) -> None:
    path = catalogue_workbook(
        tmp_path / "catalogue.xlsx",
        extra_columns={
            "Manufacturer part number": "MPN-AT14-001",
            "Product name": "Trial AT14 Business Notebook",
            "Unit of measure": " Piece ",
            "Screen size inches": "14.0",
            "GPU model": " Integrated G7 ",
            "สี": "ดำ",
        },
    )

    row = CatalogueImporter().normalize(next(CatalogueImporter().parse(path)))

    assert row.manufacturer_part_number == "MPN-AT14-001"
    assert row.product_name == "Trial AT14 Business Notebook"
    assert row.unit_of_measure == "piece"
    assert row.screen_size_inches == Decimal("14.0")
    assert row.attribute_schema_version == 1
    assert row.attributes == {"gpu_model": "Integrated G7", "สี": "ดำ"}


def test_catalogue_canonicalizes_controlled_lifecycle_and_display_text(tmp_path) -> None:
    path = catalogue_workbook(
        tmp_path / "catalogue.xlsx",
        category="  Notebook  ",
        lifecycle=" active ",
    )

    row = CatalogueImporter().normalize(next(CatalogueImporter().parse(path)))

    assert row.category == "Notebook"
    assert row.lifecycle == "Active"


def test_blank_optional_unit_uses_unit_default(tmp_path) -> None:
    path = catalogue_workbook(
        tmp_path / "catalogue.xlsx",
        extra_columns={"Unit of measure": "   "},
    )

    row = CatalogueImporter().normalize(next(CatalogueImporter().parse(path)))

    assert row.unit_of_measure == "unit"


def test_catalogue_rejects_impossible_ram_configuration(tmp_path) -> None:
    path = catalogue_workbook(
        tmp_path / "catalogue.xlsx", installed_ram_gb=64, max_ram_gb=32
    )

    with pytest.raises(WorkbookFormatError, match="max RAM"):
        CatalogueImporter().normalize(next(CatalogueImporter().parse(path)))


def test_missing_required_header_fails_before_rows(tmp_path) -> None:
    from openpyxl import Workbook

    path = tmp_path / "broken.xlsx"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Products"
    worksheet.cell(6, 1, CATALOGUE_HEADERS[0])
    workbook.save(path)
    with pytest.raises(WorkbookFormatError, match="missing headers"):
        list(CatalogueImporter().parse(path))


def test_registry_rejects_duplicate_supplier_code() -> None:
    registry = ImporterRegistry()
    registry.register(SupplierAImporter())
    with pytest.raises(ValueError, match="duplicate supplier importer"):
        registry.register(SupplierAImporter())


def test_supplier_adapters_implement_importer_protocol() -> None:
    assert isinstance(SupplierAImporter(), SupplierImporter)
    assert isinstance(SupplierBImporter(), SupplierImporter)
