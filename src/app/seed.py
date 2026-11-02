from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.clock import Clock, SystemBangkokClock
from app.config import get_settings
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.db import create_engine_from_settings, create_session_factory
from app.persistence.models import CatalogueVersion, Supplier, SupplierImport
from app.services.imports import CatalogueImportService, SupplierImportService


def seed_demo(
    factory: sessionmaker[Session], clock: Clock, root: Path
) -> dict[str, int]:
    created = {"catalogues": 0, "supplier_imports": 0}
    with factory() as session:
        real_catalogue = session.scalar(select(CatalogueVersion.id).where(
            CatalogueVersion.is_current.is_(True),
            CatalogueVersion.original_filename != 'Product_Catalogue.xlsx'))
        if real_catalogue is not None:
            return created
        has_catalogue = session.scalar(
            select(CatalogueVersion.id).where(
                CatalogueVersion.original_filename == "Product_Catalogue.xlsx"
            )
        )
    if has_catalogue is None:
        CatalogueImportService(factory, clock, CatalogueImporter()).import_file(
            root / "Product_Catalogue.xlsx"
        )
        created["catalogues"] += 1
    suppliers = SupplierImportService(factory, clock, default_registry())
    for code, filename in (
        ("SUPPLIER_A", "Supplier_A_Baseline.xlsx"),
        ("SUPPLIER_B", "Supplier_B_Baseline.xlsx"),
    ):
        with factory() as session:
            exists = session.scalar(
                select(SupplierImport.id)
                .join(Supplier, Supplier.id == SupplierImport.supplier_id)
                .where(
                    Supplier.code == code,
                    SupplierImport.original_filename == filename,
                )
            )
        if exists is None:
            suppliers.import_file(code, root / filename)
            created["supplier_imports"] += 1
    return created


def main() -> None:
    root = Path("docs/Sample/02_Input_Data")
    config = get_settings()
    factory = create_session_factory(create_engine_from_settings(config))
    seed_demo(factory, SystemBangkokClock(), root)
    print("Demo catalogue and supplier baselines are ready.")


if __name__ == "__main__":
    main()
