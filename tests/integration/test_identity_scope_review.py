from copy import deepcopy

from sqlalchemy import select

from app.clock import FixedTrialClock
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.models import CatalogueKnowledgeLink, CatalogueProduct, KnowledgeProduct, SupplierProduct
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.product_identity import mapping_review_token, review_supplier_mapping, synchronize_identities
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook


def test_manual_review_requires_new_evidence_after_variant_split(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    SupplierImportService(factory, clock, default_registry()).import_file("SUPPLIER_A", supplier_a_workbook(tmp_path / "supplier.xlsx"))
    with factory() as session:
        mapping = session.scalar(select(SupplierProduct))
        mapping_id, stable_id, observation_id = mapping.id, mapping.product_id, mapping.latest_observation_id
        token = mapping_review_token(mapping)
    review_supplier_mapping(factory, clock, mapping_id, stable_id, actor="reviewer", note="Original configuration",
        expected_observation_id=observation_id, expected_mapping_token=token)
    with factory.begin() as session:
        original = session.scalar(select(CatalogueProduct))
        values = {column.name: deepcopy(getattr(original, column.name)) for column in CatalogueProduct.__table__.columns
                  if column.name != "id"}
        variant = CatalogueProduct(**(values | {"sku_normalized": original.sku_normalized + "#DEMO",
            "attributes_json": (original.attributes_json or {}) | {"demo_unit": True}}))
        session.add(variant)
        session.flush()
        session.add(CatalogueKnowledgeLink(catalogue_product_id=variant.id, product_id=stable_id))
        stable = session.get(KnowledgeProduct, stable_id)
        stable.identity_basis = "catalogue_sku_brand_model"
        stable.identity_key = "c" * 64
        synchronize_identities(session, clock.now())
        mapping = session.get(SupplierProduct, mapping_id)
        assert mapping.product_id is None and mapping.mapping_status == "CONFLICT"
        assert mapping.mapping_evidence["reviewed_product_id"] == stable_id
        assert "split" in mapping.mapping_evidence["reason"]
        synchronize_identities(session, clock.now())
        assert mapping.product_id is None
        selected_id = session.get(CatalogueKnowledgeLink, original.id).product_id
        token = mapping_review_token(mapping)
    review_supplier_mapping(factory, clock, mapping_id, selected_id, actor="reviewer", note="Rechecked normal SKU",
        expected_observation_id=observation_id, expected_mapping_token=token)
    with factory() as session:
        assert session.get(SupplierProduct, mapping_id).product_id == selected_id
