from copy import deepcopy

import pytest
from openpyxl import load_workbook
from sqlalchemy import func, select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.importers.catalogue import CatalogueImporter
from app.importers.registry import default_registry
from app.persistence.models import (CatalogueKnowledgeLink, CatalogueProduct, KnowledgeProduct,
    ProductAttributeAssertion, SupplierProduct, WorkflowEvent)
from app.persistence.models import ProductDocumentSection
from app.services.imports import CatalogueImportService, SupplierImportService
from app.services.decisions import EnquiryDecisionService
from app.services.quotations import QuotationService
from app.services.product_identity import identity_for, synchronize_identities
from app.services.product_knowledge import ProductKnowledgeService
from app.services.supplier_catalogue import supplier_offers
from tests.fixtures.workbooks import catalogue_workbook, supplier_a_workbook
from tests.integration.test_enquiry_batch import BatchParser


@pytest.mark.parametrize("qualifier", [
    {"demo_unit": True}, {"region": "US"}, {"bundle": "printer + toner"},
    {"configuration_code": "32GB"},
])
def test_split_legacy_identity_restores_exact_supplier_offer_without_sharing_facts(
    postgres_session_factory, tmp_path, qualifier
):
    factory, clock = postgres_session_factory, FixedTrialClock()
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    with factory.begin() as session:
        original = session.scalar(select(CatalogueProduct))
        original.manufacturer_part_number = original.sku_normalized
        values = {column.name: deepcopy(getattr(original, column.name)) for column in CatalogueProduct.__table__.columns
                  if column.name != "id"}
        variant = CatalogueProduct(**(values | {"sku_normalized": original.sku_normalized + "#VARIANT",
            "attributes_json": (original.attributes_json or {}) | qualifier}))
        session.add(variant)
        session.flush()
        original_id, variant_id, sku = original.id, variant.id, original.sku_normalized
        link = session.get(CatalogueKnowledgeLink, original.id)
        legacy_id = link.product_id
        legacy = session.get(KnowledgeProduct, legacy_id)
        legacy.identity_basis = "brand_mpn_model"
        legacy.identity_key = "a" * 64
        session.add(CatalogueKnowledgeLink(catalogue_product_id=variant.id, product_id=legacy_id))
    knowledge = ProductKnowledgeService(factory, clock, tmp_path / "documents")
    version_id = knowledge.store_document("https://maker.example/legacy", b"legacy source", "text/html",
        [{"text": f"{sku}: capacity 100 pages"}])
    with factory() as session:
        section_id = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version_id))
    assertion_id = knowledge.propose(legacy_id, section_id, "capacity", 100, unit="pages",
        quote="capacity 100 pages", identity_quote=sku, applicability={}, extractor="test")
    knowledge.review(assertion_id, accepted=True, actor="reviewer", note="Legacy review")
    imports = SupplierImportService(factory, clock, default_registry())
    imports.import_file("SUPPLIER_A", supplier_a_workbook(tmp_path / "normal.xlsx", sku=sku, stock=3))
    with factory.begin() as session:
        normal_link = session.get(CatalogueKnowledgeLink, original_id)
        variant_link = session.get(CatalogueKnowledgeLink, variant_id)
        assert len({normal_link.product_id, variant_link.product_id, legacy_id}) == 3
        assert session.get(KnowledgeProduct, legacy_id).identity_key == "a" * 64
        assert session.get(ProductAttributeAssertion, assertion_id).status == "VERIFIED"
        assert session.get(ProductAttributeAssertion, assertion_id).product_id == legacy_id
        variant = session.get(KnowledgeProduct, variant_link.product_id)
        for key, value in qualifier.items():
            assert variant.identity_scope[key] == (value.casefold() if isinstance(value, str) else value)
        assert session.scalar(select(func.count()).select_from(ProductAttributeAssertion).where(
            ProductAttributeAssertion.product_id.in_([normal_link.product_id, variant_link.product_id]))) == 0
        normal, demo = session.get(CatalogueProduct, original_id), session.get(CatalogueProduct, variant_id)
        offers = supplier_offers(session, [normal, demo], use_knowledge=True)
        assert len(offers) == 1
        assert offers[0].identity_status == "matched" and offers[0].catalogue_product_id == original_id
        assert offers[0].stock_qty == 3
        assert not any(offer.identity_status == "matched" for offer in supplier_offers(session, [demo], use_knowledge=True))
        count = session.scalar(select(func.count()).select_from(WorkflowEvent))
        synchronize_identities(session, clock.now())
        assert session.scalar(select(func.count()).select_from(WorkflowEvent)) == count
        assert session.scalar(select(SupplierProduct)).product_id == normal_link.product_id
    imports.import_file("SUPPLIER_A", supplier_a_workbook(tmp_path / "variant.xlsx", sku=sku + "#VARIANT", stock=7))
    with factory() as session:
        products = session.scalars(select(CatalogueProduct)).all()
        offers = supplier_offers(session, products, use_knowledge=True)
        assert len(offers) == 1 and offers[0].catalogue_product_id == variant_id
        assert offers[0].identity_status == "matched" and offers[0].stock_qty == 7
    if qualifier.get("demo_unit"):
        path = supplier_a_workbook(tmp_path / "both.xlsx", sku=sku, stock=3)
        book = load_workbook(path)
        row = [cell.value for cell in book.active[7]]
        row[0], row[3] = sku + "#VARIANT", 7
        book.active.append(row)
        book.save(path)
        imports.import_file("SUPPLIER_A", path)
        service = EnquiryDecisionService(factory, clock, parser=BatchParser([
            RequirementSet(request_type="EXACT_SKU", exact_sku=sku, quantity=4)]))
        normal = service.process_enquiry({"request_id": "SCOPE-NORMAL", "body": "four normal units"})
        assert normal.status == "NO_VALID_OFFER"
        service = EnquiryDecisionService(factory, clock, parser=BatchParser([
            RequirementSet(request_type="EXACT_SKU", exact_sku=sku + "#VARIANT", quantity=4)]))
        demo = service.process_enquiry({"request_id": "SCOPE-DEMO", "body": "four demo units"})
        assert demo.status == "OFFER_SELECTED"
        assert {row.sku_normalized for row in demo.allocations} == {sku + "#VARIANT"}
        assert QuotationService(factory, clock).confirm_offer(demo.comparison_id).version_id > 0


def test_unambiguous_legacy_scope_preserves_identity_and_ignores_commercial_changes(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    CatalogueImportService(factory, clock, CatalogueImporter()).import_file(catalogue_workbook(tmp_path / "catalogue.xlsx"))
    with factory.begin() as session:
        product = session.scalar(select(CatalogueProduct))
        stable_id = session.get(CatalogueKnowledgeLink, product.id).product_id
        stable = session.get(KnowledgeProduct, stable_id)
        stable.identity_basis, stable.identity_key = "catalogue_sku_brand_model", "b" * 64
        synchronize_identities(session, clock.now())
        assert session.get(CatalogueKnowledgeLink, product.id).product_id == stable_id
        assert stable.identity_key == identity_for(product)[0]
        key = stable.identity_key
        product.attributes_json = (product.attributes_json or {}) | {"price": 100, "stock": 5, "description": "new wording"}
        assert identity_for(product)[0] == key
