from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock
from app.domain.enums import ConflictStatus, ImportStatus
from app.domain.schemas import ImportResult, ImportRowError, SupplierObservationInput
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import ImporterRegistry
from app.services.product_identity import synchronize_identities
from app.services.research_queue import enqueue_import_products
from app.persistence.models import (
    CatalogueProduct,
    CatalogueVersion,
    Supplier,
    SupplierImport,
    SupplierObservation,
    SupplierObservationConflict,
    WorkflowEvent,
)


def _file_hash(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class CatalogueImportService:
    def __init__(
        self, factory: sessionmaker[Session], clock: Clock, importer: CatalogueImporter, *, research_queue=None
    ) -> None:
        self.factory, self.clock, self.importer = factory, clock, importer
        self.research_queue = research_queue

    def import_file(self, path: Path) -> ImportResult:
        digest = _file_hash(path)
        rows = [self.importer.normalize(raw) for raw in self.importer.parse(path)]
        normalized_skus = [row.sku_normalized for row in rows]
        if len(normalized_skus) != len(set(normalized_skus)):
            raise ValueError("duplicate normalized SKU in catalogue")
        with self.factory.begin() as session:
            existing = session.scalar(
                select(CatalogueVersion).where(
                    CatalogueVersion.file_sha256 == digest,
                    CatalogueVersion.status == ImportStatus.COMPLETED,
                )
            )
            if existing is not None:
                if existing.is_current:
                    synchronize_identities(session, self.clock.now())
                    enqueue_import_products(session, self.research_queue, catalogue_version_id=existing.id)
                return ImportResult(
                    status=ImportStatus.DUPLICATE,
                    import_id=existing.id,
                    duplicate_of_import_id=existing.id,
                    rows_seen=len(rows),
                    rows_duplicate=len(rows),
                )
            now = self.clock.now()
            current = session.scalar(
                select(CatalogueVersion)
                .where(CatalogueVersion.is_current.is_(True))
                .with_for_update()
            )
            if current is not None:
                current.is_current = False
                current.effective_to = now
            version = CatalogueVersion(
                original_filename=path.name,
                file_sha256=digest,
                stored_path=str(path),
                status=ImportStatus.COMPLETED,
                published_at=now,
                effective_from=now,
                is_current=True,
                created_at=now,
            )
            session.add(version)
            session.flush()
            for row in rows:
                session.add(
                    CatalogueProduct(
                        catalogue_version_id=version.id,
                        created_at=now,
                        raw_values_json=row.raw_values,
                        attributes_json=row.attributes,
                        **row.model_dump(exclude={"raw_values", "attributes"}),
                    )
                )
            session.flush()
            synchronize_identities(session, now)
            enqueue_import_products(session, self.research_queue, catalogue_version_id=version.id)
            return ImportResult(
                status=ImportStatus.COMPLETED,
                import_id=version.id,
                rows_seen=len(rows),
                rows_valid=len(rows),
                rows_inserted=len(rows),
            )


class SupplierImportService:
    def __init__(
        self, factory: sessionmaker[Session], clock: Clock, registry: ImporterRegistry, *, research_queue=None
    ) -> None:
        self.factory, self.clock, self.registry = factory, clock, registry
        self.research_queue = research_queue

    def import_file(self, supplier_code: str, path: Path, *, mapping_sha256=None,
                    activate_supplier=False, on_completed=None) -> ImportResult:
        digest = _file_hash(path)
        importer = self.registry.get(supplier_code)
        with self.factory() as session:
            supplier = session.scalar(
                select(Supplier).where(Supplier.code == supplier_code)
            )
            if supplier is None:
                raise ValueError(f"unknown supplier: {supplier_code}")
            supplier_id = supplier.id
        started_at = self.clock.now()
        try:
            rows = [importer.normalize(raw) for raw in importer.parse(path)]  # type: ignore[attr-defined]
        except Exception as exc:
            self._record_failed_import(
                supplier_id, path, digest, started_at, type(exc).__name__
            )
            raise
        counters = {
            "seen": 0,
            "valid": 0,
            "invalid": 0,
            "inserted": 0,
            "duplicate": 0,
            "conflict": 0,
        }
        errors: list[ImportRowError] = []
        try:
            with self.factory.begin() as session:
                supplier = session.scalar(
                    select(Supplier)
                    .where(Supplier.id == supplier_id)
                    .with_for_update()
                )
                if supplier is None:
                    raise ValueError(f"unknown supplier: {supplier_code}")
                if activate_supplier:
                    supplier.is_active, supplier.updated_at = True, self.clock.now()
                existing = session.scalar(
                    select(SupplierImport)
                    .where(
                        SupplierImport.supplier_id == supplier_id,
                        SupplierImport.file_sha256 == digest,
                        SupplierImport.mapping_sha256 == mapping_sha256,
                        SupplierImport.status == ImportStatus.COMPLETED,
                    )
                    .order_by(SupplierImport.id.desc())
                    .with_for_update()
                )
                current = session.scalar(
                    select(SupplierImport)
                    .where(
                        SupplierImport.supplier_id == supplier_id,
                        SupplierImport.is_current.is_(True),
                    )
                    .with_for_update()
                )
                if existing is not None:
                    if not existing.is_current:
                        if current is not None:
                            current.is_current = False
                            session.flush()
                        existing.is_current = True
                        session.add(
                            WorkflowEvent(
                                entity_type="SUPPLIER_IMPORT",
                                entity_id=existing.id,
                                event_type="SUPPLIER_SNAPSHOT_REACTIVATED",
                                payload_json={
                                    "supplier_id": supplier_id,
                                    "uploaded_filename": path.name,
                                    "file_sha256": digest,
                                },
                                actor_type="LOCAL_WEB",
                                actor_id=supplier_code,
                                created_at=self.clock.now(),
                            )
                        )
                    result = ImportResult(
                        status=ImportStatus.DUPLICATE,
                        import_id=existing.id,
                        duplicate_of_import_id=existing.id,
                        rows_seen=existing.rows_seen,
                        rows_valid=existing.rows_valid,
                        rows_invalid=existing.rows_invalid,
                        rows_inserted=existing.rows_inserted,
                        rows_duplicate=existing.rows_duplicate,
                        rows_conflict=existing.rows_conflict,
                    )
                    if on_completed:
                        on_completed(session, result)
                    session.flush()
                    synchronize_identities(session, self.clock.now())
                    enqueue_import_products(session, self.research_queue, supplier_import_id=existing.id)
                    return result

                now = self.clock.now()
                if current is not None:
                    current.is_current = False
                import_record = SupplierImport(
                    supplier_id=supplier_id,
                    original_filename=path.name,
                    stored_path=str(path),
                    file_sha256=digest,
                    mapping_sha256=mapping_sha256,
                    status=ImportStatus.PROCESSING,
                    is_current=False,
                    started_at=started_at,
                    created_at=started_at,
                )
                session.add(import_record)
                session.flush()
                seen_observations = {}
                for row in rows:
                    counters["seen"] += 1
                    counters["valid" if row.is_valid else "invalid"] += 1
                    if not row.is_valid:
                        errors.append(
                            ImportRowError(
                                source_sheet=row.source_sheet,
                                source_row=row.source_row,
                                codes=row.validation_codes,
                            )
                        )
                    key = (row.sku_normalized, row.source_timestamp)
                    previous = seen_observations.get(key) if row.sku_normalized else None
                    if previous is not None:
                        if previous.observation_hash == row.observation_hash:
                            counters["duplicate"] += 1
                        else:
                            session.add(
                                SupplierObservationConflict(
                                    supplier_id=supplier_id,
                                    sku_normalized=row.sku_normalized,
                                    source_timestamp=row.source_timestamp,
                                    existing_observation_id=previous.id,
                                    incoming_import_id=import_record.id,
                                    incoming_values_json=row.model_dump(mode="json"),
                                    detected_at=self.clock.now(),
                                    status=ConflictStatus.OPEN,
                                )
                            )
                            counters["conflict"] += 1
                        continue
                    observation = self._observation(
                        supplier_id, import_record.id, row
                    )
                    session.add(observation)
                    session.flush()
                    if row.sku_normalized:
                        seen_observations[key] = observation
                    counters["inserted"] += 1
                import_record.status = ImportStatus.COMPLETED
                import_record.is_current = True
                import_record.finished_at = self.clock.now()
                import_record.rows_seen = counters["seen"]
                import_record.rows_valid = counters["valid"]
                import_record.rows_invalid = counters["invalid"]
                import_record.rows_inserted = counters["inserted"]
                import_record.rows_duplicate = counters["duplicate"]
                import_record.rows_conflict = counters["conflict"]
                result = ImportResult(status=ImportStatus.COMPLETED, import_id=import_record.id,
                    rows_seen=counters["seen"], rows_valid=counters["valid"], rows_invalid=counters["invalid"],
                    rows_inserted=counters["inserted"], rows_duplicate=counters["duplicate"],
                    rows_conflict=counters["conflict"], errors=errors)
                if on_completed:
                    on_completed(session, result)
                session.flush()
                synchronize_identities(session, self.clock.now())
                enqueue_import_products(session, self.research_queue, supplier_import_id=import_record.id)
            return result
        except Exception as exc:
            self._record_failed_import(
                supplier_id, path, digest, started_at, type(exc).__name__
            )
            raise

    def _record_failed_import(
        self,
        supplier_id: int,
        path: Path,
        digest: str,
        started_at,
        error_type: str,
    ) -> None:
        try:
            with self.factory.begin() as session:
                failed = SupplierImport(
                    supplier_id=supplier_id,
                    original_filename=path.name,
                    stored_path=str(path),
                    file_sha256=digest,
                    status=ImportStatus.FAILED,
                    is_current=False,
                    started_at=started_at,
                    finished_at=self.clock.now(),
                    error_message=f"{error_type}: import failed",
                    created_at=started_at,
                )
                session.add(failed)
        except Exception:
            return

    def _observation(
        self, supplier_id: int, import_id: int, row: SupplierObservationInput
    ) -> SupplierObservation:
        values = row.model_dump(exclude={"raw_values", "validation_codes"})
        return SupplierObservation(
            supplier_id=supplier_id,
            supplier_import_id=import_id,
            raw_values_json=row.raw_values,
            validation_codes_json=row.validation_codes,
            imported_at=self.clock.now(),
            **values,
        )
