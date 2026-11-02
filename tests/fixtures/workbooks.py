from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook

SUPPLIER_A_HEADERS = [
    "SKU",
    "Description",
    "Cost_THB",
    "Available_Qty",
    "Currency",
    "Updated_At",
    "Warehouse",
]
SUPPLIER_B_HEADERS = [
    "Item Code",
    "Model Description",
    "Dealer Price",
    "Qty Ready",
    "Money",
    "Checked On",
    "Ship From",
]
CATALOGUE_HEADERS = [
    "SKU",
    "Brand",
    "Model",
    "Category",
    "CPU family",
    "Installed RAM GB",
    "Max RAM GB",
    "SSD GB",
    "OS edition",
    "Included warranty years",
    "Lifecycle",
    "Notes",
]


def _build(
    path: Path,
    sheet: str,
    headers: list[str],
    rows: list[list[Any]],
    metadata: str = "fixture",
) -> Path:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = sheet
    for row_number in range(1, 5):
        worksheet.cell(row_number, 1, f"{metadata}-{row_number}")
    worksheet.append([])
    worksheet.append(headers)
    for row in rows:
        worksheet.append(row)
    workbook.save(path)
    return path


def supplier_a_workbook(
    path: Path,
    *,
    cost: Any = 28000,
    stock: Any = 12,
    sku: str = " trial-at14-u7-32-512-p3 ",
    source_timestamp: datetime = datetime(2026, 9, 18, 9, 0, 0),
    metadata: str = "fixture",
) -> Path:
    return _build(
        path,
        "Stock Price",
        SUPPLIER_A_HEADERS,
        [
            [
                sku,
                "Business notebook",
                cost,
                stock,
                "THB",
                source_timestamp,  # noqa: DTZ001 - Excel source is intentionally naive Bangkok local time
                "Bangkok",
            ]
        ],
        metadata,
    )


def supplier_b_workbook(
    path: Path,
    *,
    cost: Any = "THB 28,400.00",
    stock: Any = "-",
    metadata: str = "fixture",
) -> Path:
    return _build(
        path,
        "Dealer List",
        SUPPLIER_B_HEADERS,
        [
            [
                "TRIAL-AT14-U7-32-512-P3",
                "Business notebook",
                cost,
                stock,
                " thb ",
                "18/09/2026 09:00:00",
                "BKK",
            ]
        ],
        metadata,
    )


def catalogue_workbook(
    path: Path,
    *,
    metadata: str = "fixture",
    sku: str = " trial-at14-u7-32-512-p3 ",
    model: str = "AT14",
    category: str = "Notebook",
    lifecycle: str = "Active",
    installed_ram_gb: Any = 32,
    max_ram_gb: Any = 64,
    ssd_gb: Any = 512,
    extra_columns: dict[str, Any] | None = None,
) -> Path:
    extra_columns = extra_columns or {}
    return _build(
        path,
        "Products",
        [*CATALOGUE_HEADERS, *extra_columns],
        [
            [
                sku,
                "Trial",
                model,
                category,
                "Core Ultra 7",
                installed_ram_gb,
                max_ram_gb,
                ssd_gb,
                "Windows 11 Pro",
                3,
                lifecycle,
                "structured fields are authoritative",
                *extra_columns.values(),
            ]
        ],
        metadata,
    )
