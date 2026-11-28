from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp
from uuid import uuid4
from weakref import finalize

from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.domain.schemas import ImportResult
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import ImporterRegistry
from app.persistence.models import AuditEvent
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.jobs import DurableJobQueue

MAX_UPLOAD_BYTES = 20 * 1024 * 1024

@dataclass(frozen=True, slots=True)
class ImportPreview:
    token: str
    supplier_code: str
    filename: str
    rows_seen: int
    rows_valid: int
    rows_invalid: int
    sample_rows: list[dict[str, object]]
    errors: list[dict[str, object]]


@dataclass(slots=True)
class _PendingImport:
    supplier_code: str
    filename: str
    path: Path


class WebImportService:
    def __init__(
        self,
        factory: sessionmaker[Session],
        clock: Clock,
        registry: ImporterRegistry,
    ) -> None:
        self.factory, self.clock, self.registry = factory, clock, registry
        self._temporary = Path(mkdtemp(prefix="quotation-previews-"))
        self._cleanup = finalize(self, rmtree, self._temporary, True)
        self._pending: dict[str, _PendingImport] = {}

    def close(self) -> None:
        self._cleanup()

    def preview_supplier(
        self, supplier_code: str, filename: str, content: bytes
    ) -> ImportPreview:
        self._validate_upload(filename, content)
        importer = self.registry.get(supplier_code)
        token = uuid4().hex
        safe_filename = Path(filename).name
        preview_dir = self._temporary / token
        preview_dir.mkdir()
        path = preview_dir / safe_filename
        try:
            path.write_bytes(content)
            rows = [importer.normalize(raw) for raw in importer.parse(path)]  # type: ignore[attr-defined]
        except Exception:
            rmtree(preview_dir)
            raise
        sample = [
            {
                "row": row.source_row,
                "sku": row.sku_normalized,
                "cost": row.unit_cost_thb,
                "stock": row.stock_qty,
                "timestamp": row.source_timestamp,
                "valid": row.is_valid,
            }
            for row in rows[:10]
        ]
        errors = [
            {"row": row.source_row, "codes": row.validation_codes}
            for row in rows
            if not row.is_valid
        ]
        self._pending[token] = _PendingImport(supplier_code, safe_filename, path)
        return ImportPreview(
            token=token,
            supplier_code=supplier_code,
            filename=safe_filename,
            rows_seen=len(rows),
            rows_valid=sum(row.is_valid for row in rows),
            rows_invalid=sum(not row.is_valid for row in rows),
            sample_rows=sample,
            errors=errors,
        )

    def confirm(self, token: str) -> ImportResult:
        pending = self._pending.pop(token, None)
        if pending is None:
            raise KeyError("preview token is missing or already confirmed")
        try:
            result = SupplierImportService(
                self.factory, self.clock, self.registry, research_queue=DurableJobQueue(self.factory, self.clock)
            ).import_file(pending.supplier_code, pending.path)
            self._audit("SUPPLIER_IMPORT", result.import_id, result.model_dump(mode="json"))
        except Exception:
            self._pending[token] = pending
            raise
        pending.path.unlink(missing_ok=True)
        pending.path.parent.rmdir()
        return result

    def import_catalogue(self, filename: str, content: bytes) -> ImportResult:
        self._validate_upload(filename, content)
        token = uuid4().hex
        import_dir = self._temporary / token
        import_dir.mkdir()
        path = import_dir / Path(filename).name
        path.write_bytes(content)
        try:
            result = CatalogueImportService(
                self.factory, self.clock, CatalogueImporter(), research_queue=DurableJobQueue(self.factory, self.clock)
            ).import_file(path)
            self._audit(
                "CATALOGUE_IMPORT", result.import_id, result.model_dump(mode="json")
            )
            return result
        finally:
            path.unlink(missing_ok=True)
            import_dir.rmdir()

    def _audit(self, action: str, entity_id: int, after: dict[str, object]) -> None:
        with self.factory.begin() as session:
            session.add(
                AuditEvent(
                    entity_type=action,
                    entity_id=entity_id,
                    action=action,
                    actor_type="LOCAL_WEB",
                    actor_identifier="localhost-user",
                    after_json=after,
                    metadata_json={},
                    created_at=self.clock.now(),
                )
            )

    @staticmethod
    def _validate_upload(filename: str, content: bytes) -> None:
        if not filename.lower().endswith(".xlsx"):
            raise ValueError("only .xlsx workbooks are supported")
        if not content:
            raise ValueError("uploaded workbook is empty")
        if len(content) > MAX_UPLOAD_BYTES:
            raise ValueError("uploaded workbook exceeds 20 MB")
