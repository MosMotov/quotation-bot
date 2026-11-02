from unittest.mock import Mock

import pytest
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.models import CatalogueVersion, Job, KnowledgeProduct
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.jobs import DurableJobQueue
from app.services.research_queue import enqueue_current_products
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook


def test_imports_schedule_shared_product_once(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    queue = DurableJobQueue(factory, clock)
    catalogue = CatalogueImportService(factory, clock, CatalogueImporter(), research_queue=queue)
    path = catalogue_workbook(tmp_path / "catalogue.xlsx")
    catalogue.import_file(path)
    catalogue.import_file(path)
    supplier = SupplierImportService(factory, clock, default_registry(), research_queue=queue)
    supplier_path = supplier_a_workbook(tmp_path / "supplier.xlsx")
    supplier.import_file("SUPPLIER_A", supplier_path)
    supplier.import_file("SUPPLIER_A", supplier_path)
    with factory() as session:
        jobs = session.scalars(select(Job).where(Job.job_type == "DISCOVER_PRODUCT_DOCUMENTS")).all()
        products = session.scalars(select(KnowledgeProduct)).all()
        assert len(jobs) == len(products) == 1
        assert jobs[0].payload_json["product_id"] == products[0].id
        job_id, product_id = jobs[0].id, products[0].id
    with factory.begin() as session:
        result = enqueue_current_products(session, queue, limit=1)
        assert result == {"job_ids": [job_id], "products_considered": 1, "last_product_id": product_id}
        assert enqueue_current_products(session, queue, after_id=product_id)["products_considered"] == 0


def test_import_and_research_enqueue_are_atomic(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    queue = DurableJobQueue(factory, clock)
    original = queue.enqueue_in_session

    def fail_after_enqueue(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("queue unavailable")

    queue.enqueue_in_session = Mock(side_effect=fail_after_enqueue)
    catalogue = CatalogueImportService(factory, clock, CatalogueImporter(), research_queue=queue)
    with pytest.raises(RuntimeError, match="queue unavailable"):
        catalogue.import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    with factory() as session:
        for model in (CatalogueVersion, KnowledgeProduct, Job):
            assert session.scalar(select(func.count()).select_from(model)) == 0
