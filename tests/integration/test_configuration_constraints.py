from fastapi.testclient import TestClient
from sqlalchemy import select

from app.clock import FixedTrialClock
from app.domain.schemas import RequirementSet
from app.main import create_app
from app.persistence.models import CatalogueKnowledgeLink, CatalogueProduct, ComparisonCandidate, EnquiryItem, ProductDocumentSection
from app.services.decisions import EnquiryDecisionService
from app.services.jobs import DurableJobQueue
from app.services.product_knowledge import ProductKnowledgeService
from app.services.quotations import QuotationService
from tests.integration.test_enquiry_batch import BatchParser
from tests.integration.test_quotations import _selected_comparison
from tests.unit.test_configuration_constraints import EXPRESSION


def test_configuration_gap_research_and_quote_preserve_paired_conditions(postgres_session_factory, tmp_path):
    factory, clock = postgres_session_factory, FixedTrialClock()
    initial = _selected_comparison(factory)
    with factory.begin() as session:
        selected = session.scalar(select(ComparisonCandidate).where(
            ComparisonCandidate.comparison_id == initial, ComparisonCandidate.is_selected.is_(True)))
        for product in session.scalars(select(CatalogueProduct)):
            product.category, product.installed_ram_gb, product.ssd_gb, product.attributes_json = 'Notebook', 16, 512, {}
        product = session.get(CatalogueProduct, selected.catalogue_product_id)
        product.ssd_gb = None
        product_id, sku = product.id, product.sku_normalized
        identity = session.get(CatalogueKnowledgeLink, product_id).product_id
    requirement = RequirementSet(request_type='SPECIFICATION', category='Notebook', quantity=2,
        extra_constraints={'memory_storage_configuration': EXPRESSION})
    service = EnquiryDecisionService(factory, clock, parser=BatchParser([requirement]), research_queue=DurableJobQueue(factory, clock))
    first = service.process_enquiry({'request_id': 'PAIRED-CONFIG', 'body': EXPRESSION})
    assert first.status == 'NO_VALID_OFFER'
    with factory() as session:
        candidates = session.scalars(select(ComparisonCandidate).where(ComparisonCandidate.comparison_id == first.comparison_id)).all()
        target = next(row for row in candidates if row.catalogue_product_id == product_id)
        assert target.validation_details_json['knowledge_research']['missing'] == ['ssd_gb']
        assert target.validation_details_json['requirement_checks'][0]['status'] == 'unknown'
        assert not any(row.is_eligible for row in candidates)
    knowledge = ProductKnowledgeService(factory, clock, tmp_path)
    version = knowledge.store_document('https://maker.example/configuration', b'configuration', 'text/html',
        [{'text': sku + '. SSD 1024 GB.'}])
    with factory() as session:
        section = session.scalar(select(ProductDocumentSection.id).where(ProductDocumentSection.document_version_id == version))
    assertion = knowledge.propose(identity, section, 'ssd_gb', 1024, unit='GB', quote='SSD 1024 GB.',
        identity_quote=sku, applicability={}, extractor='test')
    assert service.reevaluate(first.enquiry_id, revision='proposal')[0].status == 'NO_VALID_OFFER'
    knowledge.review(assertion, accepted=True, actor='test', note='Checked exact configuration')
    final = service.reevaluate(first.enquiry_id, revision='verified')[0]
    assert final.status == 'OFFER_SELECTED'
    with factory() as session:
        item = session.get(EnquiryItem, final.enquiry_item_id)
        assert QuotationService._requirements(session, item).extra_constraints == requirement.extra_constraints
    quotes = QuotationService(factory, clock)
    draft = quotes.confirm_offer(final.comparison_id)
    revised = quotes.revise(draft.version_id, quantity=3)
    assert quotes.approve(revised.version_id, revised.content_hash, 'test') is not None
    page = TestClient(create_app(factory, clock)).get(f'/comparisons/{first.comparison_id}')
    assert page.status_code == 200 and 'ตรวจเงื่อนไขแยกตามชุดที่ยอมรับ' in page.text
