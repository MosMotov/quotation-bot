from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from openpyxl import load_workbook

from app.domain.schemas import RawCatalogueRow, RawSupplierRow, SupplierObservationInput
from app.importers.normalization import json_safe


class WorkbookFormatError(ValueError):
    pass


@runtime_checkable
class SupplierImporter(Protocol):
    supplier_code: str
    importer_key: str

    def parse(self, path: Path) -> Iterator[RawSupplierRow]: ...

    def normalize(self, row: RawSupplierRow) -> SupplierObservationInput: ...


def iter_records(
    path: Path, sheet_name: str, required_headers: tuple[str, ...]
) -> Iterator[tuple[int, dict[str, Any], dict[str, Any]]]:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name not in workbook.sheetnames:
            raise WorkbookFormatError(f"missing sheet: {sheet_name}")
        worksheet = workbook[sheet_name]
        header_values = [
            cell.value for cell in next(worksheet.iter_rows(min_row=6, max_row=6))
        ]
        headers = [
            str(value).strip() if value is not None else "" for value in header_values
        ]
        counts = Counter(header for header in headers if header)
        duplicates = sorted(header for header, count in counts.items() if count > 1)
        if duplicates:
            raise WorkbookFormatError(f"duplicate headers: {', '.join(duplicates)}")
        missing = [header for header in required_headers if header not in headers]
        if missing:
            raise WorkbookFormatError(f"missing headers: {', '.join(missing)}")
        for row_number, cells in enumerate(
            worksheet.iter_rows(min_row=7, values_only=True), start=7
        ):
            values = {
                header: value
                for header, value in zip(headers, cells, strict=False)
                if header
            }
            if not any(
                value is not None and str(value).strip() for value in values.values()
            ):
                continue
            yield row_number, values, json_safe(values)
    finally:
        workbook.close()


def supplier_rows(
    path: Path, sheet_name: str, headers: tuple[str, ...]
) -> Iterator[RawSupplierRow]:
    for row_number, values, raw_values in iter_records(path, sheet_name, headers):
        yield RawSupplierRow(
            values=values,
            raw_values=raw_values,
            source_sheet=sheet_name,
            source_row=row_number,
        )


def catalogue_rows(
    path: Path, sheet_name: str, headers: tuple[str, ...]
) -> Iterator[RawCatalogueRow]:
    for row_number, values, raw_values in iter_records(path, sheet_name, headers):
        yield RawCatalogueRow(
            values=values,
            raw_values=raw_values,
            source_sheet=sheet_name,
            source_row=row_number,
        )
