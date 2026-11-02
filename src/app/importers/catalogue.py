from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.domain.schemas import CatalogueProductInput, RawCatalogueRow
from app.importers.base import WorkbookFormatError, catalogue_rows
from app.importers.normalization import normalize_sku, raw_text


def _optional_int(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, bool):
        raise WorkbookFormatError("catalogue integer field is invalid")
    parsed = int(value)
    if parsed < 0 or DecimalString(value) != str(parsed):
        raise WorkbookFormatError("catalogue integer field is invalid")
    return parsed


def DecimalString(value: Any) -> str:
    return str(value).strip().removesuffix(".0")


def _optional_decimal(value: Any) -> Decimal | None:
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, bool):
        raise WorkbookFormatError("catalogue decimal field is invalid")
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise WorkbookFormatError("catalogue decimal field is invalid") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise WorkbookFormatError("catalogue decimal field is invalid")
    return parsed.quantize(Decimal("0.1"))


def _attribute_key(header: str) -> str:
    normalized = unicodedata.normalize("NFKC", header.casefold())
    characters = [
        character
        if character.isalnum() or unicodedata.category(character).startswith("M")
        else "_"
        for character in normalized
    ]
    return re.sub(r"_+", "_", "".join(characters)).strip("_")


def _clean_text(value: Any) -> str | None:
    text = raw_text(value)
    if text is None:
        return None
    cleaned = " ".join(text.split())
    return cleaned or None


LIFECYCLES = {
    "active": "Active",
    "end of sale": "End of sale",
    "end-of-sale": "End of sale",
    "discontinued": "Discontinued",
}


class CatalogueImporter:
    sheet_name = "Products"
    headers = (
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
    )
    optional_headers = (
        "Manufacturer part number",
        "Product name",
        "Unit of measure",
        "Screen size inches",
    )

    def parse(self, path: Path) -> Iterator[RawCatalogueRow]:
        return catalogue_rows(path, self.sheet_name, self.headers)

    def normalize(self, row: RawCatalogueRow) -> CatalogueProductInput:
        values = row.values
        category = (raw_text(values.get("Category")) or "").strip()
        lifecycle_raw = (raw_text(values.get("Lifecycle")) or "").strip()
        lifecycle = LIFECYCLES.get(lifecycle_raw.casefold())
        if not category or not lifecycle_raw:
            raise WorkbookFormatError("catalogue category and lifecycle are required")
        if lifecycle is None:
            raise WorkbookFormatError(f"unsupported catalogue lifecycle: {lifecycle_raw}")
        installed_ram_gb = _optional_int(values.get("Installed RAM GB"))
        max_ram_gb = _optional_int(values.get("Max RAM GB"))
        if (
            installed_ram_gb is not None
            and max_ram_gb is not None
            and max_ram_gb < installed_ram_gb
        ):
            raise WorkbookFormatError("catalogue max RAM cannot be below installed RAM")
        brand = _clean_text(values.get("Brand"))
        model = _clean_text(values.get("Model"))
        product_name = _clean_text(values.get("Product name"))
        if product_name is None:
            product_name = " ".join(
                value.strip() for value in (brand, model) if value and value.strip()
            ) or None
        unit_of_measure = (
            _clean_text(values.get("Unit of measure")) or "unit"
        ).casefold()
        known_headers = {*self.headers, *self.optional_headers}
        attributes: dict[str, Any] = {}
        for header, value in values.items():
            if header in known_headers or value is None or str(value).strip() == "":
                continue
            key = _attribute_key(header)
            if not key or key in attributes:
                raise WorkbookFormatError(
                    f"duplicate normalized catalogue attribute: {header}"
                )
            raw_value = row.raw_values[header]
            attributes[key] = (
                raw_value.strip() if isinstance(raw_value, str) else raw_value
            )
        return CatalogueProductInput(
            sku_raw=raw_text(values.get("SKU")) or "",
            sku_normalized=normalize_sku(values.get("SKU")),
            manufacturer_part_number=_clean_text(
                values.get("Manufacturer part number")
            ),
            product_name=product_name,
            unit_of_measure=unit_of_measure,
            brand=brand,
            model=model,
            category=category,
            cpu_family=_clean_text(values.get("CPU family")),
            installed_ram_gb=installed_ram_gb,
            max_ram_gb=max_ram_gb,
            ssd_gb=_optional_int(values.get("SSD GB")),
            os_edition=_clean_text(values.get("OS edition")),
            included_warranty_years=_optional_int(
                values.get("Included warranty years")
            ),
            screen_size_inches=_optional_decimal(values.get("Screen size inches")),
            lifecycle=lifecycle,
            notes=_clean_text(values.get("Notes")),
            attributes=attributes,
            attribute_schema_version=1,
            source_sheet=row.source_sheet,
            source_row=row.source_row,
            raw_values=row.raw_values,
        )
