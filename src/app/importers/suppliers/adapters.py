from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

from app.domain.schemas import RawSupplierRow, SupplierObservationInput
from app.importers.base import supplier_rows
from app.importers.normalization import (
    ParseError,
    normalize_currency,
    normalize_sku,
    observation_hash,
    parse_stock,
    parse_supplier_a_price,
    parse_supplier_a_timestamp,
    parse_supplier_b_price,
    parse_supplier_b_timestamp,
    raw_text,
)


def _normalize(
    row: RawSupplierRow,
    mapping: dict[str, str],
    price_parser: Callable[[Any], Decimal],
    timestamp_parser: Callable[[Any], datetime],
) -> SupplierObservationInput:
    values = row.values
    codes: list[str] = []
    try:
        sku = normalize_sku(values.get(mapping["sku"]))
    except ParseError as exc:
        sku, codes = "", [exc.code]
    try:
        cost = price_parser(values.get(mapping["cost"]))
    except ParseError as exc:
        cost = None
        codes.append(exc.code)
    try:
        stock = parse_stock(values.get(mapping["stock"]))
    except ParseError as exc:
        stock = None
        codes.append(exc.code)
    try:
        timestamp = timestamp_parser(values.get(mapping["timestamp"]))
    except ParseError as exc:
        timestamp = None
        codes.append(exc.code)
    currency = normalize_currency(values.get(mapping["currency"]))
    location = raw_text(values.get(mapping["location"]))
    meaning = {
        "sku_normalized": sku,
        "unit_cost_thb": cost,
        "stock_qty": stock,
        "currency_normalized": currency,
        "source_timestamp": timestamp,
        "location": location,
    }
    return SupplierObservationInput(
        sku_raw=raw_text(values.get(mapping["sku"])) or "",
        sku_normalized=sku,
        description_raw=raw_text(values.get(mapping["description"])),
        unit_cost_raw=raw_text(values.get(mapping["cost"])),
        unit_cost_thb=cost,
        stock_raw=raw_text(values.get(mapping["stock"])),
        stock_qty=stock,
        currency_raw=raw_text(values.get(mapping["currency"])),
        currency_normalized=currency,
        source_timestamp_raw=raw_text(values.get(mapping["timestamp"])),
        source_timestamp=timestamp,
        location_raw=location,
        source_sheet=row.source_sheet,
        source_row=row.source_row,
        raw_values=row.raw_values,
        is_valid=not codes,
        validation_codes=list(dict.fromkeys(codes)),
        observation_hash=observation_hash(meaning),
    )


class SupplierAImporter:
    supplier_code = "SUPPLIER_A"
    importer_key = "supplier_a"
    sheet_name = "Stock Price"
    headers = (
        "SKU",
        "Description",
        "Cost_THB",
        "Available_Qty",
        "Currency",
        "Updated_At",
        "Warehouse",
    )
    mapping: ClassVar[dict[str, str]] = {
        "sku": "SKU",
        "description": "Description",
        "cost": "Cost_THB",
        "stock": "Available_Qty",
        "currency": "Currency",
        "timestamp": "Updated_At",
        "location": "Warehouse",
    }

    def parse(self, path: Path) -> Iterator[RawSupplierRow]:
        return supplier_rows(path, self.sheet_name, self.headers)

    def normalize(self, row: RawSupplierRow) -> SupplierObservationInput:
        return _normalize(
            row, self.mapping, parse_supplier_a_price, parse_supplier_a_timestamp
        )


class SupplierBImporter:
    supplier_code = "SUPPLIER_B"
    importer_key = "supplier_b"
    sheet_name = "Dealer List"
    headers = (
        "Item Code",
        "Model Description",
        "Dealer Price",
        "Qty Ready",
        "Money",
        "Checked On",
        "Ship From",
    )
    mapping: ClassVar[dict[str, str]] = {
        "sku": "Item Code",
        "description": "Model Description",
        "cost": "Dealer Price",
        "stock": "Qty Ready",
        "currency": "Money",
        "timestamp": "Checked On",
        "location": "Ship From",
    }

    def parse(self, path: Path) -> Iterator[RawSupplierRow]:
        return supplier_rows(path, self.sheet_name, self.headers)

    def normalize(self, row: RawSupplierRow) -> SupplierObservationInput:
        return _normalize(
            row, self.mapping, parse_supplier_b_price, parse_supplier_b_timestamp
        )
