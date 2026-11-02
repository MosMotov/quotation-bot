from __future__ import annotations

from typing import Protocol

from app.importers.suppliers import SupplierAImporter, SupplierBImporter


class SupplierAdapter(Protocol):
    supplier_code: str
    importer_key: str


class ImporterRegistry:
    def __init__(self) -> None:
        self._by_code: dict[str, SupplierAdapter] = {}

    def register(self, importer: SupplierAdapter) -> None:
        if importer.supplier_code in self._by_code:
            raise ValueError(f"duplicate supplier importer: {importer.supplier_code}")
        self._by_code[importer.supplier_code] = importer

    def get(self, supplier_code: str) -> SupplierAdapter:
        try:
            return self._by_code[supplier_code]
        except KeyError as exc:
            raise KeyError(f"unknown supplier importer: {supplier_code}") from exc


def default_registry() -> ImporterRegistry:
    registry = ImporterRegistry()
    registry.register(SupplierAImporter())
    registry.register(SupplierBImporter())
    return registry
