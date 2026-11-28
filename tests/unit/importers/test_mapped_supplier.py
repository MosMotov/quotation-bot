from datetime import datetime
from decimal import Decimal

import pytest
from openpyxl import Workbook

from app.clock import BANGKOK
from app.importers.mapped_supplier import MappedSupplierImporter, inspect_tables, suggest_mapping

NOW = datetime(2026, 10, 21, 20, 0, tzinfo=BANGKOK)


def workbook(path, headers, rows, names=("Stock",)):
    book = Workbook()
    book.remove(book.active)
    for name in names:
        sheet = book.create_sheet(name)
        sheet.append(["Supplier price list"])
        sheet.append(headers)
        for row in rows:
            sheet.append(row)
    book.save(path)
    book.close()
    return path


def parsed(path):
    table = inspect_tables(path)[0]
    importer = MappedSupplierImporter("NEW", table, table["mapping"], NOW)
    return [importer.normalize(row) for row in importer.parse(path)]


def test_multiple_sheets_and_thai_columns_preserve_source_rows(tmp_path):
    path = workbook(tmp_path / "Thai.xlsx", ["รหัสสินค้า", "ชื่อสินค้า", "ราคาทุน", "คงเหลือ"],
                    [["0012", "Mouse", "฿1,234.565", "2,000"]], names=("Mouse", "Keyboard"))
    tables = inspect_tables(path)
    assert len(tables) == 1 and len(tables[0]["sheets"]) == 2
    rows = parsed(path)
    assert len(rows) == 2
    assert rows[0].sku_normalized == "0012" and rows[0].source_row == 3
    assert rows[0].unit_cost_thb == Decimal("1234.57") and rows[0].stock_qty == 2000
    assert rows[0].source_timestamp == NOW and "supplier date not supplied" in rows[0].source_timestamp_raw
    assert rows[0].raw_values["รหัสสินค้า"] == "0012" and rows[0].is_valid


def test_workbook_above_fifty_sheets_is_fully_inspected_and_parsed(tmp_path):
    names = tuple(f"Stock {index}" for index in range(75))
    path = workbook(tmp_path / "many-sheets.xlsx", ["SKU", "Cost", "Qty"], [["M185", 300, 2]], names=names)
    tables = inspect_tables(path)
    assert [sheet['name'] for sheet in tables[0]['sheets']] == list(names)
    rows = parsed(path)
    assert len(rows) == 75 and all(row.is_valid for row in rows)
    assert {row.source_sheet for row in rows} == set(names)


def test_operator_fixed_cost_imports_a_no_price_file_with_original_stock(tmp_path):
    path = workbook(tmp_path / 'no-price.xlsx', ['SKU', 'Description', 'Qty'],
        [['M185', 'Mouse', 5], ['M240', 'Bluetooth mouse', 7]])
    table = inspect_tables(path)[0]
    mapping = {**table['mapping'], 'cost': {'fixed_thb': '1000'}}
    importer = MappedSupplierImporter('NEW', table, mapping, NOW)
    rows = [importer.normalize(row) for row in importer.parse(path)]
    assert all(row.is_valid and row.unit_cost_thb == Decimal('1000') for row in rows)
    assert [row.stock_qty for row in rows] == [5, 7]
    assert 'operator-defined fixed THB' in rows[0].unit_cost_raw
    assert rows[0].raw_values == {'SKU': 'M185', 'Description': 'Mouse', 'Qty': 5}
    assert table['mapping']['cost'] is None


@pytest.mark.parametrize('value', [0, -1, 'NaN', 'Infinity', True, '0.001', '10000000000000000'])
def test_invalid_operator_fixed_cost_is_rejected(value):
    table = {'headers': ['SKU', 'Qty'], 'sheets': []}
    with pytest.raises(ValueError, match='ต้นทุนคงที่'):
        MappedSupplierImporter('NEW', table, {'sku': 0, 'stock': 1, 'cost': {'fixed_thb': value}}, NOW)


def test_csv_different_delimiter_multiline_and_source_currency(tmp_path):
    path = tmp_path / "dealer.csv"
    path.write_text('Item Code;Dealer Price;Qty Ready;Model Description;Money;Checked On\n'
                    'M185;THB 379;2;"Wireless\nmouse";THB;21/10/2026 09:30:00\n', encoding="utf-8-sig", newline="")
    row = parsed(path)[0]
    assert row.is_valid and row.description_raw == "Wireless\nmouse"
    assert row.unit_cost_thb == Decimal("379")
    assert row.source_timestamp.hour == 9 and row.source_timestamp.tzinfo


@pytest.mark.parametrize("price,stock,currency,code", [
    ("Call", 2, "THB", "INVALID_COST"), ("NaN", 2, "THB", "INVALID_COST"),
    ("0.001", 2, "THB", "INVALID_COST"), (300, "มีสินค้า", "THB", "INVALID_STOCK"),
    (300, 2.5, "THB", "INVALID_STOCK"), (300, -1, "THB", "INVALID_STOCK"),
    (300, 2, "USD", "NON_THB_CURRENCY"),
])
def test_missing_or_ambiguous_values_never_become_valid_quotes(tmp_path, price, stock, currency, code):
    row = parsed(workbook(tmp_path / "bad.xlsx", ["SKU", "Cost", "Qty", "Currency"], [["M185", price, stock, currency]]))[0]
    assert not row.is_valid and code in row.validation_codes


def test_ambiguous_price_headers_require_manual_mapping():
    mapping = suggest_mapping(["SKU", "Cost", "Dealer Price", "Qty"])
    assert mapping["cost"] is None
    table = {"headers": ["SKU", "Cost", "Dealer Price", "Qty"], "sheets": []}
    with pytest.raises(ValueError, match="คอลัมน์"):
        MappedSupplierImporter("NEW", table, mapping, NOW)


def test_empty_and_duplicate_headers_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        inspect_tables(workbook(tmp_path / "empty.xlsx", [], []))
    with pytest.raises(ValueError, match="ซ้ำ"):
        inspect_tables(workbook(tmp_path / "dupe.xlsx", ["SKU", "Cost", "Qty", "Qty"], [["M185", 300, 2, 2]]))


def test_selected_columns_must_not_overlap(tmp_path):
    table = inspect_tables(workbook(tmp_path / "price.xlsx", ["SKU", "Cost", "Qty"], [["M185", 300, 2]]))[0]
    with pytest.raises(ValueError, match="ซ้ำ"):
        MappedSupplierImporter("NEW", table, {**table["mapping"], "stock": 1}, NOW)


def test_csv_row_limit(tmp_path, monkeypatch):
    import app.importers.mapped_supplier as module
    monkeypatch.setattr(module, "MAX_ROWS", 2)
    path = tmp_path / "large.csv"
    path.write_text("SKU,Cost,Qty\nM1,300,2\nM2,400,3\nM3,500,4\n")
    with pytest.raises(ValueError, match="100,000"):
        parsed(path)
